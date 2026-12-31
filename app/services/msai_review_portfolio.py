from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from collections.abc import Collection
from datetime import UTC, date, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Annotated, Literal, Self

import openai
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .. import config
from ..models import ai as models_ai
from ..models import ai_portfolio_review as models_review
from ..models import portfolio as models_portfolio
from ..models import types as models_types
from ..utils import ai_prompt as ai_prompt_utils
from ..utils import ai_reference as ai_reference_utils
from ..utils import cache, conv
from . import ai_helper, portfolio_budget, portfolio_review_sources, portfolio_spotlight_data, portfolio_verification

_PLAN_TASK = "REVIEW_PORTFOLIO_PLAN"
_RESEARCH_TASK = "REVIEW_PORTFOLIO_RESEARCH"
_TARGET_TASK = "REVIEW_PORTFOLIO_TARGET"
_VERIFY_TASK = "REVIEW_PORTFOLIO_VERIFY"
_DECIDE_TASK = "REVIEW_PORTFOLIO_DECIDE"

_PLAN_PROMPT = "portfolio_review_plan.txt"
_RESEARCH_PROMPT = "portfolio_review_research.txt"
_TARGET_PROMPT = "portfolio_review_target.txt"
_VERIFY_PROMPT = "portfolio_review_verify.txt"
_DECIDE_PROMPT = "portfolio_review_decide.txt"
_PROMPT_DATA_SEPARATOR = "\n--- UNTRUSTED INPUT DATA ---\n"
_WORKFLOW_VERSION = "provisional-evidence-review-v4"
_ANALYSIS_TIMEOUT_SECONDS = 55 * 60
_PLAN_TIMEOUT_SECONDS = 60
_RESEARCH_TIMEOUT_SECONDS = 20 * 60
_SLICE_TIMEOUT_SECONDS = 5 * 60
_MAX_RESEARCH_RECOVERY_CALLS = 2
_ISSUERS_PER_RESEARCH_BATCH = 5
_TOPICS_PER_RESEARCH_BATCH = 6
_RESEARCH_INPUT_MAX_BYTES = 48_000
_PLAN_INPUT_MAX_BYTES = 32_000
_AUDIT_INPUT_MAX_BYTES = 48_000
_AUDIT_ITEMS_PER_BATCH = 24
_AUDIT_SOURCES_PER_BATCH = 12
_MAX_AUDIT_CALLS = 12
_MAX_CAPTURED_SOURCES = 64
_PROVISIONAL_CONFIDENCE_MAX = 60
_PROVISIONAL_CAPTURE_REASONS = frozenset(
    {
        "HTTPError",
        "UnsupportedContent",
        "TransportError",
        "Timeout",
        "TooLarge",
        "EmptyContent",
        "RedirectLoop",
        "TooManyRedirects",
    }
)

_PLAN_SCHEMA_NAME = "portfolio_review_plan"

_PLAN_CACHE_NAMESPACE = "portfolio-review-plan"
_FINAL_CACHE_NAMESPACE = "portfolio-review-final"
_PLAN_CACHE_TTL = 60 * 60
_ANALYSIS_CACHE_TTL = 60 * 60
_FINAL_CACHE_TTL = 60 * 60
_ALLOCATION_TOLERANCE = 0.01
_EXACT_ALLOCATION_TOLERANCE = 1e-6

_ResearchCategory = Literal[
    "Issuer",
    "Sector",
    "Industry",
    "Macro",
    "Portfolio",
    "Liquidity",
    "Valuation",
    "Catalyst",
]
_RoleCategory = Literal[
    "CoreGrowth",
    "DefensiveIncome",
    "Diversifier",
    "Hedge",
    "Tactical",
    "CashReserve",
]

_ROLE_PREFIXES: dict[_RoleCategory, str] = {
    "CoreGrowth": "🚀",
    "DefensiveIncome": "🛡️",
    "Diversifier": "🧭",
    "Hedge": "🧱",
    "Tactical": "⚡",
    "CashReserve": "💵",
}
_RISK_LEVEL_ORDER: dict[models_review.PortfolioReviewRiskLevel, int] = {
    "Critical": 0,
    "High": 1,
    "Medium": 2,
    "Low": 3,
}
_SWING_PATTERN = re.compile(
    r"\b(?:swing(?:\s+trading)?|short[\s-]?term\s+trad(?:e|er|ing)|"
    r"days?[\s-]*(?:to|through)[\s-]*weeks?|multi[\s-]?day\s+trad(?:e|ing)|"
    r"trad(?:e|ing)\s+horizon(?:\s+of)?\s+\d+\s+(?:days?|weeks?))\b",
    re.IGNORECASE,
)
_LONG_TERM_PATTERN = re.compile(
    r"\b(?:long[\s-]?term|buy[\s-]?and[\s-]?hold|retirement|"
    r"multi[\s-]?year|hold(?:ing)?\s+horizon(?:\s+of)?\s+\d+\s+years?)\b",
    re.IGNORECASE,
)


class PortfolioReviewAIError(RuntimeError):
    pass


class _TemporaryResearchUnavailable(PortfolioReviewAIError):
    pass


@dataclasses.dataclass
class _ReviewResultContext:
    country: str | None = None
    investor_theme: str | None = None
    strategy: models_review.PortfolioReviewStrategy | None = None
    snapshot: models_review.PortfolioReviewSnapshot | None = None
    budget: models_portfolio.PortfolioBudget | None = None


@dataclasses.dataclass
class _ReviewEvidenceLedger:
    deadline: float
    captures: dict[str, portfolio_review_sources.SourceCapture] = dataclasses.field(default_factory=dict)
    rejections: list[dict] = dataclasses.field(default_factory=list)
    audit_calls: int = 0


class _PortfolioReviewPlan(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    strategy: models_review.PortfolioReviewStrategy
    budget: models_portfolio.PortfolioBudget
    objective: models_types.NonEmptyString = Field(max_length=4000)
    theme_interpretation: models_types.NonEmptyString = Field(max_length=4000)
    research_priorities: list[_ResearchCategory] = Field(min_length=1, max_length=7)
    strength_questions: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=1,
        max_length=10,
    )
    risk_questions: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=2,
        max_length=12,
    )
    holding_questions: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=2,
        max_length=12,
    )
    target_design_questions: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=2,
        max_length=12,
    )
    candidate_addition_queries: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=5,
    )
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=20,
    )

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        for field_name in (
            "research_priorities",
            "strength_questions",
            "risk_questions",
            "holding_questions",
            "target_design_questions",
            "candidate_addition_queries",
        ):
            values = getattr(self, field_name)
            if len(values) != len(set(values)):
                raise ValueError(f"{field_name} must be unique")
        return self


class _PortfolioResearchSourceMetadata(models_ai.ReferenceSourceMetadata):
    id: models_types.NonEmptyString = Field(max_length=4000)
    accessed_at: datetime | None

    @model_validator(mode="after")
    def validate_temporary_id(self) -> Self:
        if ai_reference_utils.normalize_url(self.id) != ai_reference_utils.normalize_url(str(self.url)):
            raise ValueError("temporary source ID must equal its HTTPS URL")
        return self


class _PortfolioResearchClaim(models_ai.StrictAIModel):
    """A research proposal or checked finding with an application-owned ID."""

    id: str | None = Field(default=None, max_length=128)
    category: _ResearchCategory
    text: models_types.NonEmptyString = Field(max_length=4000)
    affected_tickers: list[str] = Field(min_length=1, max_length=50)
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(
        min_length=1,
        max_length=6,
    )
    country_scope: models_types.CountryCode | None = None
    sector: str | None = Field(default=None, max_length=200)
    industry: str | None = Field(default=None, max_length=200)
    data_as_of: datetime | None = None
    supporting_summary: str | None = Field(default=None, max_length=600)
    source_locator: str | None = Field(default=None, max_length=400)

    @field_validator("affected_tickers", mode="after")
    @classmethod
    def normalize_tickers(cls, value: list[str]) -> list[str]:
        normalized = [models_portfolio.normalize_canonical_ticker(ticker) for ticker in value]
        if len(normalized) != len(set(normalized)):
            raise ValueError("claim affected_tickers must be unique")
        return normalized

    @model_validator(mode="after")
    def validate_claim(self) -> Self:
        if len(self.reference_ids) != len(set(self.reference_ids)):
            raise ValueError("claim reference_ids must be unique")
        return self


class _PortfolioResearchAddition(models_ai.StrictAIModel):
    id: str | None = Field(default=None, max_length=128)
    ticker: str = Field(min_length=1, max_length=models_portfolio.MAX_TICKER_LENGTH)
    company_name: str | None = Field(
        max_length=models_portfolio.MAX_COMPANY_NAME_LENGTH,
    )
    fit: models_types.NonEmptyString = Field(max_length=4000)
    key_risks: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=1,
        max_length=8,
    )
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(
        min_length=1,
        max_length=6,
    )
    data_as_of: datetime | None = None
    supporting_summary: str | None = Field(default=None, max_length=600)
    source_locator: str | None = Field(default=None, max_length=400)

    @field_validator("ticker", mode="before")
    @classmethod
    def normalize_ticker(cls, value: object) -> object:
        return models_portfolio.normalize_canonical_ticker(value)

    @model_validator(mode="after")
    def validate_addition(self) -> Self:
        if len(self.reference_ids) != len(set(self.reference_ids)):
            raise ValueError("addition reference_ids must be unique")
        return self


class _PortfolioResearchResponse(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    claims: list[_PortfolioResearchClaim] = Field(min_length=1, max_length=300)
    additions: list[_PortfolioResearchAddition] = Field(max_length=5)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=20,
    )
    references: list[_PortfolioResearchSourceMetadata] = Field(min_length=1, max_length=100)


class _PortfolioResearchDraft(_PortfolioResearchResponse):
    claims: list[_PortfolioResearchClaim] = Field(max_length=300)
    references: list[_PortfolioResearchSourceMetadata] = Field(max_length=100)

    @model_validator(mode="after")
    def validate_research(self) -> Self:
        addition_tickers = [addition.ticker for addition in self.additions]
        if len(addition_tickers) != len(set(addition_tickers)):
            raise ValueError("research addition tickers must be unique")
        ai_reference_utils.validate_reference_registry(self.references, self)
        return self


class _PortfolioResearch(_PortfolioResearchDraft):
    as_of: datetime
    references: list[models_ai.ReferenceSource] = Field(max_length=100)
    audited: bool = False
    provisional_evidence: dict[str, Literal["Unconfirmed", "SourceUnavailable"]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_final_research(self) -> Self:
        if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
            raise ValueError("research as_of must be timezone-aware")
        known_ids = {item.id for item in [*self.claims, *self.additions]}
        if set(self.provisional_evidence) - known_ids or (self.provisional_evidence and not self.audited):
            raise ValueError("provisional states must identify retained checked research")
        return self


class _PortfolioStrengthDraft(models_ai.StrictAIModel):
    title: models_types.NonEmptyString = Field(max_length=200)
    analysis: models_types.NonEmptyString = Field(max_length=4000)
    affected_tickers: list[str] = Field(min_length=1, max_length=50)
    confidence: int = Field(ge=0, le=100)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=10,
    )
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(
        min_length=1,
        max_length=6,
    )

    @field_validator("affected_tickers", mode="after")
    @classmethod
    def normalize_tickers(cls, value: list[str]) -> list[str]:
        normalized = [models_portfolio.normalize_canonical_ticker(ticker) for ticker in value]
        if len(normalized) != len(set(normalized)):
            raise ValueError("strength affected_tickers must be unique")
        return normalized


class _PortfolioRiskDraft(models_ai.StrictAIModel):
    level: models_review.PortfolioReviewRiskLevel
    risk: models_types.NonEmptyString = Field(max_length=4000)
    impact: models_types.NonEmptyString = Field(max_length=4000)
    mitigation: models_types.NonEmptyString = Field(max_length=4000)
    affected_tickers: list[str] = Field(min_length=1, max_length=50)
    confidence: int = Field(ge=0, le=100)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=10,
    )
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(
        min_length=1,
        max_length=6,
    )

    @field_validator("affected_tickers", mode="after")
    @classmethod
    def normalize_tickers(cls, value: list[str]) -> list[str]:
        normalized = [models_portfolio.normalize_canonical_ticker(ticker) for ticker in value]
        if len(normalized) != len(set(normalized)):
            raise ValueError("risk affected_tickers must be unique")
        return normalized


class _PortfolioHoldingAssessmentDraft(models_ai.StrictAIModel):
    ticker: str = Field(min_length=1, max_length=models_portfolio.MAX_TICKER_LENGTH)
    role_category: _RoleCategory
    role_description: models_types.NonEmptyString = Field(max_length=900)
    thesis: models_types.NonEmptyString = Field(max_length=4000)
    strengths: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=1,
        max_length=8,
    )
    risks: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        min_length=1,
        max_length=8,
    )
    recommendation: models_review.PortfolioReviewHoldingRecommendation
    exit_reason: models_review.PortfolioReviewExitReason | None
    confidence: int = Field(ge=0, le=100)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=10,
    )
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(
        min_length=1,
        max_length=6,
    )

    @field_validator("ticker", mode="before")
    @classmethod
    def normalize_ticker(cls, value: object) -> object:
        return models_portfolio.normalize_canonical_ticker(value)

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        if self.recommendation == "EXIT":
            if self.exit_reason is None:
                raise ValueError("EXIT holding assessment requires an exit reason")
        elif self.exit_reason is not None:
            raise ValueError("Only EXIT holding assessments can contain an exit reason")
        if len(self.reference_ids) != len(set(self.reference_ids)):
            raise ValueError("holding assessment reference_ids must be unique")
        return self


class _PortfolioAssessmentDraft(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    summary: models_types.NonEmptyString = Field(max_length=4000)
    strengths: list[_PortfolioStrengthDraft] = Field(min_length=1, max_length=10)
    risks: list[_PortfolioRiskDraft] = Field(min_length=1, max_length=10)
    holding_reviews: list[_PortfolioHoldingAssessmentDraft] = Field(min_length=1, max_length=50)
    eligible_additions: list[str] = Field(max_length=5)
    overall_data_quality: models_types.DataQuality
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=20,
    )

    @field_validator("eligible_additions", mode="after")
    @classmethod
    def normalize_additions(cls, value: list[str]) -> list[str]:
        normalized = [models_portfolio.normalize_canonical_ticker(ticker) for ticker in value]
        if len(normalized) != len(set(normalized)):
            raise ValueError("eligible_additions must be unique")
        return normalized

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        tickers = [review.ticker for review in self.holding_reviews]
        if len(tickers) != len(set(tickers)):
            raise ValueError("holding assessment tickers must be unique")
        risk_order = [_RISK_LEVEL_ORDER[risk.level] for risk in self.risks]
        if risk_order != sorted(risk_order):
            raise ValueError("assessment risks must be ordered from highest to lowest level")
        return self

    @field_validator("risks", mode="after")
    @classmethod
    def normalize_risk_order(cls, risks: list[_PortfolioRiskDraft]) -> list[_PortfolioRiskDraft]:
        """Order individually valid risks by severity, retaining equal-severity order."""
        return sorted(risks, key=lambda risk: _RISK_LEVEL_ORDER[risk.level])


class _PortfolioTargetPositionDraft(models_ai.StrictAIModel):
    ticker: str = Field(min_length=1, max_length=models_portfolio.MAX_TICKER_LENGTH)
    allocation: float = Field(gt=0, le=1, allow_inf_nan=False)
    role_category: _RoleCategory
    role_description: models_types.NonEmptyString = Field(max_length=900)
    rationale: models_types.NonEmptyString = Field(max_length=4000)
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(
        min_length=1,
        max_length=6,
    )

    @field_validator("ticker", mode="before")
    @classmethod
    def normalize_ticker(cls, value: object) -> object:
        return models_portfolio.normalize_canonical_ticker(value)

    @model_validator(mode="after")
    def validate_position(self) -> Self:
        if len(self.reference_ids) != len(set(self.reference_ids)):
            raise ValueError("target position reference_ids must be unique")
        return self


class _PortfolioTargetDraft(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    summary: models_types.NonEmptyString = Field(max_length=4000)
    positions: list[_PortfolioTargetPositionDraft] = Field(min_length=1, max_length=55)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(
        max_length=20,
    )

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        tickers = [position.ticker for position in self.positions]
        if len(tickers) != len(set(tickers)):
            raise ValueError("target position tickers must be unique")
        if abs(sum(position.allocation for position in self.positions) - 1.0) > _ALLOCATION_TOLERANCE:
            raise ValueError("target allocations must sum to one")
        return self


class _PortfolioActionReasoning(models_ai.StrictAIModel):
    action_id: str = Field(min_length=1, max_length=128)
    priority: int = Field(ge=1, le=70)
    reasoning: models_types.NonEmptyString = Field(max_length=4000)


class _PortfolioActionPlanDraft(models_ai.StrictAIModel):
    summary: models_types.NonEmptyString = Field(max_length=4000)
    actions: list[_PortfolioActionReasoning] = Field(min_length=1, max_length=70)

    @model_validator(mode="after")
    def validate_action_plan(self) -> Self:
        action_ids = [action.action_id for action in self.actions]
        if len(action_ids) != len(set(action_ids)):
            raise ValueError("action reasoning IDs must be unique")
        priorities = sorted(action.priority for action in self.actions)
        if priorities != list(range(1, len(self.actions) + 1)):
            raise ValueError("action priorities must be consecutive and start at one")
        return self


class _PortfolioActionCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str
    action: models_review.PortfolioReviewActionType
    ticker: str
    company_name: str | None
    current_allocation: float = Field(ge=0, le=1, allow_inf_nan=False)
    target_allocation: float = Field(ge=0, le=1, allow_inf_nan=False)
    quantity: int | None = Field(ge=1)
    market_price: float | None = Field(gt=0, allow_inf_nan=False)
    estimated_amount: float | None = Field(gt=0, allow_inf_nan=False)
    instruction: str
    reference_ids: list[str]
    priority_group: Literal[0, 1, 2, 3, 4]
    priority_score: float


class _CalculatedActions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    budget: models_portfolio.PortfolioBudget
    cash_ledger: models_review.PortfolioReviewCashLedger
    candidates: list[_PortfolioActionCandidate] = Field(min_length=1, max_length=70)


class _ReviewResearchScope(models_ai.StrictAIModel):
    category: _ResearchCategory
    question: models_types.NonEmptyString
    affected_tickers: list[str]
    country_scope: str | None = None
    sector: str | None = None
    industry: str | None = None
    candidate_search: bool = False
    focused_recovery: bool = False


class _ReviewResearchSlice(_PortfolioResearchResponse):
    claims: list[_PortfolioResearchClaim] = Field(max_length=24)
    additions: list[_PortfolioResearchAddition] = Field(max_length=2)
    references: list[_PortfolioResearchSourceMetadata] = Field(max_length=12)


@dataclasses.dataclass(frozen=True)
class _ReviewResearchPack:
    research: _ReviewResearchSlice
    citation_urls: list[str]
    accessed_at: datetime
    cache_key: str
    scopes: list[_ReviewResearchScope]


class _ClaimSupportCheck(models_ai.StrictAIModel):
    evidence_id: models_types.NonEmptyString = Field(max_length=128)
    status: Literal["Supported", "Contradicted", "Unconfirmed"]
    source_quality: Literal["Primary", "ReliableSecondary", "Unclear"]
    freshness: Literal["Current", "Contextual", "Stale", "Unknown"]
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(max_length=6)
    passage_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(
        default_factory=list, max_length=12
    )
    supporting_summary: str | None = Field(max_length=600)
    source_locator: str | None = Field(max_length=400)
    reason: models_types.NonEmptyString = Field(max_length=1000)


class _EvidenceAudit(models_ai.StrictAIModel):
    checks: list[_ClaimSupportCheck] = Field(max_length=24)


class _TargetAlternative(models_ai.StrictAIModel):
    name: models_types.NonEmptyString = Field(max_length=200)
    target: _PortfolioTargetDraft


class _TargetDesign(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    assessment: _PortfolioAssessmentDraft
    alternatives: list[_TargetAlternative] = Field(min_length=1, max_length=3)


class _TargetOption(models_ai.StrictAIModel):
    """An application-identified, validated target available for selection."""

    option_id: str
    name: str
    target: _PortfolioTargetDraft


class _TargetPortfolioSnapshot(models_review.PortfolioReviewSnapshot):
    """Private hypothetical portfolio, including up to five researched additions."""

    holdings: list[models_portfolio.PortfolioVerifiedHolding] = Field(min_length=1, max_length=55)


class _TargetDecision(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    selected_option_id: models_types.NonEmptyString = Field(max_length=128)
    summary: models_types.NonEmptyString = Field(max_length=4000)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(max_length=20)


async def ai_review_portfolio(
    portfolio: list[models_portfolio.PortfolioHolding],
    *,
    country: str,
    investor_theme: str,
    rebalance_plan: bool = False,
) -> models_review.PortfolioReview:
    """Review a verified portfolio and optionally produce executable actions.

    Args:
        portfolio: Existing holdings. Zero-share entries are ignored; at least
            one positive position is required, and every active position must
            use a whole-share quantity.
        country: Country name or code used to normalize the market and verify
            holdings and any researched additions.
        investor_theme: Non-blank goals, horizon, risk context, constraints, and
            optional single total or recurring contribution budget; at most
            4,000 characters.
        rebalance_plan: Request executable actions when the validated target
            requires a major rebalance. This flag does not force a rebalance
            recommendation.

    Returns:
        A ``PortfolioReview`` with the verified snapshot, deterministic
        ``LongTerm`` or ``Swing`` strategy, normalized budget, research-backed
        strengths, risks, holding recommendations and target weights, turnover,
        rebalance decision, references, and an action plan when permitted.
        If no usable analysis is available, returns ``review_status="Failed"``
        with safe ``error.code`` and ``error.message``, Insufficient data quality,
        empty findings, targets and references, and no action plan or financial
        recommendations. Known request, verified snapshot and budget metadata
        are retained; unavailable metadata is null. Error codes are ``Timeout``,
        ``RateLimited``, ``VerificationUnavailable`` and ``AnalysisUnavailable``.

    Raises:
        PortfolioInputError: If country, theme, holdings, strategy cues, or
            budget details are invalid, holdings are fractional, or the budget
            currency differs from the verified portfolio currency.

    Notes:
        Every issuer, supplied-country conditions, and known sector or industry
        exposures of at least 10% are covered with holding-specific research.
        Unconfirmed findings and inaccessible supporting information can remain
        provisional, with ``CompleteWithWarnings``, explicit affected holdings
        and topics, data quality no higher than Low, and affected assessment
        confidence capped at 60. Provisional research alone cannot justify an
        EXIT or a new holding. Contradictions and invalid source identities are
        excluded. Additional classification tags do not invalidate a finding
        for its primary exposure. Recoverable omissions preserve usable research.
        Missing budgets are inferred at 10% of current value and may rise to 15%
        only when that enables a whole-share purchase. ``LongTerm`` reviews do
        not trim retained overweight holdings: an AI ``TRIM`` assessment is
        rejected, an ``EXIT`` requires a critical-risk or structural-change
        reason, and a retained lower target is exposed as ``HOLD`` without a
        sale action. ``Swing`` reviews may use trims and risk-control exits. An
        exit, a new target holding, or at least 20%
        one-way turnover recommends a major rebalance. Without
        ``rebalance_plan``, such a recommendation intentionally has no action
        plan; otherwise actions use a balanced cash ledger and whole shares.
        Non-major reviews receive a growth action plan. Structurally valid
        sources remain in the result when provider citations cannot verify them,
        with ``is_verified=False`` and ``CompleteWithWarnings`` review status.
        Usable validated results are cached for one hour. Failed results do
        not enter that cache. A failure does not mean the input portfolio is
        empty or free of risks. Caller cancellation propagates.
    """
    context = _ReviewResultContext()
    try:
        return await asyncio.wait_for(
            _execute_review(
                portfolio,
                country=country,
                investor_theme=investor_theme,
                rebalance_plan=rebalance_plan,
                context=context,
            ),
            timeout=_ANALYSIS_TIMEOUT_SECONDS,
        )
    except portfolio_verification.PortfolioInputError:
        raise
    except Exception as exc:
        logging.exception("[Portfolio Review] No usable review is available.")
        return _failed_review(context, exc, rebalance_requested=rebalance_plan)


def _failed_review(
    context: _ReviewResultContext,
    exc: Exception,
    *,
    rebalance_requested: bool,
) -> models_review.PortfolioReviewFailure:
    """Return known metadata and a safe failure reason, never partial financial advice."""
    code: models_ai.AnalysisErrorCode = "AnalysisUnavailable"
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (TimeoutError, openai.APITimeoutError)):
            code = "Timeout"
            break
        if isinstance(cause, ai_helper.LLMRateLimitError):
            code = "RateLimited"
            break
        if isinstance(cause, portfolio_verification.PortfolioVerificationError):
            code = "VerificationUnavailable"
            break
        cause = cause.__cause__ or cause.__context__
    messages = {
        "Timeout": "Portfolio review could not complete within the available time. Please retry later.",
        "RateLimited": "Portfolio review is temporarily rate limited. Please retry later.",
        "VerificationUnavailable": "Current holdings could not be verified against available market data. Please retry later.",
        "AnalysisUnavailable": "A complete supported portfolio review could not be produced. Please retry later.",
    }
    return models_review.PortfolioReviewFailure(
        as_of=datetime.now(UTC),
        error=models_ai.AnalysisError(code=code, message=messages[code]),
        country=context.country,
        investor_theme=context.investor_theme,
        strategy=context.strategy,
        snapshot=context.snapshot,
        budget=context.budget,
        rebalance_requested=rebalance_requested,
        data_gaps=list(context.snapshot.data_gaps) if context.snapshot is not None else [],
    )


async def _execute_review(
    portfolio: list[models_portfolio.PortfolioHolding],
    *,
    country: str,
    investor_theme: str,
    rebalance_plan: bool,
    context: _ReviewResultContext,
) -> models_review.PortfolioReview:
    """Run bounded evidence collection and independent target scrutiny before final actions."""

    if not isinstance(country, str):
        raise portfolio_verification.PortfolioInputError("Country must be a name or ISO country code")
    if not isinstance(investor_theme, str):
        raise portfolio_verification.PortfolioInputError("Investor theme must be non-blank text")
    if not isinstance(portfolio, list) or any(
        not isinstance(position, models_portfolio.PortfolioHolding) for position in portfolio
    ):
        raise portfolio_verification.PortfolioInputError("Portfolio review requires PortfolioHolding entries")
    normalized_country = conv.country_to_iso2(country.strip())
    if not normalized_country:
        raise portfolio_verification.PortfolioInputError("Unsupported or unknown country")
    normalized_theme = investor_theme.strip()
    if not normalized_theme:
        raise portfolio_verification.PortfolioInputError("Investor theme must not be empty")
    if len(normalized_theme) > 4000:
        raise portfolio_verification.PortfolioInputError("Investor theme must not exceed 4,000 characters")
    strategy = extract_strategy(normalized_theme)
    context.country = normalized_country
    context.investor_theme = normalized_theme
    context.strategy = strategy

    active_positions = [position.model_copy(deep=True) for position in portfolio if position.num_shares > 0]
    if not active_positions:
        raise portfolio_verification.PortfolioInputError(
            "Portfolio review requires at least one positive-share position"
        )
    if any(not float(position.num_shares).is_integer() for position in active_positions):
        raise portfolio_verification.PortfolioInputError("Portfolio review supports whole-share holdings only")

    verified_portfolio = await portfolio_verification.verify_portfolio(
        active_positions,
        country=normalized_country,
    )
    snapshot = models_review.PortfolioReviewSnapshot.model_validate(verified_portfolio.model_dump())
    context.snapshot = snapshot
    budget = portfolio_budget.extract_budget(
        normalized_theme,
        default_currency=snapshot.currency,
    )
    if budget.budget_type == "NotProvided":
        budget = portfolio_budget.infer_recurring_budget(
            verified_portfolio,
            rate=portfolio_budget.INFERRED_BUDGET_MIN_RATE,
        )
    if budget.currency != snapshot.currency:
        raise portfolio_verification.PortfolioInputError(
            f"Investment budget currency must match the {snapshot.currency} portfolio currency"
        )
    context.budget = budget

    analysis_cache_key = _review_cache_key(snapshot, normalized_theme, budget, rebalance_plan)
    cached_review = await cache.get(analysis_cache_key)
    if cached_review is not None:
        parsed_review = _cached_review(cached_review)
        if parsed_review.review_status != "Failed":
            return parsed_review
    financial_data = await portfolio_spotlight_data.enrich_portfolio(snapshot)
    portfolio_id = cache.generate_hourly_key(
        "portfolio-review-id",
        snapshot.model_dump_json(),
        normalized_theme,
        strategy,
    )
    plan = await _plan_portfolio(
        portfolio_id=portfolio_id,
        snapshot=snapshot,
        investor_theme=normalized_theme,
        strategy=strategy,
        budget=budget,
        financial_data=financial_data,
    )
    research = await _research_portfolio(
        portfolio_id=portfolio_id,
        snapshot=snapshot,
        investor_theme=normalized_theme,
        strategy=strategy,
        plan=plan,
        financial_data=financial_data,
    )
    try:
        _validate_review_coverage(research, snapshot, financial_data)
    except ValueError as exc:
        raise PortfolioReviewAIError("Portfolio review lacks usable research coverage") from exc
    design = await _design_review_targets(
        portfolio_id=portfolio_id,
        snapshot=snapshot,
        investor_theme=normalized_theme,
        strategy=strategy,
        plan=plan,
        research=research,
        financial_data=financial_data,
    )
    assessment = design.assessment
    alternatives = _target_alternatives(design, snapshot)
    comparisons, addition_quotes = await _compare_review_targets(
        snapshot, research, assessment, alternatives, budget, strategy, financial_data
    )
    if any(comparison["aspirational_target_metrics"]["annualized_volatility"] is None for comparison in comparisons):
        gap = "Target historical risk comparisons lack at least 60 common daily returns across current holdings and alternatives."
        assessment = assessment.model_copy(
            update={
                "overall_data_quality": "Medium"
                if assessment.overall_data_quality == "High"
                else assessment.overall_data_quality,
                "data_gaps": [gap, *assessment.data_gaps[:19]],
            }
        )
    target_draft = await _select_review_target(
        portfolio_id,
        snapshot,
        normalized_theme,
        strategy,
        research,
        assessment,
        alternatives,
        comparisons,
        financial_data=financial_data,
    )
    assessment = assessment.model_copy(
        update={
            "summary": target_draft.summary,
            "data_gaps": list(dict.fromkeys([*target_draft.data_gaps, *assessment.data_gaps]))[:20],
            "overall_data_quality": "Medium"
            if target_draft.data_gaps and assessment.overall_data_quality == "High"
            else assessment.overall_data_quality,
        }
    )
    target_positions = _build_target_positions(
        snapshot=snapshot,
        research=research,
        assessment=assessment,
        target_draft=target_draft,
    )
    holding_reviews = _build_holding_reviews(
        snapshot=snapshot,
        assessment=assessment,
        target_positions=target_positions,
        strategy=strategy,
    )
    target_turnover = _calculate_target_turnover(snapshot, target_positions)
    major_rebalance_reasons = _major_rebalance_reasons(
        snapshot=snapshot,
        assessment=assessment,
        target_positions=target_positions,
        target_turnover=target_turnover,
    )
    rebalance_recommended: models_review.PortfolioReviewRebalanceFlag = "YES" if major_rebalance_reasons else "NO"
    should_build_actions = rebalance_plan or rebalance_recommended == "NO"

    verified_addition_quotes = None
    calculated_actions = None
    if should_build_actions:
        selected_additions = {position.ticker for position in target_positions} - {
            holding.ticker for holding in snapshot.holdings
        }
        if selected_additions:
            if addition_quotes is None:
                raise PortfolioReviewAIError("Portfolio review selected target has no verified addition prices")
            verified_addition_quotes = addition_quotes.model_copy(
                update={
                    "securities": [quote for quote in addition_quotes.securities if quote.ticker in selected_additions]
                }
            )
        budget, calculated_actions = _resolve_action_budget(
            verified_portfolio=verified_portfolio,
            snapshot=snapshot,
            target_positions=target_positions,
            holding_reviews=holding_reviews,
            verified_addition_quotes=verified_addition_quotes,
            budget=budget,
            strategy=strategy,
        )
        context.budget = budget

    action_plan_draft = (
        _create_action_plan(
            assessment=assessment,
            target_positions=target_positions,
            calculated_actions=calculated_actions,
        )
        if calculated_actions is not None
        else None
    )
    review = _finalize_review(
        snapshot=snapshot,
        investor_theme=normalized_theme,
        strategy=strategy,
        rebalance_requested=rebalance_plan,
        rebalance_recommended=rebalance_recommended,
        major_rebalance_reasons=major_rebalance_reasons,
        budget=budget,
        plan=plan,
        research=research,
        assessment=assessment,
        target_draft=target_draft,
        target_positions=target_positions,
        holding_reviews=holding_reviews,
        target_turnover=target_turnover,
        calculated_actions=calculated_actions,
        action_plan_draft=action_plan_draft,
    )
    await cache.set(
        analysis_cache_key,
        review.model_dump(mode="json"),
        ttl=_FINAL_CACHE_TTL,
    )
    return review


def extract_strategy(investor_theme: str) -> models_review.PortfolioReviewStrategy:
    """Classify the investor's stated review horizon.

    Args:
        investor_theme: Free-text investor goals and horizon. Matching is
            case-insensitive and recognizes explicit swing or short trading
            horizons and explicit long-term, buy-and-hold, retirement, or
            multi-year cues.

    Returns:
        ``Swing`` when a swing cue is present; otherwise ``LongTerm``. Themes
        with no recognized strategy, including blank text when called directly,
        deliberately default to ``LongTerm``.

    Raises:
        PortfolioInputError: If explicit swing and long-term cues both occur,
            because the requested strategy is ambiguous.
    """

    has_swing = bool(_SWING_PATTERN.search(investor_theme))
    has_long_term = bool(_LONG_TERM_PATTERN.search(investor_theme))
    if has_swing and has_long_term:
        raise portfolio_verification.PortfolioInputError(
            "Investor theme contains conflicting LongTerm and Swing strategy cues"
        )
    return "Swing" if has_swing else "LongTerm"


def _default_review_plan(
    portfolio_id: str,
    strategy: models_review.PortfolioReviewStrategy,
    budget: models_portfolio.PortfolioBudget,
) -> _PortfolioReviewPlan:
    """Create baseline coverage questions without inventing investor preferences.

    Args:
        portfolio_id: Application-owned identity for the verified portfolio.
        strategy: Deterministically classified investment horizon.
        budget: Validated next-contribution or total investment budget.

    Returns:
        Questions covering issuer quality, market exposures, material risks and
        feasible targets. The original investor theme remains authoritative;
        optional additions are not invented when advisory planning is unavailable.
    """
    return _PortfolioReviewPlan(
        portfolio_id=portfolio_id,
        strategy=strategy,
        budget=budget,
        objective="Review the existing portfolio against the investor's original goals and constraints.",
        theme_interpretation="Use the original investor theme without inferring unstated preferences.",
        research_priorities=["Issuer", "Macro", "Sector", "Industry", "Portfolio"],
        strength_questions=[
            "Which reported issuer or fund characteristics support the existing portfolio?",
            "Which known exposures provide meaningful diversification or income resilience?",
        ],
        risk_questions=[
            "Which issuer risks, valuation limitations or catalysts could undermine the current thesis?",
            "How do known concentration, liquidity and market exposures affect the stated investor goals?",
        ],
        holding_questions=[
            f"What dated evidence supports each current holding's role in the {strategy} portfolio?",
            "What are each holding's financial or income sustainability, material risks and thesis limitations?",
        ],
        target_design_questions=[
            "Which supported target alternatives improve suitability without unnecessary turnover?",
            "What can the next budget fund under whole-share and retained-holding constraints?",
        ],
        candidate_addition_queries=[],
        data_gaps=[],
    )


async def _plan_portfolio(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    budget: models_portfolio.PortfolioBudget,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> _PortfolioReviewPlan:
    """Optionally enrich a deterministic coverage plan with investor-specific questions.

    Planning has a sixty-second total deadline, including provider queueing and
    retries. Invalid, unavailable or oversized advisory input falls back to
    baseline questions. Neither advisory output nor fallback changes the verified
    strategy, budget, original theme or mandatory research coverage.
    """
    baseline = _default_review_plan(portfolio_id, strategy, budget)
    input_data = json.loads(
        _review_input_json(
            portfolio_id=portfolio_id,
            snapshot=snapshot,
            investor_theme=investor_theme,
            strategy=strategy,
            budget=budget,
        )
    )
    if financial_data is not None:
        input_data["financial_evidence"] = financial_data.model_dump(
            mode="json",
            include={
                "allocation_hhi",
                "effective_holdings",
                "annualized_volatility",
                "maximum_drawdown",
                "historical_distribution_income",
                "distribution_coverage",
                "asset_class_exposures",
                "sector_exposures",
                "scenarios",
            },
        )
    prompt = _render_review_prompt(
        _PLAN_PROMPT,
        {
            "MARKET_DATE": date.today().isoformat(),
            "REVIEW_INPUT_JSON": json.dumps(input_data, sort_keys=True),
        },
    )
    cache_key = _stage_cache_key(
        _PLAN_CACHE_NAMESPACE,
        prompt,
        _PortfolioReviewPlan,
        _PLAN_TASK,
    )
    cached_plan = await cache.get(cache_key)
    if cached_plan is not None:
        return _cached_plan(cached_plan)

    try:
        if len(prompt.encode("utf-8")) > _PLAN_INPUT_MAX_BYTES:
            raise ValueError("advisory planning input exceeds its compact budget")
        response = await asyncio.wait_for(
            _execute_stage(
                _PLAN_TASK,
                prompt,
                country=snapshot.country,
                response_model=_PortfolioReviewPlan,
                schema_name=_PLAN_SCHEMA_NAME,
                stage_name="planning",
                required=False,
            ),
            timeout=_PLAN_TIMEOUT_SECONDS,
        )
        plan = _PortfolioReviewPlan.model_validate_json(response.completion)
        if plan.portfolio_id != portfolio_id:
            raise ValueError("planning returned a different portfolio ID")
        if plan.strategy != strategy:
            raise ValueError("planning changed the deterministically extracted strategy")
        if plan.budget != budget:
            raise ValueError("planning changed the deterministically normalized budget")
        plan = plan.model_copy(
            update={
                "strength_questions": plan.strength_questions[:4],
                "risk_questions": plan.risk_questions[:4],
                "holding_questions": plan.holding_questions[:4],
                "target_design_questions": plan.target_design_questions[:4],
                "candidate_addition_queries": plan.candidate_addition_queries[:2],
            }
        )
    except (TimeoutError, PortfolioReviewAIError, ValueError, ValidationError) as exc:
        logging.warning(
            "[Portfolio Review] Optional planning unavailable; using baseline questions (%s).", type(exc).__name__
        )
        plan = baseline.model_copy(
            update={
                "data_gaps": [
                    "Additional investor-specific research priorities were unavailable; "
                    "the original goals and baseline issuer and market coverage were retained."
                ]
            }
        )

    await cache.set(cache_key, plan.model_dump(mode="json"), ttl=_PLAN_CACHE_TTL)
    return plan


async def _research_portfolio(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioResearch:
    """Establish usable coverage, retaining explicit verification uncertainty.

    Returns:
        Checked research containing supported findings and clearly identified
        provisional proposals. Unconfirmed findings and safe-source access
        failures are non-fatal; contradictions and invalid proof are excluded.
        Grouped discovery, source capture, verification and at most two focused
        replacements share twenty minutes. Each AI request has at most five
        minutes. Retained evidence is not re-audited; missing or rejected mandatory
        assignments are repaired before optional candidates. An unsuccessful
        focused assignment is never repeated, and filtered/invalid provider
        responses are not reissued to force coverage.
    """
    scopes = _review_research_scopes(snapshot, plan, financial_data)
    ledger = _ReviewEvidenceLedger(asyncio.get_running_loop().time() + _RESEARCH_TIMEOUT_SECONDS)
    packs = []
    gaps = []
    mandatory = [batch for batch in scopes if not any(scope.candidate_search for scope in batch)]
    optional = [batch for batch in scopes if any(scope.candidate_search for scope in batch)]
    temporary_error = None
    for batch in mandatory:
        remaining = ledger.deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        pack_temporary_error = None
        try:
            result = await _research_review_scope(
                portfolio_id,
                snapshot,
                investor_theme,
                strategy,
                plan,
                financial_data,
                batch,
                timeout_seconds=min(_SLICE_TIMEOUT_SECONDS, remaining),
            )
        except _TemporaryResearchUnavailable as exc:
            temporary_error = exc
            pack_temporary_error = exc
            result = None
        if result is not None:
            packs.append(result)
        elif pack_temporary_error is None:
            raise PortfolioReviewAIError("Portfolio review research did not establish valid provisional evidence")
        else:
            gaps.append("Some provisional source research was temporarily unavailable.")
    research = _merge_review_research(portfolio_id, snapshot, packs, gaps)
    research = await _audit_review_research(research, snapshot, ledger=ledger)
    required = [scope for batch in mandatory for scope in batch]
    recovery_calls = 0
    while missing := _missing_review_research_scopes(research.claims, required):
        for pack in packs:
            if _missing_review_research_scopes(research.claims, pack.scopes):
                await cache.delete(pack.cache_key)
        remaining = ledger.deadline - asyncio.get_running_loop().time()
        logging.warning(
            "[Portfolio Review] Missing usable research coverage: %s; recovery_requests=%d/%d; "
            "remaining_evidence_seconds=%.1f.",
            json.dumps(
                [
                    scope.model_dump(include={"category", "affected_tickers", "country_scope", "sector", "industry"})
                    for scope in missing
                ],
                sort_keys=True,
            ),
            recovery_calls,
            _MAX_RESEARCH_RECOVERY_CALLS,
            max(0, remaining),
        )
        if remaining <= 0:
            raise TimeoutError("Portfolio review's shared source-evidence window ended")
        if recovery_calls >= _MAX_RESEARCH_RECOVERY_CALLS or ledger.audit_calls >= _MAX_AUDIT_CALLS:
            raise PortfolioReviewAIError(
                "Portfolio review did not establish complete usable research coverage"
            ) from temporary_error
        focused = []
        for scope in missing[:_TOPICS_PER_RESEARCH_BATCH]:
            feedback = [
                rejection
                for rejection in ledger.rejections
                if rejection["category"] == scope.category
                and set(rejection["affected_tickers"]) & set(scope.affected_tickers)
            ][-8:]
            focused.append(
                scope.model_copy(
                    update={
                        "focused_recovery": True,
                        "question": (
                            "Replace only this missing usable research assignment. Establish one concise, "
                            "dated, decision-useful fact for EVERY assigned holding using an accessible current "
                            "official results release, fact sheet or economic release. Distinguish actual business "
                            "models and transmission. Prefer another concise source if the earlier document could "
                            "not establish support; do not repeat rejected claims or restart supported research. "
                            f"Prior application verification outcomes: {json.dumps(feedback, sort_keys=True)}"
                        ),
                    }
                )
            )
        recovery_calls += 1
        try:
            replacement = await _research_review_scope(
                portfolio_id,
                snapshot,
                investor_theme,
                strategy,
                plan,
                financial_data,
                focused,
                timeout_seconds=min(_SLICE_TIMEOUT_SECONDS, remaining),
            )
        except _TemporaryResearchUnavailable as exc:
            raise PortfolioReviewAIError("Focused supported-evidence replacement was unavailable") from exc
        if replacement is None:
            raise PortfolioReviewAIError("Focused supported-evidence replacement was invalid")
        packs.append(replacement)
        checked = await _audit_review_research(
            _merge_review_research(portfolio_id, snapshot, [replacement], []), snapshot, ledger=ledger
        )
        research = _merge_verified_research(research, checked)
        if _missing_review_research_scopes(research.claims, focused):
            await cache.delete(replacement.cache_key)
            raise PortfolioReviewAIError("Focused replacement did not establish usable research coverage")
    for batch in optional:
        remaining = ledger.deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            research.data_gaps = [
                "Optional candidate research was unavailable within the shared evidence window.",
                *research.data_gaps[:19],
            ]
            break
        try:
            result = await _research_review_scope(
                portfolio_id,
                snapshot,
                investor_theme,
                strategy,
                plan,
                financial_data,
                batch,
                timeout_seconds=min(_SLICE_TIMEOUT_SECONDS, remaining),
            )
            if result is not None:
                checked = await _audit_review_research(
                    _merge_review_research(portfolio_id, snapshot, [result], []), snapshot, ledger=ledger
                )
                research = _merge_verified_research(research, checked)
                continue
        except PortfolioReviewAIError:
            pass
        research.data_gaps = ["Optional candidate evidence was unavailable.", *research.data_gaps[:19]]
    research.data_gaps = list(dict.fromkeys([*_review_evidence_gaps(research), *research.data_gaps]))[:20]
    try:
        _validate_review_coverage(research, snapshot, financial_data)
        return research
    except (TypeError, ValueError, ValidationError) as exc:
        logging.warning("[Portfolio Review] Research evidence unavailable (%s).", type(exc).__name__)
        raise PortfolioReviewAIError("Portfolio review research did not establish complete usable coverage") from exc


def _merge_verified_research(
    established: _PortfolioResearch,
    replacement: _PortfolioResearch,
) -> _PortfolioResearch:
    """Retain checked findings without reissuing IDs or auditing them again."""
    if not established.audited or not replacement.audited:
        raise PortfolioReviewAIError("Only audited research can be accumulated")
    claims = {claim.id: claim for claim in established.claims}
    claims.update({claim.id: claim for claim in replacement.claims})
    for claim in established.claims:
        if claim.id not in established.provisional_evidence and claim.id in replacement.provisional_evidence:
            claims[claim.id] = claim
    additions = {addition.ticker: addition for addition in established.additions}
    additions.update({addition.ticker: addition for addition in replacement.additions})
    for addition in established.additions:
        if (
            addition.id not in established.provisional_evidence
            and additions[addition.ticker].id in replacement.provisional_evidence
        ):
            additions[addition.ticker] = addition
    supported_ids = {
        item.id
        for result in (established, replacement)
        for item in [*result.claims, *result.additions]
        if item.id not in result.provisional_evidence
    }
    retained_ids = {item.id for item in [*claims.values(), *additions.values()]}
    references = {}
    for source in [*established.references, *replacement.references]:
        existing = references.setdefault(source.id, source)
        if source.is_verified and not existing.is_verified:
            references[source.id] = existing.model_copy(update={"is_verified": True})
    data = {
        **established.model_dump(),
        "claims": list(claims.values()),
        "additions": list(additions.values()),
        "provisional_evidence": {
            evidence_id: reason
            for evidence_id, reason in {
                **established.provisional_evidence,
                **replacement.provisional_evidence,
            }.items()
            if evidence_id in retained_ids and evidence_id not in supported_ids
        },
        "data_gaps": list(dict.fromkeys([*established.data_gaps, *replacement.data_gaps]))[:20],
    }
    used = ai_reference_utils.collect_reference_ids(data)
    data["references"] = [source for source in references.values() if source.id in used]
    result = _PortfolioResearch.model_validate(data)
    ai_reference_utils.validate_reference_registry(result.references, result)
    return result


def _review_evidence_gaps(
    research: _PortfolioResearch,
    *,
    tickers: Collection[str] | None = None,
) -> list[str]:
    """Describe provisional research by affected holdings and topic.

    Args:
        research: Checked findings with application-owned uncertainty states.
        tickers: Optionally restrict the explanation to these holdings.

    Returns:
        Original, bounded warnings distinguishing inconclusive support from
        inaccessible sources. Neither limitation means a finding is verified.
    """
    groups: dict[tuple[str, str, str], set[str]] = {}
    for item in [*research.claims, *research.additions]:
        reason = research.provisional_evidence.get(item.id)
        affected = set(getattr(item, "affected_tickers", [getattr(item, "ticker", "")]))
        if tickers is not None:
            affected &= set(tickers)
        if reason is None or not affected:
            continue
        category = getattr(item, "category", "Candidate")
        dimension = {"Sector": "sector", "Industry": "industry", "Macro": "country_scope"}.get(category)
        exposure = getattr(item, dimension, "") if dimension else ""
        groups.setdefault((category, exposure or "", reason), set()).update(affected)
    gaps = []
    for (category, exposure, reason), affected in sorted(groups.items()):
        scope = f" ({exposure})" if exposure else ""
        limitation = (
            "available material did not independently establish the proposed finding"
            if reason == "Unconfirmed"
            else "supporting sources could not be retrieved or read"
        )
        gaps.append(
            f"Provisional {category} research{scope} for {', '.join(sorted(affected))}: "
            f"{limitation} ({reason}); do not treat it as confirmed fact."[:1000]
        )
    return gaps


async def _design_review_targets(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _TargetDesign:
    """Assess every holding and propose up to three supported targets in one judgment.

    Returns:
        A policy-valid assessment and distinct proposals distinguishing supported
        facts from provisional research. Uncertainty and financial gaps cap confidence;
        invalid references, dispositions and additions are rejected. A separate
        independent judgment reviews the quantitative comparisons before selection.
    """
    prompt = _render_review_prompt(
        _TARGET_PROMPT,
        {
            "REVIEW_INPUT_JSON": _review_input_json(
                portfolio_id=portfolio_id,
                snapshot=snapshot,
                investor_theme=investor_theme,
                strategy=strategy,
                budget=plan.budget,
                financial_data=financial_data,
            ),
            "PLAN_JSON": plan.model_dump_json(),
            "RESEARCH_JSON": research.model_dump_json(),
        },
    )
    design, _, _ = await _run_review_task(
        _TARGET_TASK,
        prompt,
        snapshot,
        _TargetDesign,
        portfolio_id=portfolio_id,
    )
    try:
        if design.assessment.portfolio_id != portfolio_id:
            raise ValueError("target design changed the assessment identity")
        final_assessment = _repair_assessment_references(design.assessment, research)
        _validate_assessment(final_assessment, snapshot, research, strategy=strategy)
        final_assessment = _gate_review_assessment(
            final_assessment,
            research=research,
            financial_data=financial_data,
        )
        alternatives = []
        for alternative in design.alternatives:
            if alternative.target.portfolio_id != portfolio_id:
                raise ValueError("target alternative changed the portfolio identity")
            target = _repair_target_references(alternative.target, snapshot, research)
            _validate_target(target, snapshot, research, final_assessment)
            alternatives.append(alternative.model_copy(update={"target": target}))
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Target design", exc)
        raise PortfolioReviewAIError("Portfolio review target design returned invalid structured data") from exc
    return design.model_copy(update={"assessment": final_assessment, "alternatives": alternatives})


def _gate_review_assessment(
    assessment: _PortfolioAssessmentDraft,
    *,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioAssessmentDraft:
    """Retain stated uncertainty and cap confidence for incomplete or unverified support."""
    data = assessment.model_dump()
    quality = assessment.overall_data_quality
    gaps = list(assessment.data_gaps)
    sources = {source.id: source for source in research.references}
    if research.provisional_evidence and quality != "Insufficient":
        quality = "Low"
    for entry in [*data["strengths"], *data["risks"], *data["holding_reviews"]]:
        affected = entry.get("affected_tickers", [entry.get("ticker", "")])
        provisional_gaps = _review_evidence_gaps(research, tickers=affected)
        if provisional_gaps:
            entry["confidence"] = min(_PROVISIONAL_CONFIDENCE_MAX, entry["confidence"])
            entry["data_gaps"] = list(dict.fromkeys([*provisional_gaps, *entry["data_gaps"]]))[:10]
        if any(not sources[source_id].is_verified for source_id in entry["reference_ids"]):
            entry["confidence"] = min(70, entry["confidence"])
            if quality == "High":
                quality = "Medium"
    for review in data["holding_reviews"]:
        if review["data_gaps"] and quality == "High":
            quality = "Medium"
    missing_financial_evidence = (
        financial_data.annualized_volatility is None
        or financial_data.maximum_drawdown is None
        or financial_data.distribution_coverage < 1 - _EXACT_ALLOCATION_TOLERANCE
        or sum(financial_data.asset_class_exposures.values()) < 1 - _EXACT_ALLOCATION_TOLERANCE
        or sum(financial_data.known_underlying_exposures.values()) < 1 - _EXACT_ALLOCATION_TOLERANCE
        or any(holding.data_gaps for holding in financial_data.holdings)
    )
    if (research.data_gaps or gaps or missing_financial_evidence) and quality == "High":
        quality = "Medium"
    data["overall_data_quality"] = quality
    data["data_gaps"] = list(dict.fromkeys([*gaps, *financial_data.data_gaps]))[:20]
    return _PortfolioAssessmentDraft.model_validate(data)


def _target_alternatives(
    design: _TargetDesign,
    snapshot: models_review.PortfolioReviewSnapshot,
) -> list[_TargetOption]:
    """Identify unique proposals and add a no-addition, policy-valid retention baseline.

    Returns:
        Up to four options with application-owned IDs. The baseline excludes
        validated EXIT holdings and keeps remaining relative weights; identical
        allocation proposals are not compared twice.
    """
    proposals = list(design.alternatives)
    reviews = {review.ticker: review for review in design.assessment.holding_reviews}
    retained = [holding for holding in snapshot.holdings if reviews[holding.ticker].recommendation != "EXIT"]
    retained_weight = sum(holding.current_allocation for holding in retained)
    if retained:
        proposals.append(
            _TargetAlternative(
                name="Retain eligible holdings without new securities",
                target=_PortfolioTargetDraft(
                    portfolio_id=design.portfolio_id,
                    summary="Policy-valid baseline retaining the relative weights of non-EXIT holdings.",
                    positions=[
                        _PortfolioTargetPositionDraft(
                            ticker=holding.ticker,
                            allocation=holding.current_allocation / retained_weight,
                            role_category=reviews[holding.ticker].role_category,
                            role_description=reviews[holding.ticker].role_description,
                            rationale="Retain the supported holding and its relative weight as a comparison baseline.",
                            reference_ids=reviews[holding.ticker].reference_ids,
                        )
                        for holding in retained
                    ],
                    data_gaps=["The retention baseline is a comparator, not proof that current weights are optimal."],
                ),
            )
        )
    options = []
    seen = set()
    for proposal in proposals:
        total = sum(position.allocation for position in proposal.target.positions)
        identity = tuple(
            sorted((position.ticker, round(position.allocation / total, 9)) for position in proposal.target.positions)
        )
        if identity in seen:
            continue
        seen.add(identity)
        options.append(
            _TargetOption(
                option_id=f"review-option-{len(options) + 1}",
                name=proposal.name,
                target=proposal.target,
            )
        )
    return options


def _target_snapshot(
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    addition_quotes: portfolio_verification.VerifiedSecurityQuotes | None,
) -> _TargetPortfolioSnapshot:
    """Value a fully invested hypothetical target at verified prices, without trading."""
    current = {holding.ticker: holding for holding in snapshot.holdings}
    quotes = {quote.ticker: quote for quote in (addition_quotes.securities if addition_quotes else [])}
    holdings = []
    for position in target_positions:
        security = current.get(position.ticker) or quotes.get(position.ticker)
        if security is None:
            raise ValueError("Hypothetical targets require verified security prices")
        market_value = position.target_allocation * snapshot.total_market_value
        holdings.append(
            models_portfolio.PortfolioVerifiedHolding(
                ticker=position.ticker,
                company_name=security.company_name,
                exchange=security.exchange,
                currency=security.currency,
                num_shares=market_value / security.market_price,
                avg_price=security.market_price,
                market_price=security.market_price,
                price_source=security.price_source if position.ticker in current else "MarketData",
                market_value=market_value,
                current_allocation=position.target_allocation,
                target_allocation=position.target_allocation,
                allocation_drift=0,
                unrealized_profit_loss=None,
                tags=None,
            )
        )
    return _TargetPortfolioSnapshot.model_validate(
        {
            **snapshot.model_dump(),
            "holdings": [holding.model_dump() for holding in holdings],
            "data_gaps": snapshot.data_gaps,
        }
    )


def _funded_target_preview(
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    calculated: _CalculatedActions,
) -> dict:
    """Compare the funded whole-share step with the aspirational target, including idle cash."""
    values = {holding.ticker: holding.market_value for holding in snapshot.holdings}
    for candidate in calculated.candidates:
        if candidate.quantity is None:
            continue
        amount = candidate.quantity * candidate.market_price
        sign = -1 if candidate.action in {"EXIT", "TRIM"} else 1
        values[candidate.ticker] = max(0, values.get(candidate.ticker, 0) + sign * amount)
    cash = calculated.cash_ledger.unallocated_cash
    total = sum(values.values()) + cash
    allocations = {ticker: value / total for ticker, value in values.items() if value > 0}
    cash_fraction = cash / total
    targets = {position.ticker: position.target_allocation for position in target_positions}
    distance = 0.5 * (
        sum(abs(allocations.get(ticker, 0) - targets.get(ticker, 0)) for ticker in set(allocations) | set(targets))
        + cash_fraction
    )
    return {
        "allocations": allocations,
        "unallocated_cash_fraction": cash_fraction,
        "one_way_distance_to_target": distance,
        "allocation_hhi_including_cash": sum(weight**2 for weight in allocations.values()) + cash_fraction**2,
        "budget": calculated.budget.model_dump(mode="json"),
        "cash_ledger": calculated.cash_ledger.model_dump(mode="json"),
        "actions": [
            action.model_dump(mode="json", exclude={"priority_group", "priority_score"})
            for action in calculated.candidates
        ],
    }


async def _compare_review_targets(
    snapshot: models_review.PortfolioReviewSnapshot,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    alternatives: list[_TargetOption],
    budget: models_portfolio.PortfolioBudget,
    strategy: models_review.PortfolioReviewStrategy,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> tuple[list[dict], portfolio_verification.VerifiedSecurityQuotes | None]:
    """Compare target risk, concentration and the next feasible funded whole-share step.

    Returns:
        Application-calculated comparisons and verified prices for the union
        of additions. Historical figures and illustrative stresses are not
        forecasts. Current histories are reused, new-security histories are
        collected once, and all historical risk comparisons use the same common
        trading dates across current holdings and every option. Fewer than sixty
        common returns leaves comparative historical risk unavailable, never zero.
    """
    targets = [
        _build_target_positions(snapshot=snapshot, research=research, assessment=assessment, target_draft=option.target)
        for option in alternatives
    ]
    all_positions = {position.ticker: position for positions in targets for position in positions}
    addition_quotes = await _verify_addition_quotes(snapshot=snapshot, target_positions=list(all_positions.values()))
    evidence_pool = financial_data.model_copy(deep=True)
    hypothetical_targets = []
    for positions in targets:
        hypothetical = _target_snapshot(snapshot, positions, addition_quotes)
        hypothetical_targets.append(hypothetical)
        target_evidence = await portfolio_spotlight_data.evaluate_target(hypothetical, evidence_pool)
        records = {holding.ticker: holding for holding in evidence_pool.holdings}
        records.update((holding.ticker, holding) for holding in target_evidence.holdings)
        evidence_pool = evidence_pool.model_copy(
            update={
                "holdings": list(records.values()),
                "daily_returns_by_ticker": {
                    **evidence_pool.daily_returns_by_ticker,
                    **target_evidence.daily_returns_by_ticker,
                },
            }
        )
    comparison_tickers = {holding.ticker for holding in snapshot.holdings} | set(all_positions)
    common_dates = set.intersection(
        *(set(evidence_pool.daily_returns_by_ticker.get(ticker, {})) for ticker in comparison_tickers)
    )
    aligned_records = {
        holding.ticker: holding.model_copy(
            update={
                "daily_returns": {
                    day: value
                    for day, value in evidence_pool.daily_returns_by_ticker.get(holding.ticker, {}).items()
                    if day in common_dates
                },
            }
        )
        for holding in evidence_pool.holdings
    }
    current_metrics = await asyncio.to_thread(
        portfolio_spotlight_data._portfolio_evidence,
        snapshot,
        [aligned_records[holding.ticker] for holding in snapshot.holdings],
    )
    verified_portfolio = portfolio_verification.VerifiedPortfolio.model_validate(snapshot.model_dump())
    comparisons = []
    for option, positions, hypothetical in zip(alternatives, targets, hypothetical_targets, strict=True):
        target_evidence = await asyncio.to_thread(
            portfolio_spotlight_data._portfolio_evidence,
            hypothetical,
            [aligned_records[holding.ticker] for holding in hypothetical.holdings],
        )
        reviews = _build_holding_reviews(
            snapshot=snapshot,
            assessment=assessment,
            target_positions=positions,
            strategy=strategy,
        )
        _, calculated = _resolve_action_budget(
            verified_portfolio=verified_portfolio,
            snapshot=snapshot,
            target_positions=positions,
            holding_reviews=reviews,
            verified_addition_quotes=addition_quotes,
            budget=budget,
            strategy=strategy,
        )
        turnover = _calculate_target_turnover(snapshot, positions)
        reasons = _major_rebalance_reasons(
            snapshot=snapshot,
            assessment=assessment,
            target_positions=positions,
            target_turnover=turnover,
        )
        comparisons.append(
            {
                "option_id": option.option_id,
                "target_turnover": turnover,
                "major_rebalance_reasons": reasons,
                "current_metrics": current_metrics.model_dump(mode="json", exclude={"holdings", "facts"}),
                "aspirational_target_metrics": target_evidence.model_dump(mode="json", exclude={"holdings", "facts"}),
                "historical_comparison_window": {
                    "start": min(common_dates) if common_dates else None,
                    "end": max(common_dates) if common_dates else None,
                    "observations": len(common_dates),
                    "scope": "Common trading dates across current holdings and all target alternatives.",
                },
                "next_funded_step": _funded_target_preview(snapshot, positions, calculated),
                "limitations": [
                    "Target statistics assume constant target weights at current verified prices, not realized returns.",
                    "The funded step is a preview; execution costs, taxes, slippage and later contributions are excluded.",
                    "LongTerm retained overweight positions are not sold, so immediate and aspirational weights can differ.",
                ],
            }
        )
    return comparisons, addition_quotes


async def _select_review_target(
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    alternatives: list[_TargetOption],
    comparisons: list[dict],
    *,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioTargetDraft:
    """Independently challenge the assessment and select an existing feasible target.

    The independent reviewer receives checked research, application financial inputs
    and quantitative comparisons, not another model's critique. It cannot create
    weights, securities or trades. An explicit refusal to approve any target or an
    unknown option ID prevents finalization; other material concerns remain explicit.
    """
    context = {
        "REVIEW_INPUT_JSON": json.dumps(
            {
                "portfolio_id": portfolio_id,
                "snapshot": snapshot.model_dump(mode="json"),
                "investor_theme": investor_theme,
                "strategy": strategy,
                "financial_evidence": financial_data.model_dump(mode="json"),
            },
            sort_keys=True,
        ),
        "ASSESSMENT_JSON": assessment.model_dump_json(),
        "RESEARCH_JSON": research.model_dump_json(),
        "OPTIONS_JSON": json.dumps([option.model_dump(mode="json") for option in alternatives], sort_keys=True),
        "COMPARISONS_JSON": json.dumps(comparisons, sort_keys=True),
    }
    options = {option.option_id: option for option in alternatives}
    decision, _, _ = await _run_review_task(
        _DECIDE_TASK,
        _render_review_prompt(_DECIDE_PROMPT, context),
        snapshot,
        _TargetDecision,
        portfolio_id=portfolio_id,
    )
    if decision.selected_option_id == "NO_SUPPORTED_OPTION":
        raise PortfolioReviewAIError("Portfolio review has no independently supported target")
    if decision.selected_option_id not in options:
        raise PortfolioReviewAIError("Portfolio review decision selected an unknown target option")
    target = options[decision.selected_option_id].target.model_copy(deep=True)
    target.summary = decision.summary
    target.data_gaps = list(dict.fromkeys([*decision.data_gaps, *target.data_gaps]))[:20]
    _validate_target(target, snapshot, research, assessment)
    return target


def _create_action_plan(
    *,
    assessment: _PortfolioAssessmentDraft,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    calculated_actions: _CalculatedActions,
) -> _PortfolioActionPlanDraft:
    """Explain already-calculated actions using accepted holding and target rationales.

    Returns:
        The unchanged whole-share action set, cash allocation and deterministic
        action-category priority. Explanations reuse validated judgments; no AI
        request can change a quantity, price, budget, action or source reference.
    """
    reviews = {review.ticker: review for review in assessment.holding_reviews}
    targets = {position.ticker: position for position in target_positions}
    actions = []
    for priority, candidate in enumerate(calculated_actions.candidates, 1):
        basis = targets[candidate.ticker].rationale if candidate.ticker in targets else reviews[candidate.ticker].thesis
        actions.append(
            _PortfolioActionReasoning(
                action_id=candidate.action_id,
                priority=priority,
                reasoning=f"{candidate.instruction} {basis}"[:4000],
            )
        )
    draft = _PortfolioActionPlanDraft(summary=assessment.summary, actions=actions)
    _validate_action_plan_draft(draft, calculated_actions.candidates)
    return draft


def _render_review_prompt(file_name: str, replacements: dict[str, str]) -> str:
    """Render data only after static trusted instructions.

    Raises:
        PromptLoadError: If a template lacks the trust separator or interpolates
            input data into trusted instructions.
    """
    instructions, separator, _ = ai_prompt_utils.load_prompt(file_name).partition(_PROMPT_DATA_SEPARATOR)
    if not separator or "{{" in instructions or not instructions.strip():
        raise ai_prompt_utils.PromptLoadError("Portfolio review prompts require static instructions and separate data")
    return ai_prompt_utils.render_prompt(file_name, replacements)


async def _execute_stage(
    task_id: str,
    prompt: str,
    *,
    country: str,
    response_model: type[models_ai.StrictAIModel],
    schema_name: str,
    stage_name: str,
    required: bool = True,
    allow_web_search: bool = True,
) -> ai_helper.LLMResponse:
    system_prompt, separator, data_prompt = prompt.partition(_PROMPT_DATA_SEPARATOR)
    if not separator or "{{" in system_prompt or not system_prompt.strip() or not data_prompt.strip():
        raise ai_prompt_utils.PromptLoadError("Portfolio review prompts require static instructions and separate data")
    try:
        response = await ai_helper.ai_exec_task(
            task_id,
            data_prompt.strip(),
            system_prompt=system_prompt.strip(),
            country=country,
            response_json_schema=response_model.model_json_schema(),
            schema_name=schema_name,
            allow_web_search=allow_web_search and task_id == _RESEARCH_TASK,
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        if required:
            logging.exception("[Portfolio Review] %s provider call failed.", stage_name.capitalize())
        else:
            logging.warning(
                "[Portfolio Review] %s provider unavailable (%s).", stage_name.capitalize(), type(exc).__name__
            )
        raise PortfolioReviewAIError(f"Portfolio review {stage_name} provider failed") from exc
    if response.is_error:
        if required:
            logging.error(
                "[Portfolio Review] %s failed: %s",
                stage_name.capitalize(),
                response.error_msg,
            )
        raise PortfolioReviewAIError(f"Portfolio review {stage_name} failed")
    logging.info(
        "[Portfolio Review] %s completed: input_tokens=%d output_tokens=%d reasoning_tokens=%d duration_ms=%d.",
        stage_name,
        response.tokens_prompt,
        response.tokens_completion,
        response.tokens_thought,
        response.time_taken_ms,
    )
    return response


async def _run_review_task(
    task_id: str,
    prompt: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    response_model: type[models_ai.StrictAIModel],
    *,
    portfolio_id: str,
    allow_web_search: bool = True,
) -> tuple[models_ai.StrictAIModel, list[str], datetime]:
    """Return schema-validated stage data and provider attribution with hourly caching.

    Both trusted instructions and data, model settings and response schema
    participate in the cache identity. Returned portfolio identities must match.
    """
    allow_web_search = allow_web_search and task_id == _RESEARCH_TASK
    namespace = f"portfolio-review:{task_id}" + ("" if allow_web_search else ":no-web")
    key = _stage_cache_key(namespace, prompt, response_model, task_id)
    cached = await cache.get(key)
    if cached is not None:
        try:
            result = response_model.model_validate(cached["result"])
            citations = cached["citation_urls"]
            accessed_at = datetime.fromisoformat(cached["accessed_at"])
            if not isinstance(citations, list) or not all(isinstance(url, str) for url in citations):
                raise ValueError("invalid cached citation URLs")
            if accessed_at.tzinfo is None or getattr(result, "portfolio_id", portfolio_id) != portfolio_id:
                raise ValueError("invalid cached identity or retrieval time")
            return result, citations, accessed_at
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise RuntimeError(f"Portfolio review {task_id} cache contains an invalid value") from exc
    response = await _execute_stage(
        task_id,
        prompt,
        country=snapshot.country,
        response_model=response_model,
        schema_name=task_id.lower(),
        stage_name=task_id.lower(),
        allow_web_search=allow_web_search,
    )
    try:
        result = response_model.model_validate_json(response.completion)
        if getattr(result, "portfolio_id", portfolio_id) != portfolio_id:
            raise ValueError("stage changed the portfolio identity")
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", task_id, exc)
        raise PortfolioReviewAIError(f"Portfolio review {task_id} returned invalid structured data") from exc
    accessed_at = datetime.now(UTC)
    await cache.set(
        key,
        {
            "result": result.model_dump(mode="json"),
            "citation_urls": response.citation_urls,
            "accessed_at": accessed_at.isoformat(),
        },
        ttl=_ANALYSIS_CACHE_TTL,
    )
    return result, response.citation_urls, accessed_at


def _review_research_scopes(
    snapshot: models_review.PortfolioReviewSnapshot,
    plan: _PortfolioReviewPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> list[list[_ReviewResearchScope]]:
    """Group mandatory issuer and exposure coverage without model-driven call fan-out.

    Returns:
        Five-issuer packs, six-topic market/exposure packs, and at most one
        optional candidate pack containing two advisory queries. Every issuer
        and known ten-percent sector or industry remains covered. Unstated
        geographic exposure is never inferred from tickers or fund domicile.
    """
    tickers = [holding.ticker for holding in snapshot.holdings]
    batches = [
        [
            _ReviewResearchScope(
                category="Issuer",
                affected_tickers=tickers[offset : offset + _ISSUERS_PER_RESEARCH_BATCH],
                question="Establish decision-useful, dated business/fund, financial or income sustainability, "
                "valuation, liquidity, material-risk and catalyst evidence for EVERY assigned issuer. "
                "Return one or two concise material findings per issuer, not one generic finding for the group. "
                f"Address these investor-specific questions: {json.dumps(plan.holding_questions)}",
            )
        ]
        for offset in range(0, len(tickers), _ISSUERS_PER_RESEARCH_BATCH)
    ]
    context_scopes = [
        _ReviewResearchScope(
            category="Macro",
            affected_tickers=tickers,
            country_scope=snapshot.country,
            question=f"Establish dated official growth, inflation and policy conditions for {snapshot.country}; "
            "explain actual portfolio transmission and relevant foreign exposures, without forecasts.",
        ),
        _ReviewResearchScope(
            category="Portfolio",
            affected_tickers=tickers,
            question="Research material portfolio-level questions not already established by application financial "
            f"facts. Strengths: {json.dumps(plan.strength_questions)}; risks: {json.dumps(plan.risk_questions)}; "
            f"target tradeoffs: {json.dumps(plan.target_design_questions)}. Never invent correlations or returns.",
        ),
        *_material_review_scopes(snapshot, financial_data),
    ]
    batches.extend(
        context_scopes[offset : offset + _TOPICS_PER_RESEARCH_BATCH]
        for offset in range(0, len(context_scopes), _TOPICS_PER_RESEARCH_BATCH)
    )
    if plan.candidate_addition_queries:
        batches.append(
            [
                _ReviewResearchScope(
                    category="Portfolio",
                    affected_tickers=tickers,
                    candidate_search=True,
                    question="Research at most two suitable non-held candidates for these optional questions: "
                    f"{json.dumps(plan.candidate_addition_queries[:2])}. Establish canonical identity, dated facts, "
                    "material risks and diversification tradeoffs. Do not recommend unsupported candidates.",
                )
            ]
        )
    return batches


def _material_review_scopes(
    snapshot: models_review.PortfolioReviewSnapshot,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> list[_ReviewResearchScope]:
    """Identify known sector and industry exposures at or above ten percent."""
    weights = {holding.ticker: holding.current_allocation for holding in snapshot.holdings}
    scopes = []
    for sector, weight in financial_data.sector_exposures.items():
        if weight < 0.1 - 1e-6:
            continue
        normalized = sector.casefold().replace("_", " ").strip()
        exposed = [
            holding.ticker
            for holding in financial_data.holdings
            if any(
                name.casefold().replace("_", " ").strip() == normalized and value > 0
                for name, value in holding.sector_weights.items()
            )
        ]
        scopes.append(
            _ReviewResearchScope(
                category="Sector",
                affected_tickers=exposed,
                sector=normalized,
                question=f"Establish current financial, valuation and regulatory drivers of the known {sector} "
                "exposure; distinguish actual holding transmission from generic sector commentary.",
            )
        )
    industries: dict[str, list[str]] = {}
    for holding in financial_data.holdings:
        if holding.industry:
            industries.setdefault(holding.industry.casefold().replace("_", " ").strip(), []).append(holding.ticker)
    for industry, exposed in industries.items():
        if sum(weights[ticker] for ticker in exposed) >= 0.1 - 1e-6:
            scopes.append(
                _ReviewResearchScope(
                    category="Industry",
                    affected_tickers=exposed,
                    industry=industry,
                    question=f"Establish dated demand, competition, pricing and regulatory drivers of {industry}.",
                )
            )
    return scopes


def _missing_review_research_scopes(
    claims: Collection[_PortfolioResearchClaim],
    scopes: Collection[_ReviewResearchScope],
) -> list[_ReviewResearchScope]:
    """Return mandatory assignments not established by the supplied findings.

    Issuer, sector and industry assignments retain only uncovered tickers in
    their original order. Country coverage needs a finding for the supplied
    country. Additional descriptive tags do not negate the assigned exposure.
    Optional candidate and portfolio-level questions do not require recovery.
    """
    missing = []
    for scope in scopes:
        if scope.candidate_search or scope.category not in {"Issuer", "Macro", "Sector", "Industry"}:
            continue
        matching = [
            claim
            for claim in claims
            if claim.category == scope.category
            and (scope.country_scope is None or claim.country_scope == scope.country_scope)
            and (scope.sector is None or claim.sector == scope.sector)
            and (scope.industry is None or claim.industry == scope.industry)
        ]
        if scope.category == "Macro" and matching:
            continue
        covered = {ticker for claim in matching for ticker in claim.affected_tickers}
        tickers = [ticker for ticker in scope.affected_tickers if ticker not in covered]
        if tickers:
            missing.append(scope.model_copy(update={"affected_tickers": tickers}))
    return missing


async def _research_review_scope(
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
    scopes: list[_ReviewResearchScope],
    *,
    timeout_seconds: float,
) -> _ReviewResearchPack | None:
    """Research one bounded pack and retain only its assigned, valid factual evidence.

    Issuer packs contain at most five holdings; exposure packs contain at most
    six questions. Only compact financial context is sent, never raw history.
    Invalid, oversized or unavailable results remain gaps rather than becoming
    unsupported recommendations.
    """
    tickers = {ticker for scope in scopes for ticker in scope.affected_tickers}
    scoped_snapshot = snapshot.model_copy(
        update={"holdings": [holding for holding in snapshot.holdings if holding.ticker in tickers]}
    )
    input_data = json.loads(
        _review_input_json(
            portfolio_id=portfolio_id,
            snapshot=scoped_snapshot,
            investor_theme=investor_theme,
            strategy=strategy,
            budget=plan.budget,
        )
    )
    for holding in input_data["snapshot"]["holdings"]:
        for field_name in (
            "num_shares",
            "avg_price",
            "target_allocation",
            "allocation_drift",
            "unrealized_profit_loss",
            "tags",
        ):
            holding.pop(field_name, None)
    issuer_pack = any(scope.category == "Issuer" for scope in scopes)
    financial_holdings = []
    for holding in financial_data.holdings:
        if holding.ticker not in tickers:
            continue
        if issuer_pack:
            record = {
                **holding.model_dump(
                    mode="json",
                    exclude={"top_holdings", "bond_ratings", "data_gaps"},
                ),
                "top_holdings": dict(sorted(holding.top_holdings.items(), key=lambda item: -item[1])[:10]),
                "data_gaps": holding.data_gaps[:4],
            }
        else:
            record = holding.model_dump(
                mode="json",
                include={
                    "ticker",
                    "quote_type",
                    "issuer_country",
                    "asset_classes",
                    "sector",
                    "industry",
                    "sector_weights",
                },
            )
        financial_holdings.append(record)
    prompt = _render_review_prompt(
        _RESEARCH_PROMPT,
        {
            "MARKET_DATE": snapshot.as_of.date().isoformat(),
            "REVIEW_INPUT_JSON": json.dumps(input_data, sort_keys=True),
            "PLAN_JSON": json.dumps(
                {
                    "scope": scopes[0].model_dump(mode="json"),
                    "additional_scopes": [scope.model_dump(mode="json") for scope in scopes[1:]],
                    "financial_context": {
                        "holdings": financial_holdings,
                        "sector_exposures": financial_data.sector_exposures,
                        "asset_class_exposures": financial_data.asset_class_exposures,
                        "known_underlying_exposures": dict(
                            sorted(financial_data.known_underlying_exposures.items(), key=lambda item: -item[1])[:20]
                        ),
                        "data_gaps": financial_data.data_gaps[:6],
                    },
                }
            ),
        },
    )
    cache_key = _stage_cache_key(f"portfolio-review:{_RESEARCH_TASK}", prompt, _ReviewResearchSlice, _RESEARCH_TASK)
    try:
        if len(prompt.encode("utf-8")) > _RESEARCH_INPUT_MAX_BYTES:
            raise ValueError("research input exceeds its compact evidence budget")
        result, citations, accessed_at = await asyncio.wait_for(
            _run_review_task(_RESEARCH_TASK, prompt, snapshot, _ReviewResearchSlice, portfolio_id=portfolio_id),
            timeout=timeout_seconds,
        )
        data = result.model_dump()
        claims = []
        for claim in data["claims"]:
            assigned = next(
                (
                    scope
                    for scope in scopes
                    if claim["category"] == scope.category
                    and set(claim["affected_tickers"]).issubset(scope.affected_tickers)
                    and (scope.country_scope is None or claim["country_scope"] == scope.country_scope)
                    and (
                        scope.sector is None
                        or (claim["sector"] or "").casefold().replace("_", " ").strip() == scope.sector
                    )
                    and (
                        scope.industry is None
                        or (claim["industry"] or "").casefold().replace("_", " ").strip() == scope.industry
                    )
                ),
                None,
            )
            if assigned is not None:
                if assigned.sector is not None:
                    claim["sector"] = assigned.sector
                if assigned.industry is not None:
                    claim["industry"] = assigned.industry
                claims.append(claim)
        data["claims"] = claims
        if not any(scope.candidate_search for scope in scopes):
            data["additions"] = []
        repaired = _repair_research_references(_ReviewResearchSlice.model_validate(data))
        ai_reference_utils.validate_reference_registry(repaired.references, repaired)
        if _missing_review_research_scopes(repaired.claims, scopes):
            await cache.delete(cache_key)
        return _ReviewResearchPack(repaired, citations, accessed_at, cache_key, scopes)
    except (TimeoutError, PortfolioReviewAIError, TypeError, ValueError, ValidationError) as exc:
        await cache.delete(cache_key)
        logging.warning("[Portfolio Review] %s research pack unavailable (%s).", scopes[0].category, type(exc).__name__)
        if isinstance(exc, TimeoutError) or isinstance(
            exc.__cause__, (TimeoutError, openai.APITimeoutError, ai_helper.LLMRateLimitError)
        ):
            raise _TemporaryResearchUnavailable("Mandatory source research was temporarily unavailable") from exc
        return None


def _merge_review_research(
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    packs: list[_ReviewResearchPack],
    gaps: list[str],
) -> _PortfolioResearch:
    """Merge canonical source identities, reissue evidence IDs and preserve retrieval times.

    Sources shared across slices are deduplicated. Claims are interleaved so a
    single issuer cannot consume the whole budget. Unsupported/orphan links are
    never guessed; omitted evidence remains an explicit gap.
    """
    sources = {}
    id_map = {}
    retrieval_times = {}
    citations = []
    for entry in packs:
        pack, urls, accessed_at = entry.research, entry.citation_urls, entry.accessed_at
        ai_reference_utils.validate_reference_registry(pack.references, pack)
        citations.extend(urls)
        gaps.extend(pack.data_gaps)
        for reference in pack.references:
            url = ai_reference_utils.normalize_url(str(reference.url))
            sources.setdefault(url, reference)
            id_map[reference.id] = sources[url].id
            retrieval_times[url] = max(retrieval_times.get(url, accessed_at), accessed_at)
    batches = []
    additions = []
    for entry in packs:
        pack = entry.research
        remapped = ai_reference_utils.remap_reference_ids(pack, id_map)
        batches.append(remapped["claims"])
        additions.extend(remapped["additions"])
    claims = []
    used_ids: set[str] = set()
    seen = set()
    omitted = 0
    ordered = [
        batch[index]
        for index in range(max((len(batch) for batch in batches), default=0))
        for batch in batches
        if index < len(batch)
    ]
    for claim in ordered:
        identity = json.dumps({key: value for key, value in claim.items() if key != "id"}, sort_keys=True, default=str)
        if identity in seen:
            continue
        seen.add(identity)
        if len(claims) == 300 or len(used_ids | set(claim["reference_ids"])) > 100:
            omitted += 1
            continue
        claims.append(claim)
        used_ids.update(claim["reference_ids"])
    selected_additions = []
    seen_additions = set()
    for addition in additions:
        if addition["ticker"] in seen_additions:
            continue
        seen_additions.add(addition["ticker"])
        if len(selected_additions) == 5 or len(used_ids | set(addition["reference_ids"])) > 100:
            omitted += 1
            continue
        selected_additions.append(addition)
        used_ids.update(addition["reference_ids"])
    if omitted:
        gaps.insert(0, f"Omitted {omitted} research item(s) to preserve the bounded evidence registry.")
    draft = _PortfolioResearchDraft(
        portfolio_id=portfolio_id,
        claims=claims,
        additions=selected_additions,
        data_gaps=list(dict.fromkeys(gaps))[:20],
        references=[source for source in sources.values() if source.id in used_ids],
    )
    draft = _verify_research_additions(draft, snapshot)
    research = _finalize_research_references(
        draft, citations, accessed_at=max((entry.accessed_at for entry in packs), default=snapshot.as_of)
    )
    research.as_of = snapshot.as_of
    research.references = [
        reference.model_copy(
            update={"accessed_at": retrieval_times[ai_reference_utils.normalize_url(str(reference.url))]}
        )
        for reference in research.references
    ]
    return research


def _validate_review_coverage(
    research: _PortfolioResearch,
    snapshot: models_review.PortfolioReviewSnapshot,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> None:
    """Require usable issuer/country/exposure coverage, including explicit provisional findings."""
    if not research.audited:
        raise ValueError("mandatory coverage has not been independently checked")
    _validate_research_coverage(research, snapshot)
    if not any(claim.category == "Macro" and claim.country_scope == snapshot.country for claim in research.claims):
        raise ValueError("dated supplied-country macro evidence is missing")
    for scope in _missing_review_research_scopes(research.claims, _material_review_scopes(snapshot, financial_data)):
        exposure = scope.sector if scope.category == "Sector" else scope.industry
        raise ValueError(
            f"material {scope.category.lower()} evidence is incomplete for {exposure!r}: "
            f"missing holding transmission for {sorted(scope.affected_tickers)}"
        )


async def _audit_review_research(
    research: _PortfolioResearch,
    snapshot: models_review.PortfolioReviewSnapshot,
    *,
    ledger: _ReviewEvidenceLedger,
) -> _PortfolioResearch:
    """Verify proposed facts against captured passages, never a second web search."""
    await _capture_review_sources(research, ledger)
    research = research.model_copy(
        update={
            "references": [
                source.model_copy(
                    update={"accessed_at": ledger.captures[source.id].document.accessed_at}
                    if ledger.captures[source.id].document is not None
                    else {}
                )
                for source in research.references
            ]
        }
    )
    items = [
        {"evidence_id": item.id, **item.model_dump(mode="json", exclude={"id"})}
        for item in [*research.claims, *research.additions]
    ]
    items.sort(key=lambda item: tuple(item["reference_ids"]))
    batches = []
    batch = []
    source_ids: set[str] = set()
    unavailable = {}
    for item in items:
        captures = [ledger.captures[source_id] for source_id in item["reference_ids"]]
        if any(capture.reason == "UnsafeURL" for capture in captures):
            unavailable[item["evidence_id"]] = "UnsafeSource"
            continue
        if not any(ledger.captures[source_id].document is not None for source_id in item["reference_ids"]):
            unavailable[item["evidence_id"]] = (
                "SourceUnavailable"
                if all(capture.reason in _PROVISIONAL_CAPTURE_REASONS for capture in captures)
                else "SourceRejected"
            )
            continue
        candidate = [*batch, item]
        if batch and (
            len(candidate) > _AUDIT_ITEMS_PER_BATCH
            or len(source_ids | set(item["reference_ids"])) > _AUDIT_SOURCES_PER_BATCH
            or len(_review_audit_input(research, candidate, ledger).encode("utf-8")) > _AUDIT_INPUT_MAX_BYTES
        ):
            batches.append(batch)
            batch, source_ids = [], set()
        if len(_review_audit_input(research, [item], ledger).encode("utf-8")) > _AUDIT_INPUT_MAX_BYTES:
            unavailable[item["evidence_id"]] = "InputCapacity"
            continue
        batch.append(item)
        source_ids.update(item["reference_ids"])
    if batch:
        batches.append(batch)
    checks = []
    assigned_passages = {}
    check_cache_keys = {}
    for batch in batches:
        remaining = ledger.deadline - asyncio.get_running_loop().time()
        if remaining <= 0 or ledger.audit_calls >= _MAX_AUDIT_CALLS:
            reason = "EvidenceDeadline" if remaining <= 0 else "AuditCapacity"
            unavailable.update({item["evidence_id"]: reason for item in batch})
            continue
        audit_input = _review_audit_input(research, batch, ledger)
        input_data = json.loads(audit_input)
        passages = {
            passage["id"]: document["source_id"]
            for document in input_data["documents"]
            for passage in document["passages"]
        }
        for item in batch:
            assigned_passages[item["evidence_id"]] = passages
        if not passages:
            unavailable.update({item["evidence_id"]: "InputCapacity" for item in batch})
            continue
        ledger.audit_calls += 1
        result = await _verify_review_batch(
            research,
            snapshot,
            batch,
            min(_SLICE_TIMEOUT_SECONDS, remaining),
            audit_input=audit_input,
        )
        if result is not None:
            audit, cache_key = result
            checks.extend(audit.checks)
            check_cache_keys.update({item["evidence_id"]: cache_key for item in batch})
        else:
            unavailable.update({item["evidence_id"]: "VerificationTimeout" for item in batch})
    first_rejection = len(ledger.rejections)
    checked = _apply_review_audit(research, checks, assigned_passages, unavailable, ledger)
    malformed_keys = {
        check_cache_keys[rejection["evidence_id"]]
        for rejection in ledger.rejections[first_rejection:]
        if rejection["evidence_id"] in check_cache_keys
        and rejection["reason"]
        in {
            "MissingCheck",
            "DuplicateCheck",
            "MissingSupport",
            "InvalidSourceLink",
            "MissingPassage",
            "UnknownPassage",
            "MissingSourcePassage",
        }
    }
    for key in malformed_keys:
        await cache.delete(key)
    return checked


async def _capture_review_sources(research: _PortfolioResearch, ledger: _ReviewEvidenceLedger) -> None:
    """Capture each proposed URL at most once in the shared evidence window."""
    unseen = [source for source in research.references if source.id not in ledger.captures]

    async def capture(source):
        remaining = ledger.deadline - asyncio.get_running_loop().time()
        try:
            result = (
                await asyncio.wait_for(portfolio_review_sources.capture_source(str(source.url)), timeout=remaining)
                if remaining > 0
                else portfolio_review_sources.SourceCapture(document=None, reason="EvidenceDeadline")
            )
        except TimeoutError:
            result = portfolio_review_sources.SourceCapture(document=None, reason="Timeout")
        ledger.captures[source.id] = result
        if result.document is None:
            logging.warning(
                "[Portfolio Review] Source capture unavailable: source_id=%s reason=%s.", source.id, result.reason
            )
        elif result.document.truncated:
            gap = "Some source documents were only partially accessible; findings use the available dated sections."
            research.data_gaps = list(dict.fromkeys([gap, *research.data_gaps]))[:20]

    capacity = max(0, _MAX_CAPTURED_SOURCES - len(ledger.captures))
    for source in unseen[capacity:]:
        ledger.captures[source.id] = portfolio_review_sources.SourceCapture(document=None, reason="SourceCapacity")
    for offset in range(0, min(len(unseen), capacity), 4):
        await asyncio.gather(*(capture(source) for source in unseen[offset : min(offset + 4, capacity)]))


def _review_audit_input(
    research: _PortfolioResearch,
    items: list[dict],
    ledger: _ReviewEvidenceLedger,
) -> str:
    """Package immutable source context, without weights, budget or new retrieval."""
    used = ai_reference_utils.collect_reference_ids(items)
    documents = [
        ledger.captures[source_id].document
        for source_id in sorted(used)
        if ledger.captures[source_id].document is not None
    ]
    document_inputs = [
        {
            "source_id": document.source_id,
            "url": document.url,
            "final_url": document.final_url,
            "content_id": document.content_id,
            "accessed_at": document.accessed_at.isoformat(),
            "truncated": document.truncated,
            "excerpted": False,
            "passages": [],
        }
        for document in documents
    ]
    data = {
        "as_of": research.as_of.isoformat(),
        "evidence": items,
        "references": [source.model_dump(mode="json") for source in research.references if source.id in used],
        "documents": document_inputs,
    }
    remaining = _AUDIT_INPUT_MAX_BYTES - len(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    # Split the pack rather than shrinking away the source support needed to check it.
    per_document = min(8000, max(4000, (remaining - 256) // max(1, len(documents))))
    for document, context in zip(documents, document_inputs, strict=True):
        queries = [
            " ".join(
                [
                    item.get("text", item.get("fit", "")),
                    item.get("source_locator") or "",
                    item.get("sector") or "",
                    item.get("industry") or "",
                    *item.get("affected_tickers", [item.get("ticker", "")]),
                ]
            )
            for item in items
            if document.source_id in item["reference_ids"]
        ]
        context["passages"] = [
            dataclasses.asdict(passage)
            for passage in portfolio_review_sources.select_passages(document, queries, max_bytes=per_document)
        ]
        context["excerpted"] = sum(len(passage["text"]) for passage in context["passages"]) < len(
            document.text.replace("\n", "")
        )
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


async def _verify_review_batch(
    research: _PortfolioResearch,
    snapshot: models_review.PortfolioReviewSnapshot,
    items: list[dict],
    timeout_seconds: float,
    *,
    audit_input: str,
) -> tuple[_EvidenceAudit, str] | None:
    """Check assigned facts against captured passages with web tools disabled."""
    prompt = _render_review_prompt(
        _VERIFY_PROMPT,
        {"RESEARCH_JSON": audit_input},
    )
    try:
        audit, _, _ = await asyncio.wait_for(
            _run_review_task(
                _VERIFY_TASK,
                prompt,
                snapshot,
                _EvidenceAudit,
                portfolio_id=research.portfolio_id,
                allow_web_search=False,
            ),
            timeout=timeout_seconds,
        )
        assigned_ids = {item["evidence_id"] for item in items}
        returned_ids = [check.evidence_id for check in audit.checks]
        key = _stage_cache_key(f"portfolio-review:{_VERIFY_TASK}:no-web", prompt, _EvidenceAudit, _VERIFY_TASK)
        if set(returned_ids) != assigned_ids or len(returned_ids) != len(assigned_ids):
            await cache.delete(key)
        return audit, key
    except TimeoutError as exc:
        logging.warning("[Portfolio Review] Source verification unavailable (%s).", type(exc).__name__)
        return None


def _apply_review_audit(
    research: _PortfolioResearch,
    checks: list[_ClaimSupportCheck],
    assigned_passages: dict[str, dict[str, str]],
    unavailable: dict[str, str],
    ledger: _ReviewEvidenceLedger,
) -> _PortfolioResearch:
    """Retain supported facts and provisional proposals without weakening proof integrity."""
    by_id: dict[str, list[_ClaimSupportCheck]] = {}
    evidence = [*research.claims, *research.additions]
    known = {item.id for item in evidence}
    orphan_count = 0
    for check in checks:
        if check.evidence_id not in known:
            orphan_count += 1
            continue
        by_id.setdefault(check.evidence_id, []).append(check)
    source_map = {reference.id: reference for reference in research.references}
    retained = {}
    provisional = {}
    for item in evidence:
        candidates = by_id.get(item.id, [])
        reason = unavailable.get(item.id)
        check = None
        links = None
        if reason is None and len(candidates) != 1:
            reason = "MissingCheck" if not candidates else "DuplicateCheck"
        elif reason is None:
            check = candidates[0]
            links = ai_reference_utils.filter_reference_ids(check.reference_ids, item.reference_ids)
            passages = assigned_passages.get(item.id, {})
            reporting_date = item.data_as_of
            if reporting_date is not None and reporting_date.tzinfo is None:
                reporting_date = reporting_date.replace(tzinfo=UTC)
            if links.removed_ids or len(check.reference_ids) != len(set(check.reference_ids)):
                reason = "InvalidSourceLink"
            elif (
                len(check.passage_ids) != len(set(check.passage_ids))
                or any(passage_id not in passages for passage_id in check.passage_ids)
                or any(passages[passage_id] not in item.reference_ids for passage_id in check.passage_ids)
            ):
                reason = "UnknownPassage"
            elif check.status != "Supported":
                reason = check.status
            elif check.source_quality == "Unclear":
                reason = "UnclearSource"
            elif check.freshness not in {"Current", "Contextual"}:
                reason = "UnconfirmedDate"
            elif not (
                check.supporting_summary
                and check.supporting_summary.strip()
                and check.source_locator
                and check.source_locator.strip()
            ):
                reason = "MissingSupport"
            elif not links.reference_ids:
                reason = "InvalidSourceLink"
            elif not check.passage_ids:
                reason = "MissingPassage"
            elif any(passages[passage_id] not in links.reference_ids for passage_id in check.passage_ids):
                reason = "UnknownPassage"
            elif {passages[passage_id] for passage_id in check.passage_ids} != set(links.reference_ids):
                reason = "MissingSourcePassage"
            elif reporting_date is None or not 0 <= (research.as_of - reporting_date).total_seconds() <= 400 * 86400:
                reason = "InvalidReportingDate"
        reporting_date = item.data_as_of
        if reporting_date is not None and reporting_date.tzinfo is None:
            reporting_date = reporting_date.replace(tzinfo=UTC)
        if reporting_date is not None and reporting_date > research.as_of:
            reason = "InvalidReportingDate"
        if any(
            source_map[source_id].published_at is not None and source_map[source_id].published_at > research.as_of
            for source_id in item.reference_ids
        ):
            reason = "FutureSource"
        if reason in {"Unconfirmed", "SourceUnavailable"}:
            provisional[item.id] = reason
            retained[item.id] = item.model_copy(update={"supporting_summary": None, "source_locator": None})
            logging.warning(
                "[Portfolio Review] Evidence retained as provisional: evidence_id=%s category=%s tickers=%s reason=%s.",
                item.id,
                getattr(item, "category", "Candidate"),
                json.dumps(getattr(item, "affected_tickers", [getattr(item, "ticker", "")])),
                reason,
            )
        elif reason is not None:
            rejection = {
                "evidence_id": item.id,
                "category": getattr(item, "category", "Candidate"),
                "affected_tickers": getattr(item, "affected_tickers", [getattr(item, "ticker", "")]),
                "reason": reason,
                "source_urls": [str(source_map[source_id].url) for source_id in item.reference_ids],
            }
            ledger.rejections.append(rejection)
            logging.warning(
                "[Portfolio Review] Evidence rejected: evidence_id=%s category=%s tickers=%s reason=%s.",
                item.id,
                rejection["category"],
                json.dumps(rejection["affected_tickers"]),
                reason,
            )
        else:
            retained[item.id] = item.model_copy(
                update={
                    "reference_ids": links.reference_ids,
                    "supporting_summary": check.supporting_summary.strip(),
                    "source_locator": check.source_locator.strip(),
                }
            )
    data = research.model_dump()
    data["claims"] = [retained[claim.id].model_dump() for claim in research.claims if claim.id in retained]
    data["additions"] = [
        retained[addition.id].model_dump() for addition in research.additions if addition.id in retained
    ]
    used = ai_reference_utils.collect_reference_ids(data)
    sources = [reference for reference in research.references if reference.id in used]
    canonical = ai_reference_utils.canonicalize_reference_sources(
        sources,
        [str(source.url) for source in sources if source.is_verified],
        accessed_at=research.as_of,
    )
    data = ai_reference_utils.remap_reference_ids(data, canonical.id_map)
    retrieval_times = {canonical.id_map[source.id]: source.accessed_at for source in sources}
    data["references"] = [
        {**source.model_dump(), "accessed_at": retrieval_times[source.id]} for source in canonical.references
    ]
    removed = len(evidence) - len(retained)
    if removed or orphan_count:
        data["data_gaps"] = [
            "Some proposed findings could not be substantiated from accessible dated sources and were excluded.",
            *data["data_gaps"][:19],
        ]
        logging.warning(
            "[Portfolio Review] Source checks excluded %d item(s); unknown_check_ids=%d.", removed, orphan_count
        )
    data["audited"] = True
    data["provisional_evidence"] = provisional
    try:
        result = _PortfolioResearch.model_validate(data)
        ai_reference_utils.validate_reference_registry(result.references, result)
        return result
    except (ValueError, ValidationError) as exc:
        raise PortfolioReviewAIError("Portfolio review could not verify sufficient source evidence") from exc


def _repair_research_references(
    research: _PortfolioResearchResponse,
) -> _PortfolioResearchDraft | _ReviewResearchSlice:
    research_data = research.model_dump()
    registry_ids = {reference.id for reference in research.references}
    missing_ids: set[str] = set()
    dropped_claims = 0
    dropped_additions = 0

    repaired_claims = []
    for claim in research_data["claims"]:
        unknown_ids = set(claim["reference_ids"]) - registry_ids
        missing_ids.update(unknown_ids)
        valid_ids = [reference_id for reference_id in claim["reference_ids"] if reference_id in registry_ids]
        if not valid_ids:
            dropped_claims += 1
            continue
        claim["reference_ids"] = list(dict.fromkeys(valid_ids))
        repaired_claims.append(claim)
    research_data["claims"] = repaired_claims

    repaired_additions = []
    for addition in research_data["additions"]:
        unknown_ids = set(addition["reference_ids"]) - registry_ids
        missing_ids.update(unknown_ids)
        valid_ids = [reference_id for reference_id in addition["reference_ids"] if reference_id in registry_ids]
        if not valid_ids:
            dropped_additions += 1
            continue
        addition["reference_ids"] = list(dict.fromkeys(valid_ids))
        repaired_additions.append(addition)
    research_data["additions"] = repaired_additions

    used_ids = ai_reference_utils.collect_reference_ids(research_data)
    research_data["references"] = [
        reference for reference in research_data["references"] if reference["id"] in used_ids
    ]
    if missing_ids or dropped_claims or dropped_additions:
        missing_text = ", ".join(sorted(missing_ids)) or "none"
        warning = f"Ignored missing source IDs: {missing_text}."
        if dropped_claims:
            warning += f" Removed {dropped_claims} unsupported claim(s)."
        if dropped_additions:
            warning += f" Removed {dropped_additions} unsupported addition candidate(s)."
        research_data["data_gaps"] = [*research_data["data_gaps"][:19], warning]
        logging.warning("[Portfolio Review] %s", warning)
    model = _ReviewResearchSlice if isinstance(research, _ReviewResearchSlice) else _PortfolioResearchDraft
    return model.model_validate(research_data)


def _validate_research_coverage(
    research: _PortfolioResearchDraft,
    snapshot: models_review.PortfolioReviewSnapshot,
) -> None:
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    claim_tickers = {ticker for claim in research.claims for ticker in claim.affected_tickers}
    unknown_claim_tickers = claim_tickers - current_tickers
    if unknown_claim_tickers:
        raise ValueError(f"research claims contain unknown current tickers: {sorted(unknown_claim_tickers)}")
    missing_tickers = current_tickers - claim_tickers
    if missing_tickers:
        raise ValueError(f"research did not cover current tickers: {sorted(missing_tickers)}")
    issuer_tickers = {
        ticker for claim in research.claims if claim.category == "Issuer" for ticker in claim.affected_tickers
    }
    if current_tickers - issuer_tickers:
        raise ValueError(f"research lacks substantive issuer evidence: {sorted(current_tickers - issuer_tickers)}")
    addition_tickers = {addition.ticker for addition in research.additions}
    duplicates = current_tickers & addition_tickers
    if duplicates:
        raise ValueError(f"research additions duplicate current holdings: {sorted(duplicates)}")


def _verify_research_additions(
    research: _PortfolioResearchDraft,
    snapshot: models_review.PortfolioReviewSnapshot,
) -> _PortfolioResearchDraft:
    if not research.additions:
        return research

    verification = portfolio_verification.verify_candidate_identities(
        [addition.ticker for addition in research.additions],
        country=snapshot.country,
        expected_currency=snapshot.currency,
    )
    identities_by_requested_ticker = {identity.requested_ticker: identity for identity in verification.identities}
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    research_data = research.model_dump(mode="python")
    verified_additions = []
    removed_tickers = set(verification.rejected_tickers)
    normalized_tickers: list[str] = []
    seen_tickers: set[str] = set()

    for addition, addition_data in zip(research.additions, research_data["additions"], strict=True):
        identity = identities_by_requested_ticker.get(addition.ticker)
        if identity is None:
            continue
        if identity.ticker in current_tickers or identity.ticker in seen_tickers:
            removed_tickers.add(addition.ticker)
            continue
        seen_tickers.add(identity.ticker)
        if identity.ticker != addition.ticker:
            normalized_tickers.append(f"{addition.ticker} -> {identity.ticker}")
        addition_data["ticker"] = identity.ticker
        addition_data["company_name"] = identity.company_name or addition.company_name
        verified_additions.append(addition_data)

    research_data["additions"] = verified_additions
    if removed_tickers or normalized_tickers:
        messages = []
        if removed_tickers:
            messages.append(f"Removed unverified addition candidate(s): {', '.join(sorted(removed_tickers))}.")
        if normalized_tickers:
            messages.append(f"Market-normalized addition ticker(s): {', '.join(normalized_tickers)}.")
        warning = " ".join(messages)
        research_data["data_gaps"] = [*research_data["data_gaps"][:19], warning]
        logging.warning("[Portfolio Review] %s", warning)

    used_ids = ai_reference_utils.collect_reference_ids(research_data)
    research_data["references"] = [
        reference for reference in research_data["references"] if reference["id"] in used_ids
    ]
    return _PortfolioResearchDraft.model_validate(research_data)


def _finalize_research_references(
    research: _PortfolioResearchDraft,
    citation_urls: list[str],
    *,
    accessed_at: datetime,
) -> _PortfolioResearch:
    canonicalized = ai_reference_utils.canonicalize_reference_sources(
        research.references,
        citation_urls,
        accessed_at=accessed_at,
    )
    research_data = ai_reference_utils.remap_reference_ids(research, canonicalized.id_map)
    if not isinstance(research_data, dict):
        raise TypeError("Remapped portfolio review research must be an object")
    research_data["as_of"] = accessed_at
    for kind, items in (("claim", research_data["claims"]), ("addition", research_data["additions"])):
        for item in items:
            identity = {
                key: value for key, value in item.items() if key not in {"id", "supporting_summary", "source_locator"}
            }
            if identity.get("data_as_of") is not None:
                identity["data_as_of"] = identity["data_as_of"].isoformat()
            item["id"] = f"review-{kind}-" + cache.generate_hourly_key(
                _WORKFLOW_VERSION, json.dumps(identity, sort_keys=True)
            )
    research_data["references"] = [reference.model_dump(mode="python") for reference in canonicalized.references]
    return _PortfolioResearch.model_validate(research_data)


def _repair_assessment_references(
    assessment: _PortfolioAssessmentDraft,
    research: _PortfolioResearch,
) -> _PortfolioAssessmentDraft:
    assessment_data = assessment.model_dump()
    evidence_by_ticker = _research_reference_ids_by_ticker(research)
    removed_ids: set[str] = set()
    dropped_strengths = 0
    dropped_risks = 0

    repaired_strengths = []
    for strength, strength_data in zip(assessment.strengths, assessment_data["strengths"], strict=True):
        supported_ids = set().union(*(evidence_by_ticker.get(ticker, set()) for ticker in strength.affected_tickers))
        filtered = ai_reference_utils.filter_reference_ids(strength.reference_ids, supported_ids)
        removed_ids.update(filtered.removed_ids)
        if not filtered.reference_ids:
            dropped_strengths += 1
            continue
        strength_data["reference_ids"] = filtered.reference_ids
        if filtered.removed_ids:
            strength_data["data_gaps"] = _append_reference_repair_gap(
                strength_data["data_gaps"],
                filtered.removed_ids,
                max_items=10,
            )
        repaired_strengths.append(strength_data)
    assessment_data["strengths"] = repaired_strengths

    repaired_risks = []
    for risk, risk_data in zip(assessment.risks, assessment_data["risks"], strict=True):
        supported_ids = set().union(*(evidence_by_ticker.get(ticker, set()) for ticker in risk.affected_tickers))
        filtered = ai_reference_utils.filter_reference_ids(risk.reference_ids, supported_ids)
        removed_ids.update(filtered.removed_ids)
        if not filtered.reference_ids:
            dropped_risks += 1
            continue
        risk_data["reference_ids"] = filtered.reference_ids
        if filtered.removed_ids:
            risk_data["data_gaps"] = _append_reference_repair_gap(
                risk_data["data_gaps"],
                filtered.removed_ids,
                max_items=10,
            )
        repaired_risks.append(risk_data)
    assessment_data["risks"] = repaired_risks

    for review, review_data in zip(
        assessment.holding_reviews,
        assessment_data["holding_reviews"],
        strict=True,
    ):
        filtered = ai_reference_utils.filter_reference_ids(
            review.reference_ids,
            evidence_by_ticker.get(review.ticker, set()),
        )
        removed_ids.update(filtered.removed_ids)
        if not filtered.reference_ids:
            raise ValueError(f"holding assessment {review.ticker} has no supported reference IDs after orphan repair")
        review_data["reference_ids"] = filtered.reference_ids
        if filtered.removed_ids:
            review_data["data_gaps"] = _append_reference_repair_gap(
                review_data["data_gaps"],
                filtered.removed_ids,
                max_items=10,
            )

    if removed_ids or dropped_strengths or dropped_risks:
        warning = f"Ignored unsupported assessment source IDs: {_format_reference_ids(removed_ids)}."
        if dropped_strengths:
            warning += f" Removed {dropped_strengths} unsupported strength(s)."
        if dropped_risks:
            warning += f" Removed {dropped_risks} unsupported risk(s)."
        assessment_data["data_gaps"] = [*assessment_data["data_gaps"][:19], warning]
        logging.warning("[Portfolio Review] %s", warning)

    return _PortfolioAssessmentDraft.model_validate(assessment_data)


def _validate_assessment(
    assessment: _PortfolioAssessmentDraft,
    snapshot: models_review.PortfolioReviewSnapshot,
    research: _PortfolioResearch,
    *,
    strategy: models_review.PortfolioReviewStrategy,
) -> None:
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    assessment_tickers = {review.ticker for review in assessment.holding_reviews}
    if assessment_tickers != current_tickers or len(assessment.holding_reviews) != len(current_tickers):
        raise ValueError("assessment must review every current holding exactly once")

    research_reference_ids = {reference.id for reference in research.references}
    unknown_reference_ids = ai_reference_utils.collect_reference_ids(assessment) - research_reference_ids
    if unknown_reference_ids:
        raise ValueError(f"assessment contains unknown reference IDs: {sorted(unknown_reference_ids)}")

    for strength in assessment.strengths:
        unknown_tickers = set(strength.affected_tickers) - current_tickers
        if unknown_tickers:
            raise ValueError(f"assessment strength contains unknown tickers: {sorted(unknown_tickers)}")
    for risk in assessment.risks:
        unknown_tickers = set(risk.affected_tickers) - current_tickers
        if unknown_tickers:
            raise ValueError(f"assessment risk contains unknown tickers: {sorted(unknown_tickers)}")

    evidence_by_ticker = _research_reference_ids_by_ticker(research)
    issuer_evidence: dict[str, set[str]] = {}
    supported_issuer_evidence: dict[str, set[str]] = {}
    for claim in research.claims:
        if claim.category == "Issuer":
            for ticker in claim.affected_tickers:
                issuer_evidence.setdefault(ticker, set()).update(claim.reference_ids)
                if claim.id not in research.provisional_evidence:
                    supported_issuer_evidence.setdefault(ticker, set()).update(claim.reference_ids)
    for review in assessment.holding_reviews:
        unsupported_ids = set(review.reference_ids) - evidence_by_ticker.get(review.ticker, set())
        if unsupported_ids:
            raise ValueError(
                f"holding assessment {review.ticker} contains unsupported reference IDs: {sorted(unsupported_ids)}"
            )
        if research.audited and not set(review.reference_ids) & issuer_evidence.get(review.ticker, set()):
            raise ValueError(f"holding assessment {review.ticker} lacks audited issuer support")
        if (
            research.audited
            and review.recommendation == "EXIT"
            and not set(review.reference_ids) & supported_issuer_evidence.get(review.ticker, set())
        ):
            raise ValueError(f"EXIT for {review.ticker} cannot rely on provisional research")
        if strategy == "LongTerm" and review.recommendation == "TRIM":
            raise ValueError("LongTerm assessment cannot recommend TRIM")
        if (
            strategy == "LongTerm"
            and review.recommendation == "EXIT"
            and review.exit_reason
            not in {
                "CriticalRisk",
                "StructuralChange",
            }
        ):
            raise ValueError("LongTerm EXIT requires a critical-risk or structural-change reason")

    researched_additions = {
        addition.ticker for addition in research.additions if addition.id not in research.provisional_evidence
    }
    unknown_additions = set(assessment.eligible_additions) - researched_additions
    if unknown_additions:
        raise ValueError(f"assessment contains unresearched additions: {sorted(unknown_additions)}")


def _repair_target_references(
    target: _PortfolioTargetDraft,
    snapshot: models_review.PortfolioReviewSnapshot,
    research: _PortfolioResearch,
) -> _PortfolioTargetDraft:
    target_data = target.model_dump()
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    evidence_by_ticker = _research_reference_ids_by_ticker(research)
    additions = {addition.ticker: set(addition.reference_ids) for addition in research.additions}
    removed_ids: set[str] = set()

    for position, position_data in zip(target.positions, target_data["positions"], strict=True):
        if position.ticker in current_tickers:
            supported_ids = evidence_by_ticker.get(position.ticker, set())
        elif position.ticker in additions:
            supported_ids = additions[position.ticker]
        else:
            continue
        filtered = ai_reference_utils.filter_reference_ids(position.reference_ids, supported_ids)
        removed_ids.update(filtered.removed_ids)
        if not filtered.reference_ids:
            raise ValueError(f"target position {position.ticker} has no supported reference IDs after orphan repair")
        position_data["reference_ids"] = filtered.reference_ids

    if removed_ids:
        warning = f"Ignored unsupported target source IDs: {_format_reference_ids(removed_ids)}."
        target_data["data_gaps"] = [*target_data["data_gaps"][:19], warning]
        logging.warning("[Portfolio Review] %s", warning)
    return _PortfolioTargetDraft.model_validate(target_data)


def _validate_target(
    target: _PortfolioTargetDraft,
    snapshot: models_review.PortfolioReviewSnapshot,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
) -> None:
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    assessment_by_ticker = {review.ticker: review for review in assessment.holding_reviews}
    expected_retained = {ticker for ticker, review in assessment_by_ticker.items() if review.recommendation != "EXIT"}
    exited = current_tickers - expected_retained
    target_tickers = {position.ticker for position in target.positions}
    if target_tickers & exited:
        raise ValueError("target retained a holding assessed as EXIT")
    if not expected_retained.issubset(target_tickers):
        raise ValueError("target omitted a current holding without validated EXIT intent")

    introduced = target_tickers - current_tickers
    unknown_additions = introduced - set(assessment.eligible_additions)
    if unknown_additions:
        raise ValueError(f"target contains ineligible additions: {sorted(unknown_additions)}")

    evidence_by_ticker = _research_reference_ids_by_ticker(research)
    additions = {addition.ticker: addition for addition in research.additions}
    for position in target.positions:
        if position.ticker in current_tickers:
            supported_ids = evidence_by_ticker[position.ticker]
        else:
            supported_ids = set(additions[position.ticker].reference_ids)
        unsupported_ids = set(position.reference_ids) - supported_ids
        if unsupported_ids:
            raise ValueError(
                f"target position {position.ticker} contains unsupported reference IDs: {sorted(unsupported_ids)}"
            )


def _research_reference_ids_by_ticker(research: _PortfolioResearch) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for claim in research.claims:
        for ticker in claim.affected_tickers:
            result.setdefault(ticker, set()).update(claim.reference_ids)
    return result


def _append_reference_repair_gap(
    data_gaps: list[str],
    removed_ids: Collection[str],
    *,
    max_items: int,
) -> list[str]:
    warning = f"Ignored unsupported source IDs: {_format_reference_ids(removed_ids)}."
    return [*data_gaps[: max_items - 1], warning]


def _format_reference_ids(reference_ids: Collection[str]) -> str:
    ordered_ids = sorted(reference_ids)
    displayed_ids = ordered_ids[:8]
    summary = ", ".join(displayed_ids) or "none"
    if len(ordered_ids) > len(displayed_ids):
        summary += f", plus {len(ordered_ids) - len(displayed_ids)} more"
    return summary


def _build_target_positions(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    target_draft: _PortfolioTargetDraft,
) -> list[models_review.PortfolioReviewTargetPosition]:
    _validate_target(target_draft, snapshot, research, assessment)
    current = {holding.ticker: holding for holding in snapshot.holdings}
    additions = {addition.ticker: addition for addition in research.additions}
    allocation_total = sum(position.allocation for position in target_draft.positions)
    return [
        models_review.PortfolioReviewTargetPosition(
            ticker=position.ticker,
            company_name=(
                current[position.ticker].company_name
                if position.ticker in current
                else additions[position.ticker].company_name
            ),
            current_allocation=(current[position.ticker].current_allocation if position.ticker in current else 0.0),
            target_allocation=position.allocation / allocation_total,
            role=_render_role(position.role_category, position.role_description),
            rationale=position.rationale,
            reference_ids=position.reference_ids,
        )
        for position in target_draft.positions
    ]


def _build_holding_reviews(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    assessment: _PortfolioAssessmentDraft,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    strategy: models_review.PortfolioReviewStrategy,
) -> list[models_review.PortfolioHoldingReview]:
    assessment_by_ticker = {review.ticker: review for review in assessment.holding_reviews}
    targets = {position.ticker: position for position in target_positions}
    result = []
    for holding in snapshot.holdings:
        draft = assessment_by_ticker[holding.ticker]
        target = targets.get(holding.ticker)
        recommendation = _holding_recommendation(
            strategy=strategy,
            current_allocation=holding.current_allocation,
            target_allocation=target.target_allocation if target else 0.0,
            exit_reason=draft.exit_reason,
        )
        result.append(
            models_review.PortfolioHoldingReview(
                ticker=holding.ticker,
                company_name=holding.company_name,
                role=_render_role(draft.role_category, draft.role_description),
                current_allocation=holding.current_allocation,
                target_allocation=target.target_allocation if target else 0.0,
                thesis=draft.thesis,
                strengths=draft.strengths,
                risks=draft.risks,
                recommendation=recommendation,
                exit_reason=draft.exit_reason if recommendation == "EXIT" else None,
                confidence=draft.confidence,
                data_gaps=draft.data_gaps,
                reference_ids=draft.reference_ids,
            )
        )
    return result


def _holding_recommendation(
    *,
    strategy: models_review.PortfolioReviewStrategy,
    current_allocation: float,
    target_allocation: float,
    exit_reason: models_review.PortfolioReviewExitReason | None,
) -> models_review.PortfolioReviewHoldingRecommendation:
    if exit_reason is not None:
        return "EXIT"
    if target_allocation >= current_allocation - _EXACT_ALLOCATION_TOLERANCE:
        return "BUY_MORE"
    if strategy == "Swing" and target_allocation < current_allocation - _EXACT_ALLOCATION_TOLERANCE:
        return "TRIM"
    return "HOLD"


def _render_role(category: _RoleCategory, description: str) -> str:
    normalized_description = description.strip()
    return f"{_ROLE_PREFIXES[category]} {normalized_description}"


def _calculate_target_turnover(
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
) -> float:
    current = {holding.ticker: holding.current_allocation for holding in snapshot.holdings}
    target = {position.ticker: position.target_allocation for position in target_positions}
    return 0.5 * sum(abs(target.get(ticker, 0.0) - current.get(ticker, 0.0)) for ticker in set(current) | set(target))


def _major_rebalance_reasons(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    assessment: _PortfolioAssessmentDraft,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    target_turnover: float,
) -> list[str]:
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    target_tickers = {position.ticker for position in target_positions}
    assessment_by_ticker = {review.ticker: review for review in assessment.holding_reviews}
    reasons = [
        (
            f"{ticker} requires EXIT because the validated assessment identified "
            f"{assessment_by_ticker[ticker].exit_reason}."
        )
        for ticker in sorted(current_tickers - target_tickers)
    ]
    introduced = sorted(target_tickers - current_tickers)
    if introduced:
        reasons.append(f"The validated target introduces new holding(s): {', '.join(introduced)}.")
    if target_turnover + _EXACT_ALLOCATION_TOLERANCE >= models_review.MAJOR_REBALANCE_TURNOVER:
        reasons.append(f"One-way target turnover is {target_turnover:.1%}, meeting the 20% major-rebalance threshold.")
    return reasons


async def _verify_addition_quotes(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
) -> portfolio_verification.VerifiedSecurityQuotes | None:
    current_tickers = {holding.ticker for holding in snapshot.holdings}
    addition_tickers = [position.ticker for position in target_positions if position.ticker not in current_tickers]
    if not addition_tickers:
        return None
    try:
        quotes = await portfolio_verification.verify_security_quotes(
            addition_tickers,
            country=snapshot.country,
        )
        if {quote.ticker for quote in quotes.securities} != set(addition_tickers):
            raise ValueError("verified addition quotes do not match target additions")
        if quotes.currency != snapshot.currency:
            raise ValueError("target additions do not use the portfolio currency")
        return quotes
    except (
        portfolio_verification.PortfolioInputError,
        portfolio_verification.PortfolioVerificationError,
        ValueError,
    ) as exc:
        raise PortfolioReviewAIError("Portfolio review target-price verification failed") from exc


def _resolve_action_budget(
    *,
    verified_portfolio: portfolio_verification.VerifiedPortfolio,
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    holding_reviews: list[models_review.PortfolioHoldingReview],
    verified_addition_quotes: portfolio_verification.VerifiedSecurityQuotes | None,
    budget: models_portfolio.PortfolioBudget,
    strategy: models_review.PortfolioReviewStrategy,
) -> tuple[models_portfolio.PortfolioBudget, _CalculatedActions]:
    calculated = _calculate_actions(
        snapshot=snapshot,
        target_positions=target_positions,
        holding_reviews=holding_reviews,
        verified_addition_quotes=verified_addition_quotes,
        budget=budget,
        strategy=strategy,
    )
    if not budget.is_inferred or any(
        candidate.action in {"BUY_MORE", "INTRODUCE"} for candidate in calculated.candidates
    ):
        return budget, calculated

    maximum_budget = portfolio_budget.infer_recurring_budget(
        verified_portfolio,
        rate=portfolio_budget.INFERRED_BUDGET_MAX_RATE,
    )
    maximum_calculated = _calculate_actions(
        snapshot=snapshot,
        target_positions=target_positions,
        holding_reviews=holding_reviews,
        verified_addition_quotes=verified_addition_quotes,
        budget=maximum_budget,
        strategy=strategy,
    )
    if any(candidate.action in {"BUY_MORE", "INTRODUCE"} for candidate in maximum_calculated.candidates):
        return maximum_budget, maximum_calculated
    return budget, calculated


def _calculate_actions(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    holding_reviews: list[models_review.PortfolioHoldingReview],
    verified_addition_quotes: portfolio_verification.VerifiedSecurityQuotes | None,
    budget: models_portfolio.PortfolioBudget,
    strategy: models_review.PortfolioReviewStrategy,
) -> _CalculatedActions:
    if budget.amount is None:
        raise ValueError("Portfolio review actions require a budget amount")

    current = {holding.ticker: holding for holding in snapshot.holdings}
    targets = {position.ticker: position for position in target_positions}
    reviews = {review.ticker: review for review in holding_reviews}
    addition_quotes = {
        quote.ticker: quote for quote in (verified_addition_quotes.securities if verified_addition_quotes else [])
    }
    prices = {
        **{ticker: Decimal(str(holding.market_price)) for ticker, holding in current.items()},
        **{ticker: Decimal(str(quote.market_price)) for ticker, quote in addition_quotes.items()},
    }
    missing_prices = set(targets) - set(prices)
    if missing_prices:
        raise ValueError(f"Missing verified prices for target tickers: {sorted(missing_prices)}")

    budget_amount = Decimal(str(budget.amount))
    final_portfolio_value = Decimal(str(snapshot.total_market_value)) + budget_amount
    target_values = {
        ticker: Decimal(str(position.target_allocation)) * final_portfolio_value for ticker, position in targets.items()
    }
    post_sale_values = {ticker: Decimal(str(holding.market_value)) for ticker, holding in current.items()}
    candidates: dict[str, _PortfolioActionCandidate] = {}
    sale_proceeds = Decimal("0")

    for ticker in sorted(set(current) - set(targets)):
        holding = current[ticker]
        quantity = int(holding.num_shares)
        estimated_amount = Decimal(quantity) * prices[ticker]
        sale_proceeds += estimated_amount
        candidates[ticker] = _action_candidate(
            action="EXIT",
            ticker=ticker,
            company_name=holding.company_name,
            current_allocation=holding.current_allocation,
            target_allocation=0.0,
            quantity=quantity,
            market_price=prices[ticker],
            estimated_amount=estimated_amount,
            instruction=f"SELL ALL {quantity} whole shares of {ticker}.",
            reference_ids=reviews[ticker].reference_ids,
            priority_group=0,
            priority_score=holding.market_value,
        )
        post_sale_values[ticker] = Decimal("0")

    if strategy == "Swing":
        for ticker in sorted(set(current) & set(targets)):
            holding = current[ticker]
            excess_value = post_sale_values[ticker] - target_values[ticker]
            if excess_value <= 0:
                continue
            quantity = int((excess_value / prices[ticker]).to_integral_value(rounding=ROUND_FLOOR))
            quantity = min(quantity, int(holding.num_shares) - 1)
            if quantity <= 0:
                continue
            estimated_amount = Decimal(quantity) * prices[ticker]
            sale_proceeds += estimated_amount
            post_sale_values[ticker] -= estimated_amount
            candidates[ticker] = _action_candidate(
                action="TRIM",
                ticker=ticker,
                company_name=holding.company_name,
                current_allocation=holding.current_allocation,
                target_allocation=targets[ticker].target_allocation,
                quantity=quantity,
                market_price=prices[ticker],
                estimated_amount=estimated_amount,
                instruction=f"SELL {quantity} whole shares of {ticker}.",
                reference_ids=targets[ticker].reference_ids,
                priority_group=1,
                priority_score=float(excess_value),
            )

    available_cash = budget_amount + sale_proceeds
    desired_purchases = {}
    for ticker, target in targets.items():
        if ticker in candidates:
            continue
        if (
            strategy == "LongTerm"
            and ticker in current
            and target.target_allocation < current[ticker].current_allocation - _EXACT_ALLOCATION_TOLERANCE
        ):
            desired_purchases[ticker] = Decimal("0")
            continue
        desired_purchases[ticker] = max(
            target_values[ticker] - post_sale_values.get(ticker, Decimal("0")),
            Decimal("0"),
        )
    desired_purchases = {ticker: amount for ticker, amount in desired_purchases.items() if amount > 0}
    if desired_purchases:
        desired_total = sum(desired_purchases.values(), Decimal("0"))
        allocation_amounts = (
            {ticker: amount * available_cash / desired_total for ticker, amount in desired_purchases.items()}
            if desired_total > available_cash
            else desired_purchases
        )
        quantities, purchase_spend = portfolio_budget.allocate_whole_shares(
            available_cash,
            desired_amounts=allocation_amounts,
            prices={ticker: prices[ticker] for ticker in desired_purchases},
        )
    else:
        quantities, purchase_spend = {}, Decimal("0")

    for ticker, target in targets.items():
        if ticker in candidates:
            continue
        quantity = quantities.get(ticker, 0)
        is_current = ticker in current
        current_allocation = current[ticker].current_allocation if is_current else 0.0
        company_name = current[ticker].company_name if is_current else addition_quotes[ticker].company_name
        if quantity > 0:
            action: models_review.PortfolioReviewActionType = "BUY_MORE" if is_current else "INTRODUCE"
            estimated_amount = Decimal(quantity) * prices[ticker]
            instruction = (
                f"BUY {quantity} additional whole shares of {ticker}."
                if is_current
                else f"BUY {quantity} whole shares to introduce {ticker}."
            )
            candidates[ticker] = _action_candidate(
                action=action,
                ticker=ticker,
                company_name=company_name,
                current_allocation=current_allocation,
                target_allocation=target.target_allocation,
                quantity=quantity,
                market_price=prices[ticker],
                estimated_amount=estimated_amount,
                instruction=instruction,
                reference_ids=target.reference_ids,
                priority_group=2,
                priority_score=float(desired_purchases[ticker]),
            )
        elif ticker in desired_purchases:
            candidates[ticker] = _action_candidate(
                action="ACCUMULATE",
                ticker=ticker,
                company_name=company_name,
                current_allocation=current_allocation,
                target_allocation=target.target_allocation,
                quantity=None,
                market_price=prices[ticker],
                estimated_amount=None,
                instruction=f"Reserve cash until one whole share of {ticker} is affordable.",
                reference_ids=target.reference_ids,
                priority_group=3,
                priority_score=float(desired_purchases[ticker]),
            )
        else:
            held_quantity = int(current[ticker].num_shares)
            candidates[ticker] = _action_candidate(
                action="HOLD",
                ticker=ticker,
                company_name=company_name,
                current_allocation=current_allocation,
                target_allocation=target.target_allocation,
                quantity=None,
                market_price=prices[ticker],
                estimated_amount=None,
                instruction=f"HOLD the current {held_quantity} whole shares of {ticker}.",
                reference_ids=target.reference_ids,
                priority_group=4,
                priority_score=current[ticker].market_value,
            )

    ordered_candidates = sorted(
        candidates.values(),
        key=lambda candidate: (
            candidate.priority_group,
            -candidate.priority_score,
            candidate.ticker,
        ),
    )
    ledger = models_review.PortfolioReviewCashLedger(
        new_money_budget=portfolio_budget.round_money(budget_amount),
        estimated_sale_proceeds=portfolio_budget.round_money(sale_proceeds),
        purchase_spend=portfolio_budget.round_money(purchase_spend),
        unallocated_cash=portfolio_budget.round_money(available_cash - purchase_spend),
    )
    return _CalculatedActions(
        budget=budget,
        cash_ledger=ledger,
        candidates=ordered_candidates,
    )


def _action_candidate(
    *,
    action: models_review.PortfolioReviewActionType,
    ticker: str,
    company_name: str | None,
    current_allocation: float,
    target_allocation: float,
    quantity: int | None,
    market_price: Decimal | None,
    estimated_amount: Decimal | None,
    instruction: str,
    reference_ids: list[str],
    priority_group: Literal[0, 1, 2, 3, 4],
    priority_score: float,
) -> _PortfolioActionCandidate:
    return _PortfolioActionCandidate(
        action_id=f"{action.lower()}:{ticker}",
        action=action,
        ticker=ticker,
        company_name=company_name,
        current_allocation=current_allocation,
        target_allocation=target_allocation,
        quantity=quantity,
        market_price=float(market_price) if market_price is not None else None,
        estimated_amount=(portfolio_budget.round_money(estimated_amount) if estimated_amount is not None else None),
        instruction=instruction,
        reference_ids=reference_ids,
        priority_group=priority_group,
        priority_score=priority_score,
    )


def _validate_action_plan_draft(
    draft: _PortfolioActionPlanDraft,
    candidates: list[_PortfolioActionCandidate],
) -> None:
    candidate_ids = {candidate.action_id for candidate in candidates}
    response_ids = {action.action_id for action in draft.actions}
    if response_ids != candidate_ids or len(draft.actions) != len(candidate_ids):
        raise ValueError("action plan did not preserve the calculated action set")
    candidate_by_id = {candidate.action_id: candidate for candidate in candidates}
    ordered_groups = [
        candidate_by_id[action.action_id].priority_group
        for action in sorted(draft.actions, key=lambda item: item.priority)
    ]
    if ordered_groups != sorted(ordered_groups):
        raise ValueError("action plan violated fixed action-category priority")


def _finalize_review(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    rebalance_requested: bool,
    rebalance_recommended: models_review.PortfolioReviewRebalanceFlag,
    major_rebalance_reasons: list[str],
    budget: models_portfolio.PortfolioBudget,
    plan: _PortfolioReviewPlan,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    target_draft: _PortfolioTargetDraft,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    holding_reviews: list[models_review.PortfolioHoldingReview],
    target_turnover: float,
    calculated_actions: _CalculatedActions | None,
    action_plan_draft: _PortfolioActionPlanDraft | None,
) -> models_review.PortfolioReview:
    strengths = [
        models_review.PortfolioReviewStrength.model_validate(strength.model_dump()) for strength in assessment.strengths
    ]
    risks = [models_review.PortfolioReviewRisk.model_validate(risk.model_dump()) for risk in assessment.risks]
    action_plan = _build_action_plan(
        rebalance_recommended=rebalance_recommended,
        calculated_actions=calculated_actions,
        action_plan_draft=action_plan_draft,
    )

    used_reference_ids = ai_reference_utils.collect_reference_ids(
        {
            "strengths": strengths,
            "risks": risks,
            "holding_reviews": holding_reviews,
            "target_portfolio": target_positions,
            "action_plan": action_plan,
        }
    )
    references = [reference for reference in research.references if reference.id in used_reference_ids]
    unverified_count = sum(not reference.is_verified for reference in references)
    validation_warnings = (
        [f"{unverified_count} cited research source(s) could not be provider-verified."] if unverified_count else []
    )
    if research.provisional_evidence:
        validation_warnings.append(
            "Some research remains provisional because supporting information was inconclusive or inaccessible; "
            "it is not confirmed fact. See data_gaps for affected holdings and topics."
        )
    if assessment.overall_data_quality != "High":
        validation_warnings.append(
            "Evidence, investor-context or independent-review limitations affect this assessment."
        )
    inferred_budget_gaps = [f"Action budget assumption: {budget.source_text}"] if budget.is_inferred else []
    data_gaps = list(
        dict.fromkeys(
            [
                *snapshot.data_gaps,
                *inferred_budget_gaps,
                *target_draft.data_gaps,
                *research.data_gaps,
                *assessment.data_gaps,
                *plan.data_gaps,
            ]
        )
    )
    if len(data_gaps) > 20:
        data_gaps = [
            *data_gaps[:19],
            f"{len(data_gaps) - 19} additional financial or research limitations are not listed in this bounded summary.",
        ]
    try:
        return models_review.PortfolioReview(
            as_of=datetime.now(UTC),
            review_status="CompleteWithWarnings" if validation_warnings else "Complete",
            strategy=strategy,
            country=snapshot.country,
            investor_theme=investor_theme,
            snapshot=snapshot,
            budget=budget,
            summary=assessment.summary,
            strengths=strengths,
            risks=risks,
            holding_reviews=holding_reviews,
            target_portfolio=target_positions,
            target_turnover=target_turnover,
            rebalance_requested=rebalance_requested,
            rebalance_recommended=rebalance_recommended,
            major_rebalance_reasons=major_rebalance_reasons,
            action_plan=action_plan,
            overall_data_quality=assessment.overall_data_quality,
            data_gaps=data_gaps,
            validation_warnings=validation_warnings,
            references=references,
        )
    except ValidationError as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Finalization", exc)
        raise PortfolioReviewAIError("Portfolio review failed final validation") from exc


def _build_action_plan(
    *,
    rebalance_recommended: models_review.PortfolioReviewRebalanceFlag,
    calculated_actions: _CalculatedActions | None,
    action_plan_draft: _PortfolioActionPlanDraft | None,
) -> models_review.PortfolioReviewActionPlan | None:
    if calculated_actions is None or action_plan_draft is None:
        if calculated_actions is not None or action_plan_draft is not None:
            raise PortfolioReviewAIError("Portfolio review action-plan state is incomplete")
        return None

    candidates = {candidate.action_id: candidate for candidate in calculated_actions.candidates}
    ordered_reasoning = sorted(action_plan_draft.actions, key=lambda action: action.priority)
    actions = [
        models_review.PortfolioReviewAction(
            priority=reasoning.priority,
            action=candidates[reasoning.action_id].action,
            ticker=candidates[reasoning.action_id].ticker,
            company_name=candidates[reasoning.action_id].company_name,
            current_allocation=candidates[reasoning.action_id].current_allocation,
            target_allocation=candidates[reasoning.action_id].target_allocation,
            quantity=candidates[reasoning.action_id].quantity,
            market_price=candidates[reasoning.action_id].market_price,
            estimated_amount=candidates[reasoning.action_id].estimated_amount,
            instruction=candidates[reasoning.action_id].instruction,
            reasoning=reasoning.reasoning,
            reference_ids=candidates[reasoning.action_id].reference_ids,
        )
        for reasoning in ordered_reasoning
    ]
    return models_review.PortfolioReviewActionPlan(
        plan_type="Rebalance" if rebalance_recommended == "YES" else "Growth",
        budget=calculated_actions.budget,
        cash_ledger=calculated_actions.cash_ledger,
        summary=action_plan_draft.summary,
        actions=actions,
    )


def _review_input_json(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    budget: models_portfolio.PortfolioBudget,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> str:
    return json.dumps(
        {
            "portfolio_id": portfolio_id,
            "investor_theme": investor_theme,
            "strategy": strategy,
            "budget": budget.model_dump(mode="json"),
            "snapshot": snapshot.model_dump(mode="json"),
            "financial_evidence": financial_data.model_dump(mode="json") if financial_data else None,
        },
        sort_keys=True,
    )


def _stage_cache_key(
    namespace: str,
    prompt: str,
    response_model: type[models_ai.StrictAIModel],
    task_id: str,
) -> str:
    return cache.generate_hourly_key(
        namespace,
        _WORKFLOW_VERSION,
        prompt,
        json.dumps(response_model.model_json_schema(), sort_keys=True),
        _task_cache_identity(task_id),
    )


def _review_cache_key(
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    budget: models_portfolio.PortfolioBudget,
    rebalance_requested: bool,
) -> str:
    """Identify deep results by hourly market inputs and every active role and contract."""
    hourly_snapshot = snapshot.model_copy(
        update={
            "as_of": snapshot.as_of.astimezone(UTC).replace(minute=0, second=0, microsecond=0),
        }
    )
    prompts = (
        _PLAN_PROMPT,
        _RESEARCH_PROMPT,
        _VERIFY_PROMPT,
        _TARGET_PROMPT,
        _DECIDE_PROMPT,
    )
    tasks = (
        _PLAN_TASK,
        _RESEARCH_TASK,
        _VERIFY_TASK,
        _TARGET_TASK,
        _DECIDE_TASK,
    )
    schemas = (
        _PortfolioReviewPlan,
        _ReviewResearchSlice,
        _EvidenceAudit,
        _PortfolioAssessmentDraft,
        _TargetDesign,
        _TargetDecision,
        _PortfolioActionPlanDraft,
        portfolio_spotlight_data._PortfolioFinancialEvidence,
        models_review.PortfolioReview,
    )
    return cache.generate_hourly_key(
        _FINAL_CACHE_NAMESPACE,
        _WORKFLOW_VERSION,
        portfolio_spotlight_data._CACHE_VERSION,
        hourly_snapshot.model_dump_json(),
        investor_theme,
        budget.model_dump_json(),
        json.dumps(rebalance_requested),
        *(ai_prompt_utils.load_prompt(prompt) for prompt in prompts),
        *(_task_cache_identity(task) for task in tasks),
        *(json.dumps(schema.model_json_schema(), sort_keys=True) for schema in schemas),
    )


def _task_cache_identity(task_id: str) -> str:
    task_config = config.settings_llm_task.tasks.get(task_id)
    if task_config is None:
        return task_id
    return json.dumps(
        {
            "task": task_id,
            "config": task_config.model_dump(mode="json"),
        },
        sort_keys=True,
    )


def _cached_plan(value: object) -> _PortfolioReviewPlan:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioReviewPlan)
            else _PortfolioReviewPlan.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio review planning cache contains an invalid value") from exc


def _cached_review(value: object) -> models_review.PortfolioReview:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, models_review.PortfolioReview)
            else models_review.PortfolioReview.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio review final cache contains an invalid value") from exc

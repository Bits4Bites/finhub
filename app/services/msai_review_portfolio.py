from __future__ import annotations

import asyncio
import collections.abc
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
from . import ai_helper, portfolio_budget, portfolio_spotlight_data, portfolio_verification

_PLAN_TASK = "REVIEW_PORTFOLIO_PLAN"
_RESEARCH_TASK = "REVIEW_PORTFOLIO_RESEARCH"
_ASSESS_TASK = "REVIEW_PORTFOLIO_ASSESS"
_TARGET_TASK = "REVIEW_PORTFOLIO_TARGET"
_ACTION_PLAN_TASK = "REVIEW_PORTFOLIO_ACTION_PLAN"
_VERIFY_TASK = "REVIEW_PORTFOLIO_VERIFY"
_INDEPENDENT_TASK = "REVIEW_PORTFOLIO_INDEPENDENT"
_CRITIQUE_TASK = "REVIEW_PORTFOLIO_CRITIQUE"
_DECIDE_TASK = "REVIEW_PORTFOLIO_DECIDE"

_PLAN_PROMPT = "portfolio_review_plan.txt"
_RESEARCH_PROMPT = "portfolio_review_research.txt"
_ASSESS_PROMPT = "portfolio_review_assessment.txt"
_TARGET_PROMPT = "portfolio_review_target.txt"
_ACTION_PLAN_PROMPT = "portfolio_review_action_plan.txt"
_VERIFY_PROMPT = "portfolio_review_verify.txt"
_CRITIQUE_PROMPT = "portfolio_review_critique.txt"
_DECIDE_PROMPT = "portfolio_review_decide.txt"
_PROMPT_DATA_SEPARATOR = "\n--- UNTRUSTED INPUT DATA ---\n"
_WORKFLOW_VERSION = "deep-review-v1"
_ANALYSIS_TIMEOUT_SECONDS = 55 * 60
_RESEARCH_TIMEOUT_SECONDS = 20 * 60
_AUDIT_TIMEOUT_SECONDS = 15 * 60
_SLICE_TIMEOUT_SECONDS = 5 * 60
_RESEARCH_CONCURRENCY = 4

_PLAN_SCHEMA_NAME = "portfolio_review_plan"
_ASSESS_SCHEMA_NAME = "portfolio_review_assessment"
_ACTION_PLAN_SCHEMA_NAME = "portfolio_review_action_plan"

_PLAN_CACHE_NAMESPACE = "portfolio-review-plan"
_ASSESS_CACHE_NAMESPACE = "portfolio-review-assessment"
_ACTION_PLAN_CACHE_NAMESPACE = "portfolio-review-action-plan"
_FINAL_CACHE_NAMESPACE = "portfolio-review-final"
_PLAN_CACHE_TTL = 60 * 60
_ANALYSIS_CACHE_TTL = 60 * 60
_ACTION_CACHE_TTL = 60 * 60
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
    """A dated factual finding with original support and an application-owned ID."""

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
    @model_validator(mode="after")
    def validate_research(self) -> Self:
        addition_tickers = [addition.ticker for addition in self.additions]
        if len(addition_tickers) != len(set(addition_tickers)):
            raise ValueError("research addition tickers must be unique")
        ai_reference_utils.validate_reference_registry(self.references, self)
        return self


class _PortfolioResearch(_PortfolioResearchDraft):
    as_of: datetime
    references: list[models_ai.ReferenceSource] = Field(min_length=1, max_length=100)
    audited: bool = False

    @model_validator(mode="after")
    def validate_final_research(self) -> Self:
        if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
            raise ValueError("research as_of must be timezone-aware")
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


class _ReviewResearchSlice(_PortfolioResearchResponse):
    claims: list[_PortfolioResearchClaim] = Field(max_length=6)
    additions: list[_PortfolioResearchAddition] = Field(max_length=1)
    references: list[_PortfolioResearchSourceMetadata] = Field(max_length=3)


class _ClaimSupportCheck(models_ai.StrictAIModel):
    evidence_id: models_types.NonEmptyString = Field(max_length=128)
    status: Literal["Supported", "Contradicted", "Unconfirmed"]
    source_quality: Literal["Primary", "ReliableSecondary", "Unclear"]
    freshness: Literal["Current", "Contextual", "Stale", "Unknown"]
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=128)]] = Field(max_length=6)
    supporting_summary: str | None = Field(max_length=600)
    source_locator: str | None = Field(max_length=400)
    reason: models_types.NonEmptyString = Field(max_length=1000)


class _EvidenceAudit(models_ai.StrictAIModel):
    checks: list[_ClaimSupportCheck] = Field(max_length=12)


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


class _TargetCritique(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    analysis: models_types.NonEmptyString = Field(max_length=6000)
    preferred_option_id: models_types.NonEmptyString = Field(max_length=128)
    concerns: list[Annotated[models_types.NonEmptyString, Field(max_length=1000)]] = Field(max_length=20)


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
            optional single total or recurring contribution budget.
        rebalance_plan: Request executable actions when the validated target
            requires a major rebalance. This flag does not force a rebalance
            recommendation.

    Returns:
        A ``PortfolioReview`` with the verified snapshot, deterministic
        ``LongTerm`` or ``Swing`` strategy, normalized budget, research-backed
        strengths, risks, holding recommendations and target weights, turnover,
        rebalance decision, references, and an action plan when permitted.

    Raises:
        PortfolioInputError: If country, theme, holdings, strategy cues, or
            budget details are invalid, holdings are fractional, or the budget
            currency differs from the verified portfolio currency.
        PortfolioVerificationError: If current holdings cannot be resolved
            against market data.
        PortfolioReviewAIError: If an AI stage fails, remains rate limited,
            returns invalid structured output, addition prices cannot be
            verified, or final review validation fails.
        RuntimeError: If a cached stage or final review is invalid.

    Notes:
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
        Validated stages and final results are cached for one hour.
    """
    try:
        return await asyncio.wait_for(
            _execute_review(portfolio, country=country, investor_theme=investor_theme, rebalance_plan=rebalance_plan),
            timeout=_ANALYSIS_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise PortfolioReviewAIError("Portfolio review could not finish within the analysis window") from exc


async def _execute_review(
    portfolio: list[models_portfolio.PortfolioHolding],
    *,
    country: str,
    investor_theme: str,
    rebalance_plan: bool,
) -> models_review.PortfolioReview:
    """Run thorough evidence, independent judgment and target scrutiny before final actions."""

    normalized_country = conv.country_to_iso2(country.strip())
    if not normalized_country:
        raise portfolio_verification.PortfolioInputError("Unsupported or unknown country")
    normalized_theme = investor_theme.strip()
    if not normalized_theme:
        raise portfolio_verification.PortfolioInputError("Investor theme must not be empty")
    strategy = extract_strategy(normalized_theme)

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

    analysis_cache_key = _review_cache_key(snapshot, normalized_theme, budget, rebalance_plan)
    cached_review = await cache.get(analysis_cache_key)
    if cached_review is not None:
        return _cached_review(cached_review)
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
    research = await _audit_review_research(research, snapshot)
    try:
        _validate_review_coverage(research, snapshot, financial_data)
    except ValueError as exc:
        raise PortfolioReviewAIError("Portfolio review lacks independently supported coverage") from exc
    assessment, independent = await _gather_review_tasks(
        _assess_portfolio(
            portfolio_id=portfolio_id,
            snapshot=snapshot,
            investor_theme=normalized_theme,
            strategy=strategy,
            plan=plan,
            research=research,
            financial_data=financial_data,
        ),
        _assess_portfolio(
            portfolio_id=portfolio_id,
            snapshot=snapshot,
            investor_theme=normalized_theme,
            strategy=strategy,
            plan=plan,
            research=research,
            financial_data=financial_data,
            task_id=_INDEPENDENT_TASK,
        ),
    )
    design = await _design_review_targets(
        portfolio_id=portfolio_id,
        snapshot=snapshot,
        investor_theme=normalized_theme,
        strategy=strategy,
        plan=plan,
        research=research,
        assessment=assessment,
        independent=independent,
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
        portfolio_id, snapshot, normalized_theme, strategy, research, assessment, alternatives, comparisons
    )
    assessment = assessment.model_copy(update={"summary": target_draft.summary})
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

    action_plan_draft = (
        await _create_action_plan(
            snapshot=snapshot,
            investor_theme=normalized_theme,
            strategy=strategy,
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


async def _plan_portfolio(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    budget: models_portfolio.PortfolioBudget,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> _PortfolioReviewPlan:
    prompt = _render_review_prompt(
        _PLAN_PROMPT,
        {
            "MARKET_DATE": date.today().isoformat(),
            "REVIEW_INPUT_JSON": _review_input_json(
                portfolio_id=portfolio_id,
                snapshot=snapshot,
                investor_theme=investor_theme,
                strategy=strategy,
                budget=budget,
                financial_data=financial_data,
            ),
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

    response = await _execute_stage(
        _PLAN_TASK,
        prompt,
        country=snapshot.country,
        response_model=_PortfolioReviewPlan,
        schema_name=_PLAN_SCHEMA_NAME,
        stage_name="planning",
    )
    try:
        plan = _PortfolioReviewPlan.model_validate_json(response.completion)
        if plan.portfolio_id != portfolio_id:
            raise ValueError("planning returned a different portfolio ID")
        if plan.strategy != strategy:
            raise ValueError("planning changed the deterministically extracted strategy")
        if plan.budget != budget:
            raise ValueError("planning changed the deterministically normalized budget")
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Planning", exc)
        raise PortfolioReviewAIError("Portfolio review planning returned invalid structured data") from exc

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
    """Research every issuer, country, material exposure and planned candidate query.

    Returns:
        Merged, canonical research from at most four concurrent slices. Each
        slice has at most 300 seconds and all share twenty minutes. Failed
        slices are retained as explicit gaps, never blindly retried.
        Deep review requires substantive issuer and country coverage.
    """
    scopes = _review_research_scopes(snapshot, plan, financial_data)
    deadline = asyncio.get_running_loop().time() + _RESEARCH_TIMEOUT_SECONDS
    packs = []
    gaps = []
    for offset in range(0, len(scopes), _RESEARCH_CONCURRENCY):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            gaps.append("The shared research window ended before all deep-review questions could be researched.")
            break
        batch = scopes[offset : offset + _RESEARCH_CONCURRENCY]
        results = await _gather_review_tasks(
            *(
                _research_review_scope(
                    portfolio_id,
                    snapshot,
                    investor_theme,
                    strategy,
                    plan,
                    financial_data,
                    scope,
                    timeout_seconds=min(_SLICE_TIMEOUT_SECONDS, remaining),
                )
                for scope in batch
            )
        )
        for scope, result in zip(batch, results, strict=True):
            if result is None:
                gaps.append(f"Unavailable research question: {scope.question}")
            else:
                packs.append(result)
    try:
        research = _merge_review_research(portfolio_id, snapshot, packs, gaps)
        _validate_review_coverage(research, snapshot, financial_data)
        return research
    except (TypeError, ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Research", exc)
        raise PortfolioReviewAIError("Portfolio review research did not establish complete supported coverage") from exc


async def _assess_portfolio(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
    task_id: str = _ASSESS_TASK,
) -> _PortfolioAssessmentDraft:
    prompt = _render_review_prompt(
        _ASSESS_PROMPT,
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
    cache_key = _stage_cache_key(
        _ASSESS_CACHE_NAMESPACE,
        prompt,
        _PortfolioAssessmentDraft,
        task_id,
    )
    cached_assessment = await cache.get(cache_key)
    if cached_assessment is not None:
        assessment = _cached_assessment(cached_assessment)
        try:
            _validate_assessment(assessment, snapshot, research, strategy=strategy)
        except ValueError as exc:
            raise RuntimeError("Portfolio review assessment cache contains an invalid value") from exc
        return assessment

    response = await _execute_stage(
        task_id,
        prompt,
        country=snapshot.country,
        response_model=_PortfolioAssessmentDraft,
        schema_name=_ASSESS_SCHEMA_NAME,
        stage_name="independent assessment" if task_id == _INDEPENDENT_TASK else "assessment",
    )
    try:
        assessment = _PortfolioAssessmentDraft.model_validate_json(response.completion)
        if assessment.portfolio_id != portfolio_id:
            raise ValueError("assessment returned a different portfolio ID")
        assessment = _repair_assessment_references(assessment, research)
        _validate_assessment(assessment, snapshot, research, strategy=strategy)
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Assessment", exc)
        raise PortfolioReviewAIError("Portfolio review assessment returned invalid structured data") from exc

    await cache.set(cache_key, assessment.model_dump(mode="json"), ttl=_ANALYSIS_CACHE_TTL)
    return assessment


async def _design_review_targets(
    *,
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    independent: _PortfolioAssessmentDraft,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _TargetDesign:
    """Reconcile independent judgments and propose up to three supported targets.

    Returns:
        A policy-valid assessment and distinct target proposals. Both opinions'
        uncertainty survives adjudication; unsupported references, dispositions
        and additions are rejected rather than completed with invented evidence.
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
            "ASSESSMENT_JSON": json.dumps(
                {
                    "initial": assessment.model_dump(mode="json"),
                    "independent": independent.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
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
            assessment,
            independent,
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
    initial: _PortfolioAssessmentDraft,
    independent: _PortfolioAssessmentDraft,
    *,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioAssessmentDraft:
    """Retain both opinions' uncertainty and cap confidence for unverified support."""
    data = assessment.model_dump()
    quality_order = ["High", "Medium", "Low", "Insufficient"]
    quality = max(
        (assessment.overall_data_quality, initial.overall_data_quality, independent.overall_data_quality),
        key=quality_order.index,
    )
    gaps = [*initial.data_gaps, *independent.data_gaps, *assessment.data_gaps]
    sources = {source.id: source for source in research.references}
    initial_reviews = {review.ticker: review for review in initial.holding_reviews}
    independent_reviews = {review.ticker: review for review in independent.holding_reviews}
    for entry in [*data["strengths"], *data["risks"], *data["holding_reviews"]]:
        if any(not sources[source_id].is_verified for source_id in entry["reference_ids"]):
            entry["confidence"] = min(70, entry["confidence"])
            if quality == "High":
                quality = "Medium"
    for review in data["holding_reviews"]:
        first = initial_reviews[review["ticker"]]
        second = independent_reviews[review["ticker"]]
        review["confidence"] = min(review["confidence"], first.confidence, second.confidence)
        review["data_gaps"] = list(
            dict.fromkeys(
                [
                    *first.data_gaps,
                    *second.data_gaps,
                    *review["data_gaps"],
                ]
            )
        )[:10]
        if review["data_gaps"] and quality == "High":
            quality = "Medium"
        if (first.recommendation, first.exit_reason) != (second.recommendation, second.exit_reason):
            gap = (
                f"Independent holding judgments differed for {review['ticker']}; the final disposition is adjudicated."
            )
            gaps.append(gap)
            review["data_gaps"] = [gap, *review["data_gaps"][:9]]
            review["confidence"] = min(70, review["confidence"])
            if quality == "High":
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
) -> _PortfolioTargetDraft:
    """Independently critique feasible alternatives, then select an existing target only."""
    context = {
        "REVIEW_INPUT_JSON": json.dumps(
            {
                "portfolio_id": portfolio_id,
                "snapshot": snapshot.model_dump(mode="json"),
                "investor_theme": investor_theme,
                "strategy": strategy,
            },
            sort_keys=True,
        ),
        "ASSESSMENT_JSON": assessment.model_dump_json(),
        "RESEARCH_JSON": research.model_dump_json(),
        "OPTIONS_JSON": json.dumps([option.model_dump(mode="json") for option in alternatives], sort_keys=True),
        "COMPARISONS_JSON": json.dumps(comparisons, sort_keys=True),
    }
    critique, _, _ = await _run_review_task(
        _CRITIQUE_TASK,
        _render_review_prompt(_CRITIQUE_PROMPT, context),
        snapshot,
        _TargetCritique,
        portfolio_id=portfolio_id,
    )
    options = {option.option_id: option for option in alternatives}
    if critique.preferred_option_id not in options:
        raise PortfolioReviewAIError("Portfolio review critique selected an unknown target option")
    decision, _, _ = await _run_review_task(
        _DECIDE_TASK,
        _render_review_prompt(
            _DECIDE_PROMPT,
            {
                **context,
                "CRITIQUE_JSON": critique.model_dump_json(),
            },
        ),
        snapshot,
        _TargetDecision,
        portfolio_id=portfolio_id,
    )
    if decision.selected_option_id not in options:
        raise PortfolioReviewAIError("Portfolio review decision selected an unknown target option")
    target = options[decision.selected_option_id].target.model_copy(deep=True)
    target.summary = decision.summary
    target.data_gaps = list(dict.fromkeys([*critique.concerns, *decision.data_gaps, *target.data_gaps]))[:20]
    _validate_target(target, snapshot, research, assessment)
    return target


async def _create_action_plan(
    *,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    assessment: _PortfolioAssessmentDraft,
    target_positions: list[models_review.PortfolioReviewTargetPosition],
    calculated_actions: _CalculatedActions,
) -> _PortfolioActionPlanDraft:
    prompt_actions = [
        candidate.model_dump(
            mode="json",
            exclude={"priority_group", "priority_score"},
        )
        for candidate in calculated_actions.candidates
    ]
    prompt = _render_review_prompt(
        _ACTION_PLAN_PROMPT,
        {
            "REVIEW_INPUT_JSON": json.dumps(
                {
                    "investor_theme": investor_theme,
                    "strategy": strategy,
                    "snapshot": snapshot.model_dump(mode="json"),
                    "budget": calculated_actions.budget.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
            "ASSESSMENT_JSON": assessment.model_dump_json(),
            "TARGET_JSON": json.dumps(
                [position.model_dump(mode="json") for position in target_positions],
                sort_keys=True,
            ),
            "ACTION_CANDIDATES_JSON": json.dumps(
                {
                    "cash_ledger": calculated_actions.cash_ledger.model_dump(mode="json"),
                    "actions": prompt_actions,
                },
                sort_keys=True,
            ),
        },
    )
    cache_key = _stage_cache_key(
        _ACTION_PLAN_CACHE_NAMESPACE,
        prompt,
        _PortfolioActionPlanDraft,
        _ACTION_PLAN_TASK,
    )
    cached_draft = await cache.get(cache_key)
    if cached_draft is not None:
        draft = _cached_action_plan(cached_draft)
        try:
            _validate_action_plan_draft(draft, calculated_actions.candidates)
        except ValueError as exc:
            raise RuntimeError("Portfolio review action-plan cache contains an invalid value") from exc
        return draft

    response = await _execute_stage(
        _ACTION_PLAN_TASK,
        prompt,
        country=snapshot.country,
        response_model=_PortfolioActionPlanDraft,
        schema_name=_ACTION_PLAN_SCHEMA_NAME,
        stage_name="action planning",
    )
    try:
        draft = _PortfolioActionPlanDraft.model_validate_json(response.completion)
        _validate_action_plan_draft(draft, calculated_actions.candidates)
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Review", "Action planning", exc)
        raise PortfolioReviewAIError("Portfolio review action planning returned invalid structured data") from exc

    await cache.set(cache_key, draft.model_dump(mode="json"), ttl=_ACTION_CACHE_TTL)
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
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        logging.exception("[Portfolio Review] %s provider call failed.", stage_name.capitalize())
        raise PortfolioReviewAIError(f"Portfolio review {stage_name} provider failed") from exc
    if response.is_error:
        logging.error(
            "[Portfolio Review] %s failed: %s",
            stage_name.capitalize(),
            response.error_msg,
        )
        raise PortfolioReviewAIError(f"Portfolio review {stage_name} failed")
    return response


async def _gather_review_tasks(*coroutines: collections.abc.Coroutine) -> list[object]:
    """Run independent review work concurrently, cancelling siblings on failure."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _run_review_task(
    task_id: str,
    prompt: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    response_model: type[models_ai.StrictAIModel],
    *,
    portfolio_id: str,
) -> tuple[models_ai.StrictAIModel, list[str], datetime]:
    """Return schema-validated stage data and provider attribution with hourly caching.

    Both trusted instructions and data, model settings and response schema
    participate in the cache identity. Returned portfolio identities must match.
    """
    key = _stage_cache_key(f"portfolio-review:{task_id}", prompt, response_model, task_id)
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
) -> list[_ReviewResearchScope]:
    """Assign substantive issuer, country, exposure and candidate investigations.

    Every current issuer is covered. Known sectors and grouped industries at
    ten-percent portfolio exposure receive dedicated research; missing exposure
    is never inferred from ticker names, trading currency or fund domicile.
    """
    tickers = [holding.ticker for holding in snapshot.holdings]
    scopes = [
        _ReviewResearchScope(
            category="Issuer",
            affected_tickers=[ticker],
            question=f"Establish current business/fund thesis, financial and income sustainability, valuation, "
            f"liquidity, material risks and catalysts for {ticker}, using dated primary evidence. "
            f"Address these portfolio-specific questions: {json.dumps(plan.holding_questions)}",
        )
        for ticker in tickers
    ]
    scopes.append(
        _ReviewResearchScope(
            category="Macro",
            affected_tickers=tickers,
            country_scope=snapshot.country,
            question=f"Establish dated official growth, inflation and policy conditions for {snapshot.country}; "
            "explain actual portfolio transmission and relevant foreign exposures, without forecasts.",
        )
    )
    scopes.extend(_material_review_scopes(snapshot, financial_data))
    scopes.append(
        _ReviewResearchScope(
            category="Portfolio",
            affected_tickers=tickers,
            question="Research material portfolio-level questions not already established by application financial "
            f"facts. Strengths: {json.dumps(plan.strength_questions)}; risks: {json.dumps(plan.risk_questions)}; "
            f"target tradeoffs: {json.dumps(plan.target_design_questions)}. Never invent correlations or returns.",
        )
    )
    scopes.extend(
        _ReviewResearchScope(
            category="Portfolio",
            affected_tickers=tickers,
            candidate_search=True,
            question=f"Research at most one suitable non-held candidate for this question: {question}. "
            "Establish identity, current facts, material risks and diversification tradeoffs with dated sources.",
        )
        for question in plan.candidate_addition_queries
    )
    return scopes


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


async def _research_review_scope(
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    investor_theme: str,
    strategy: models_review.PortfolioReviewStrategy,
    plan: _PortfolioReviewPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
    scope: _ReviewResearchScope,
    *,
    timeout_seconds: float,
) -> tuple[_ReviewResearchSlice, list[str], datetime] | None:
    """Research one scope; preserve only valid in-scope evidence, never filtered fragments."""
    tickers = set(scope.affected_tickers)
    scoped_snapshot = snapshot.model_copy(
        update={"holdings": [holding for holding in snapshot.holdings if holding.ticker in tickers]}
    )
    prompt = _render_review_prompt(
        _RESEARCH_PROMPT,
        {
            "MARKET_DATE": snapshot.as_of.date().isoformat(),
            "REVIEW_INPUT_JSON": _review_input_json(
                portfolio_id=portfolio_id,
                snapshot=scoped_snapshot,
                investor_theme=investor_theme,
                strategy=strategy,
                budget=plan.budget,
            ),
            "PLAN_JSON": json.dumps(
                {
                    "scope": scope.model_dump(mode="json"),
                    "financial_context": {
                        "holdings": [
                            holding.model_dump(mode="json")
                            for holding in financial_data.holdings
                            if holding.ticker in tickers
                        ],
                        "sector_exposures": financial_data.sector_exposures,
                        "asset_class_exposures": financial_data.asset_class_exposures,
                    },
                }
            ),
        },
    )
    try:
        result, citations, accessed_at = await asyncio.wait_for(
            _run_review_task(_RESEARCH_TASK, prompt, snapshot, _ReviewResearchSlice, portfolio_id=portfolio_id),
            timeout=timeout_seconds,
        )
        data = result.model_dump()
        data["claims"] = [
            claim
            for claim in data["claims"]
            if claim["category"] == scope.category
            and set(claim["affected_tickers"]).issubset(tickers)
            and (scope.country_scope is None or claim["country_scope"] == scope.country_scope)
            and (scope.sector is None or (claim["sector"] or "").casefold().replace("_", " ").strip() == scope.sector)
            and (
                scope.industry is None
                or (claim["industry"] or "").casefold().replace("_", " ").strip() == scope.industry
            )
        ]
        if not scope.candidate_search:
            data["additions"] = []
        repaired = _repair_research_references(_ReviewResearchSlice.model_validate(data))
        ai_reference_utils.validate_reference_registry(repaired.references, repaired)
        return repaired, citations, accessed_at
    except (TimeoutError, PortfolioReviewAIError, TypeError, ValueError, ValidationError) as exc:
        logging.warning("[Portfolio Review] %s research unavailable (%s).", scope.category, type(exc).__name__)
        return None


def _merge_review_research(
    portfolio_id: str,
    snapshot: models_review.PortfolioReviewSnapshot,
    packs: list[tuple[_ReviewResearchSlice, list[str], datetime]],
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
    for pack, urls, accessed_at in packs:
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
    for pack, _, _ in packs:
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
        draft, citations, accessed_at=max((accessed_at for _, _, accessed_at in packs), default=datetime.now(UTC))
    )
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
    """Require issuer, supplied-country and known material sector/industry support."""
    _validate_research_coverage(research, snapshot)
    if not any(claim.category == "Macro" and claim.country_scope == snapshot.country for claim in research.claims):
        raise ValueError("dated supplied-country macro evidence is missing")
    for scope in _material_review_scopes(snapshot, financial_data):
        covered = {
            ticker
            for claim in research.claims
            if claim.category == scope.category and claim.sector == scope.sector and claim.industry == scope.industry
            for ticker in claim.affected_tickers
        }
        if set(scope.affected_tickers) - covered:
            raise ValueError(f"material {scope.category.lower()} evidence is incomplete")


async def _audit_review_research(
    research: _PortfolioResearch,
    snapshot: models_review.PortfolioReviewSnapshot,
) -> _PortfolioResearch:
    """Independently verify source content in bounded batches before any recommendations.

    At most twelve evidence items and six sources enter a verification request.
    Four calls run concurrently, each capped at 300 seconds and sharing fifteen
    minutes. Supported decisions need reliable, current/contextual sources,
    original summaries, locators and non-future reporting dates. Failed, duplicate,
    unknown or unsupported checks never certify evidence. Attribution remains
    non-fatal and application-owned.
    """
    items = [
        {"evidence_id": item.id, **item.model_dump(mode="json", exclude={"id"})}
        for item in [*research.claims, *research.additions]
    ]
    items.sort(key=lambda item: tuple(item["reference_ids"]))
    batches = []
    batch = []
    source_ids: set[str] = set()
    for item in items:
        if batch and (len(batch) == 12 or len(source_ids | set(item["reference_ids"])) > 6):
            batches.append(batch)
            batch, source_ids = [], set()
        batch.append(item)
        source_ids.update(item["reference_ids"])
    if batch:
        batches.append(batch)
    checks = []
    citations = []
    deadline = asyncio.get_running_loop().time() + _AUDIT_TIMEOUT_SECONDS
    for offset in range(0, len(batches), _RESEARCH_CONCURRENCY):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        results = await _gather_review_tasks(
            *(
                _verify_review_batch(research, snapshot, batch, min(_SLICE_TIMEOUT_SECONDS, remaining))
                for batch in batches[offset : offset + _RESEARCH_CONCURRENCY]
            )
        )
        for result in results:
            if result is not None:
                audit, urls = result
                checks.extend(audit.checks)
                citations.extend(urls)
    return _apply_review_audit(research, checks, citations)


async def _verify_review_batch(
    research: _PortfolioResearch,
    snapshot: models_review.PortfolioReviewSnapshot,
    items: list[dict],
    timeout_seconds: float,
) -> tuple[_EvidenceAudit, list[str]] | None:
    """Check only assigned evidence against its actual cited documents."""
    used = ai_reference_utils.collect_reference_ids(items)
    prompt = _render_review_prompt(
        _VERIFY_PROMPT,
        {
            "RESEARCH_JSON": json.dumps(
                {
                    "portfolio_id": research.portfolio_id,
                    "as_of": research.as_of.isoformat(),
                    "evidence": items,
                    "references": [
                        source.model_dump(mode="json") for source in research.references if source.id in used
                    ],
                }
            ),
        },
    )
    try:
        audit, citations, _ = await asyncio.wait_for(
            _run_review_task(_VERIFY_TASK, prompt, snapshot, _EvidenceAudit, portfolio_id=research.portfolio_id),
            timeout=timeout_seconds,
        )
        assigned_ids = {item["evidence_id"] for item in items}
        if any(check.evidence_id not in assigned_ids for check in audit.checks):
            raise PortfolioReviewAIError("Source verification returned evidence outside its assigned batch")
        return audit, citations
    except (TimeoutError, PortfolioReviewAIError) as exc:
        logging.warning("[Portfolio Review] Source verification unavailable (%s).", type(exc).__name__)
        return None


def _apply_review_audit(
    research: _PortfolioResearch,
    checks: list[_ClaimSupportCheck],
    citation_urls: list[str],
) -> _PortfolioResearch:
    """Prune unsupported evidence and sources, retaining strict registry integrity."""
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
    for item in evidence:
        candidates = by_id.get(item.id, [])
        if len(candidates) != 1:
            continue
        check = candidates[0]
        links = ai_reference_utils.filter_reference_ids(check.reference_ids, item.reference_ids)
        reporting_date = item.data_as_of
        if reporting_date is not None and reporting_date.tzinfo is None:
            reporting_date = reporting_date.replace(tzinfo=UTC)
        if (
            check.status != "Supported"
            or check.source_quality == "Unclear"
            or check.freshness not in {"Current", "Contextual"}
            or not (
                check.supporting_summary
                and check.supporting_summary.strip()
                and check.source_locator
                and check.source_locator.strip()
            )
            or not links.reference_ids
            or links.removed_ids
            or len(check.reference_ids) != len(set(check.reference_ids))
            or reporting_date is None
            or not 0 <= (research.as_of - reporting_date).days <= 400
            or any(
                source_map[source_id].published_at is not None and source_map[source_id].published_at > research.as_of
                for source_id in links.reference_ids
            )
        ):
            continue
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
        [*[str(source.url) for source in sources if source.is_verified], *citation_urls],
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
            f"Independent verification removed {removed} unsupported evidence item(s) and ignored "
            f"{orphan_count} unknown check ID(s).",
            *data["data_gaps"][:19],
        ]
    data["audited"] = True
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
    for index, claim in enumerate(research_data["claims"], start=1):
        claim["id"] = f"review-claim-{index:03d}"
    for index, addition in enumerate(research_data["additions"], start=1):
        addition["id"] = f"review-addition-{index:03d}"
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
    for claim in research.claims:
        if claim.category == "Issuer":
            for ticker in claim.affected_tickers:
                issuer_evidence.setdefault(ticker, set()).update(claim.reference_ids)
    for review in assessment.holding_reviews:
        unsupported_ids = set(review.reference_ids) - evidence_by_ticker.get(review.ticker, set())
        if unsupported_ids:
            raise ValueError(
                f"holding assessment {review.ticker} contains unsupported reference IDs: {sorted(unsupported_ids)}"
            )
        if research.audited and not set(review.reference_ids) & issuer_evidence.get(review.ticker, set()):
            raise ValueError(f"holding assessment {review.ticker} lacks audited issuer support")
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

    researched_additions = {addition.ticker for addition in research.additions}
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
        _ASSESS_PROMPT,
        _TARGET_PROMPT,
        _CRITIQUE_PROMPT,
        _DECIDE_PROMPT,
        _ACTION_PLAN_PROMPT,
    )
    tasks = (
        _PLAN_TASK,
        _RESEARCH_TASK,
        _VERIFY_TASK,
        _ASSESS_TASK,
        _INDEPENDENT_TASK,
        _TARGET_TASK,
        _CRITIQUE_TASK,
        _DECIDE_TASK,
        _ACTION_PLAN_TASK,
    )
    schemas = (
        _PortfolioReviewPlan,
        _ReviewResearchSlice,
        _EvidenceAudit,
        _PortfolioAssessmentDraft,
        _TargetDesign,
        _TargetCritique,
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


def _cached_assessment(value: object) -> _PortfolioAssessmentDraft:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioAssessmentDraft)
            else _PortfolioAssessmentDraft.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio review assessment cache contains an invalid value") from exc


def _cached_action_plan(value: object) -> _PortfolioActionPlanDraft:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioActionPlanDraft)
            else _PortfolioActionPlanDraft.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio review action-plan cache contains an invalid value") from exc


def _cached_review(value: object) -> models_review.PortfolioReview:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, models_review.PortfolioReview)
            else models_review.PortfolioReview.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio review final cache contains an invalid value") from exc

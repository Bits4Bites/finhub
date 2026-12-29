from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

import openai
import pydantic
from pydantic import Field, ValidationError, model_validator
from pydantic import json_schema as pydantic_json_schema

from .. import config
from ..models import ai as models_ai
from ..models import ai_portfolio_spotlight as models_spotlight
from ..models import portfolio as models_portfolio
from ..models import types as models_types
from ..utils import ai_prompt as ai_prompt_utils
from ..utils import ai_reference as ai_reference_utils
from ..utils import cache, conv
from . import ai_helper, portfolio_spotlight_data, portfolio_verification

_PLAN_CACHE_NAMESPACE = "portfolio-spotlight-plan"
_RESEARCH_CACHE_NAMESPACE = "portfolio-spotlight-research"
_ASSESSMENT_CACHE_NAMESPACE = "portfolio-spotlight-assessment"
_REVIEW_CACHE_NAMESPACE = "portfolio-spotlight-review"
_ADJUDICATION_CACHE_NAMESPACE = "portfolio-spotlight-adjudication"
_ANALYSIS_CACHE_NAMESPACE = "portfolio-spotlight-analysis"
_AI_STAGE_CACHE_TTL = 60 * 60
_ANALYSIS_TIMEOUT_SECONDS = 10 * 60
_RESEARCH_TIMEOUT_SECONDS = 20 * 60
_RESEARCH_SCOPE_TIMEOUT_SECONDS = 5 * 60
_RESEARCH_CONCURRENCY = 4
_FOCUSED_RESEARCH_LIMIT = 4
_RESEARCH_SCOPE_BUDGET = {"max_claims": 6, "max_sources": 4}
_PLAN_TASK = "SPOTLIGHT_PORTFOLIO_PLAN"
_RESEARCH_TASK = "SPOTLIGHT_PORTFOLIO_RESEARCH"
_ASSESSMENT_TASK = "SPOTLIGHT_PORTFOLIO_ASSESS"
_REVIEW_TASK = "SPOTLIGHT_PORTFOLIO_REVIEW"
_ADJUDICATION_TASK = "SPOTLIGHT_PORTFOLIO_ADJUDICATE"
_PLAN_PROMPT = "portfolio_spotlight_plan.txt"
_RESEARCH_PROMPT = "portfolio_spotlight_research.txt"
_ASSESSMENT_PROMPT = "portfolio_spotlight_assessment.txt"
_REVIEW_PROMPT = "portfolio_spotlight_review.txt"
_ADJUDICATION_PROMPT = "portfolio_spotlight_adjudication.txt"
_PROMPT_DATA_SEPARATOR = "\n--- UNTRUSTED INPUT DATA ---\n"
_PLAN_SCHEMA_NAME = "portfolio_spotlight_plan"
_RESEARCH_SCHEMA_NAME = "portfolio_spotlight_research"
_ASSESSMENT_SCHEMA_NAME = "portfolio_spotlight_assessment"
_REVIEW_SCHEMA_NAME = "portfolio_spotlight_review"
_ADJUDICATION_SCHEMA_NAME = "portfolio_spotlight_adjudication"
_WORKFLOW_VERSION = "focused-spotlight-v1"
_RISK_LEVEL_ORDER = {"Critical": 0, "High": 1, "Medium": 2}

_ResearchCategory = Literal["Issuer", "Sector", "Industry", "Macro", "Portfolio", "Liquidity", "Valuation"]


class PortfolioSpotlightAIError(RuntimeError):
    pass


class _PortfolioCoverageRequirement(models_ai.StrictAIModel):
    """A material research question, scoped to known holdings and optional geography."""

    category: _ResearchCategory
    question: models_types.NonEmptyString = Field(max_length=2000)
    affected_tickers: list[models_types.NonEmptyString] = Field(min_length=1, max_length=50)
    country_scope: models_types.CountryCode | None = None


class _PortfolioResearchScope(_PortfolioCoverageRequirement):
    """One application-owned research question and its known portfolio exposure."""

    sector: str | None = None
    industry: str | None = None
    coverage_gaps: list[str]


class _PortfolioAnalysisPlan(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=128)
    investor_context_summary: models_types.NonEmptyString = Field(max_length=4000)
    research_priorities: list[_ResearchCategory] = Field(min_length=1, max_length=7)
    assessment_focus: list[
        Annotated[
            models_types.NonEmptyString,
            Field(max_length=4000),
        ]
    ] = Field(min_length=1, max_length=10)
    investor_constraints: list[
        Annotated[
            models_types.NonEmptyString,
            Field(max_length=4000),
        ]
    ] = Field(max_length=10)
    hypotheses: list[Annotated[models_types.NonEmptyString, Field(max_length=2000)]] = Field(
        default_factory=list, max_length=20
    )
    coverage_requirements: list[_PortfolioCoverageRequirement] = Field(default_factory=list, max_length=60)
    data_gaps: list[
        Annotated[
            models_types.NonEmptyString,
            Field(max_length=4000),
        ]
    ] = Field(max_length=10)

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if len(self.research_priorities) != len(set(self.research_priorities)):
            raise ValueError("research_priorities must be unique")
        if len(self.assessment_focus) != len(set(self.assessment_focus)):
            raise ValueError("assessment_focus must be unique")
        if len(self.investor_constraints) != len(set(self.investor_constraints)):
            raise ValueError("investor_constraints must be unique")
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
    """Factual finding with a brief original source summary and document locator.

    Legacy quotations are accepted as private input only and omitted from the
    provider output schema. Summaries and locators remain untrusted evidence
    until independently checked against the cited documents.
    """

    id: models_types.NonEmptyString | None = Field(default=None, max_length=128)
    category: _ResearchCategory
    text: models_types.NonEmptyString = Field(
        max_length=4000,
        description="Brief original factual finding, not copied source text or a substantial close paraphrase.",
    )
    affected_tickers: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(
        min_length=1,
        max_length=50,
    )
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(
        min_length=1,
        max_length=12,
    )
    country_scope: models_types.CountryCode | None = None
    sector: models_types.NonEmptyString | None = Field(default=None, max_length=200)
    industry: models_types.NonEmptyString | None = Field(default=None, max_length=200)
    data_as_of: datetime | None = None
    supporting_summary: str | None = Field(
        default=None,
        max_length=600,
        description="Concise original summary of the supporting facts, figures, units and reporting period; no quotations.",
    )
    source_locator: str | None = Field(
        default=None,
        max_length=400,
        description="Section, page, table or other document location of the supporting facts; null when not established.",
    )
    supporting_quote: pydantic_json_schema.SkipJsonSchema[str | None] = Field(default=None, max_length=2000)
    transmission_to_portfolio: str | None = Field(default=None, max_length=2000)


class _PortfolioResearchResponse(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=4000)
    as_of: datetime
    claims: list[_PortfolioResearchClaim] = Field(max_length=300)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(max_length=40)
    references: list[_PortfolioResearchSourceMetadata] = Field(max_length=120)


class _PortfolioResearchDraft(_PortfolioResearchResponse):
    @model_validator(mode="after")
    def validate_references(self) -> Self:
        ai_reference_utils.validate_reference_registry(self.references, self)
        return self


class _PortfolioResearch(_PortfolioResearchDraft):
    references: list[models_ai.ReferenceSource] = Field(max_length=120)
    evidence_audit_complete: bool = False
    unsupported_claim_count: int = Field(default=0, ge=0)
    coverage_gaps: list[str] = Field(default_factory=list, max_length=60)
    unavailable_scopes: list[str] = Field(default_factory=list, max_length=200)


class _PortfolioAssessmentDraft(models_ai.StrictAIModel):
    portfolio_id: models_types.NonEmptyString = Field(max_length=4000)
    as_of: datetime
    overall_data_quality: models_types.DataQuality
    risks: list[models_spotlight.PortfolioSpotlightRiskAction] = Field(max_length=4)
    data_gaps: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(max_length=40)

    @model_validator(mode="after")
    def validate_risk_order(self) -> Self:
        _validate_risk_order(self.risks)
        return self


class _PortfolioRiskCandidate(models_spotlight.PortfolioSpotlightRiskAction):
    """Private candidate with explicit evidence, impact, horizon, and urgency."""

    rank: int = Field(ge=1, le=12)
    reference_ids: list[Annotated[models_types.NonEmptyString, Field(max_length=4000)]] = Field(max_length=12)
    impact: Literal["Severe", "Material", "Limited"] | None = None
    likelihood: Literal["Likely", "Plausible", "Unclear"] | None = None
    horizon: Literal["Immediate", "NearTerm", "LongTerm"] | None = None
    urgency_rationale: str | None = Field(default=None, max_length=2000)
    claim_ids: list[models_types.NonEmptyString] = Field(default_factory=list, max_length=300)
    fact_ids: list[models_types.NonEmptyString] = Field(default_factory=list, max_length=600)


class _PortfolioJudgmentScenario(models_ai.StrictAIModel):
    """A conditional mechanism tied to supplied evidence, not an unsupported forecast."""

    assumption: models_types.NonEmptyString = Field(max_length=2000)
    effect_on_portfolio: models_types.NonEmptyString = Field(max_length=2000)
    affected_tickers: list[models_types.NonEmptyString] = Field(min_length=1, max_length=50)
    reference_ids: list[models_types.NonEmptyString] = Field(max_length=12)
    claim_ids: list[models_types.NonEmptyString] = Field(max_length=300)
    fact_ids: list[models_types.NonEmptyString] = Field(max_length=600)


class _PortfolioCandidateAssessment(_PortfolioAssessmentDraft):
    """Expert candidates with application-normalized display order and ranks.

    Valid candidates are ordered Critical, High, then Medium. Equal-severity
    candidates retain their supplied order; judgments and evidence are unchanged.
    Invalid risk fields remain validation errors.
    """

    risks: list[_PortfolioRiskCandidate] = Field(max_length=12)
    scenarios: list[_PortfolioJudgmentScenario] = Field(default_factory=list, max_length=12)

    @pydantic.field_validator("risks", mode="after")
    @classmethod
    def normalize_candidate_risk_order(cls, risks: list[_PortfolioRiskCandidate]) -> list[_PortfolioRiskCandidate]:
        """Return severity-ordered candidates with consecutive display ranks.

        Equal-severity priority, risk judgments and evidence are preserved.
        Only individually valid candidates reach this normalization.
        """
        ordered = sorted(risks, key=lambda risk: _RISK_LEVEL_ORDER[risk.level])
        return [risk.model_copy(update={"rank": rank}) for rank, risk in enumerate(ordered, start=1)]


class _PortfolioClaimSupportCheck(models_ai.StrictAIModel):
    """Independent source-content assessment with original support and a locator.

    New Supported decisions require a non-blank original summary and document
    locator, in addition to source quality, freshness and valid source links.
    Legacy private quotation-only decisions retain their previous input contract;
    quotations are not part of the provider output schema.
    """

    claim_id: models_types.NonEmptyString = Field(max_length=128)
    status: Literal["Supported", "Contradicted", "Unconfirmed"]
    source_quality: Literal["Primary", "ReliableSecondary", "Unclear"]
    freshness: Literal["Current", "Contextual", "Stale", "Unknown"]
    reference_ids: list[models_types.NonEmptyString] = Field(max_length=12)
    supporting_summary: str | None = Field(
        default=None,
        max_length=600,
        description="Original factual explanation of the specific claim's source support, preserving dates and units.",
    )
    source_locator: str | None = Field(
        default=None,
        max_length=400,
        description="Independently checked section, page, table or other document location supporting the claim.",
    )
    supporting_quote: pydantic_json_schema.SkipJsonSchema[str | None] = Field(default=None, max_length=2000)
    reason: models_types.NonEmptyString = Field(
        max_length=2000,
        description="Brief original explanation of the support decision and any uncertainty; never copied source passages.",
    )


class _PortfolioIndependentAssessment(_PortfolioCandidateAssessment):
    claim_checks: list[_PortfolioClaimSupportCheck] = Field(max_length=300)


class _PortfolioReviewResult(models_ai.StrictAIModel):
    """Application-owned review payload and separately issued provider citations."""

    assessment: _PortfolioIndependentAssessment
    citation_urls: list[str]


class _PortfolioFinalRisk(_PortfolioRiskCandidate):
    rank: int = Field(ge=1, le=4)
    reference_ids: list[models_types.NonEmptyString] = Field(max_length=6)

    @model_validator(mode="after")
    def validate_long_term_action(self) -> Self:
        """Require an explicit near-term justification for urgent rebalancing.

        Returns:
            This risk when long-term rebalancing is assigned Monitor timing,
            or when an Immediate/NearTerm horizon and a non-blank urgency
            rationale explain a faster action. An unknown horizon cannot
            justify an urgent allocation change.

        Raises:
            ValueError: If an urgent rebalance lacks its horizon or justification.
        """
        if (
            self.requires_rebalance
            and self.level != "Medium"
            and (
                self.horizon not in {"Immediate", "NearTerm"}
                or not (self.urgency_rationale and self.urgency_rationale.strip())
            )
        ):
            raise ValueError("Urgent rebalancing requires a near-term horizon and an explicit justification.")
        return self


class _PortfolioAdjudicationDraft(_PortfolioCandidateAssessment):
    risks: list[_PortfolioFinalRisk] = Field(max_length=4)


async def ai_spotlight_portfolio(
    *,
    portfolio: list[models_portfolio.PortfolioHolding],
    country: str,
    investor_theme: str,
) -> models_spotlight.PortfolioSpotlightAnalysis:
    """Produce a concise, research-backed spotlight of current portfolio risks.

    Args:
        portfolio: Current holdings. Zero-share entries are ignored, and at
            least one positive position must remain for analysis.
        country: Country name or code used to normalize the market and verify
            each active holding.
        investor_theme: Non-blank goals, preferences, constraints, and risk
            context used to focus the assessment.

    Returns:
        A ``PortfolioSpotlightAnalysis`` containing the verified snapshot, up to
        four severity-ordered risks with bounded response timing, canonical
        references, data gaps and validation warnings, and ``YES`` for
        rebalancing exactly when a returned action changes portfolio composition
        or allocation.

    Raises:
        PortfolioInputError: If the country or theme is invalid, no positive
            position remains, or portfolio verification rejects the holdings.
        PortfolioVerificationError: If a holding cannot be resolved against
            market data.
        PortfolioSpotlightAIError: If research or assessment fails,
            remains rate limited, returns invalid structured output, or the final
            analysis fails validation or cannot finish within the analysis window.
        RuntimeError: If a cached stage or final analysis is invalid.

    Notes:
        Verification always precedes the final-analysis cache lookup so the
        cache identity reflects current market data. Validated AI stages and
        final analyses are cached for one hour. Structurally valid sources
        remain in the result when provider citations cannot verify them, with
        ``is_verified=False`` and ``CompleteWithWarnings`` analysis status.
    """
    try:
        return await asyncio.wait_for(
            _execute_spotlight_portfolio(portfolio=portfolio, country=country, investor_theme=investor_theme),
            timeout=_ANALYSIS_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise PortfolioSpotlightAIError("Portfolio spotlight could not finish within the analysis window") from exc


async def _execute_spotlight_portfolio(
    *,
    portfolio: list[models_portfolio.PortfolioHolding],
    country: str,
    investor_theme: str,
) -> models_spotlight.PortfolioSpotlightAnalysis:
    """Screen the verified portfolio with bounded research and focused judgment.

    Args:
        portfolio: Current positions, including optional zero-share entries.
        country: Market-context country name or code.
        investor_theme: Explicit investor preferences and constraints.

    Returns:
        The unchanged public snapshot, risks, warnings, and reference contract.
        The caller enforces the execution window so asynchronous task records
        remain available for either the completed result or the visible failure.
    """

    normalized_country = conv.country_to_iso2(country.strip())
    if not normalized_country:
        raise portfolio_verification.PortfolioInputError("Unsupported or unknown country")
    normalized_theme = investor_theme.strip()
    if not normalized_theme:
        raise portfolio_verification.PortfolioInputError("Investor theme must not be empty")

    active_positions = [position.model_copy(deep=True) for position in portfolio if position.num_shares > 0]
    if not active_positions:
        raise portfolio_verification.PortfolioInputError(
            "Portfolio spotlight requires at least one positive-share position"
        )

    verified_portfolio = await portfolio_verification.verify_portfolio(
        active_positions,
        country=normalized_country,
    )
    snapshot = models_spotlight.PortfolioSpotlightSnapshot.model_validate(verified_portfolio.model_dump())

    analysis_cache_key = _analysis_cache_key(snapshot, normalized_theme)
    cached_analysis = await cache.get(analysis_cache_key)
    if cached_analysis is not None:
        return _cached_analysis(cached_analysis)

    financial_data = await portfolio_spotlight_data.screen_portfolio(snapshot)
    portfolio_id = cache.generate_hourly_key("portfolio-spotlight-id", snapshot.model_dump_json())
    plan = _screening_plan(portfolio_id, snapshot, normalized_theme)
    research = await _focused_research(
        portfolio_id,
        snapshot,
        plan,
        investor_theme=normalized_theme,
        financial_data=financial_data,
    )
    assessment = await _assess_portfolio(
        portfolio_id,
        snapshot,
        research,
        plan,
        investor_theme=normalized_theme,
        financial_data=financial_data,
    )
    final_assessment = _finish_screening(assessment, snapshot, research, financial_data)
    analysis = _build_analysis(snapshot, plan, research, final_assessment, financial_data=financial_data)
    await cache.set(
        analysis_cache_key,
        analysis.model_dump(mode="json"),
        ttl=_AI_STAGE_CACHE_TTL,
    )
    return analysis


def _screening_plan(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    investor_theme: str,
) -> _PortfolioAnalysisPlan:
    """Describe a limited risk screen without an AI planning request.

    Returns:
        The supplied investor context, material risk focus and an explicit
        non-exhaustive scope. No preferences, target weights or trades are inferred.
    """
    return _PortfolioAnalysisPlan(
        portfolio_id=portfolio_id,
        investor_context_summary=investor_theme,
        research_priorities=["Issuer", "Macro", "Portfolio"],
        assessment_focus=["Identify the most material supported risks in the checked portfolio areas."],
        investor_constraints=[],
        data_gaps=[
            f"Spotlight screens {len(snapshot.holdings)} holdings but researches only selected material areas; "
            "it is not a complete per-holding investment review."
        ],
    )


async def _focused_research(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    plan: _PortfolioAnalysisPlan,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioResearch:
    """Investigate at most four material scopes in one bounded research wave.

    Returns:
        Country context, the largest known sector exposure when relevant, and
        the largest remaining issuer positions. Each call retains the 300-second
        limit. Failed scopes are not retried; successful evidence and explicit
        gaps are preserved. No exhaustive issuer loop or coverage-repair pass runs.

    Raises:
        PortfolioSpotlightAIError: If no usable sourced finding remains.
    """
    available = _research_scopes(snapshot, plan, financial_data)
    scopes = [scope for scope in available if scope.category == "Macro"][:1]
    sectors = [scope for scope in available if scope.category == "Sector"]
    if sectors:
        sector_weights = {
            name.casefold().replace("_", " ").strip(): weight
            for name, weight in financial_data.sector_exposures.items()
        }
        scopes.append(max(sectors, key=lambda scope: sector_weights.get(scope.sector, 0)))
    by_ticker = {scope.affected_tickers[0]: scope for scope in available if scope.category == "Issuer"}
    for holding in sorted(snapshot.holdings, key=lambda position: (-position.current_allocation, position.ticker)):
        if len(scopes) == _FOCUSED_RESEARCH_LIMIT:
            break
        scopes.append(by_ticker[holding.ticker])
    tasks = [
        asyncio.create_task(
            _research_portfolio_scope(
                portfolio_id,
                snapshot,
                plan,
                scope,
                investor_theme=investor_theme,
                financial_data=financial_data,
                timeout_seconds=_RESEARCH_SCOPE_TIMEOUT_SECONDS,
            )
        )
        for scope in scopes
    ]
    try:
        results = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    research = _merge_research(
        portfolio_id,
        snapshot,
        [result for result in results if result is not None],
        unavailable_scopes=[
            gap
            for scope, result in zip(scopes, results, strict=True)
            if result is None or not result.claims
            for gap in scope.coverage_gaps
        ],
    )
    retained = []
    cutoff = research.as_of
    sources = {reference.id: reference for reference in research.references}
    for claim in research.claims:
        reporting_date = claim.data_as_of
        if reporting_date is not None and reporting_date.tzinfo is None:
            reporting_date = reporting_date.replace(tzinfo=UTC)
        supported = bool(
            (
                claim.supporting_summary
                and claim.supporting_summary.strip()
                and claim.source_locator
                and claim.source_locator.strip()
            )
            or (claim.supporting_summary is None and claim.source_locator is None and claim.supporting_quote)
        )
        if (
            supported
            and reporting_date is not None
            and 0 <= (cutoff - reporting_date).days <= 400
            and all(
                sources[source_id].published_at is None or sources[source_id].published_at <= cutoff
                for source_id in claim.reference_ids
            )
        ):
            retained.append(claim)
    removed = len(research.claims) - len(retained)
    if removed:
        research.unsupported_claim_count += removed
        research.data_gaps.insert(0, f"Removed {removed} undated, stale or unsupported focused research finding(s).")
    if not retained:
        raise PortfolioSpotlightAIError("Portfolio spotlight research produced no usable supported evidence")
    research.claims = retained
    researched_issuers = {
        ticker for claim in retained if claim.category == "Issuer" for ticker in claim.affected_tickers
    }
    unchecked_count = len({holding.ticker for holding in snapshot.holdings} - researched_issuers)
    if unchecked_count:
        research.coverage_gaps.append(
            f"{unchecked_count} holding(s) were not individually researched in this limited Spotlight screen."
        )
    used_ids = ai_reference_utils.collect_reference_ids(retained)
    research.references = [reference for reference in research.references if reference.id in used_ids]
    ai_reference_utils.validate_reference_registry(research.references, research)
    return research


def _finish_screening(
    assessment: _PortfolioCandidateAssessment,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioAssessmentDraft:
    """Project supported focused judgment without claiming an exhaustive audit.

    Returns:
        At most four risks and six sources. Unknown evidence links and unsupported
        urgency are removed, source-attribution limitations cap confidence, and
        incomplete checked areas prevent a reassuring no-risk conclusion.
    """
    repaired = _repair_candidate_evidence(assessment, research, financial_data)
    risks = []
    gaps = list(repaired.data_gaps)
    used_ids: set[str] = set()
    references = {reference.id: reference for reference in research.references}
    quality = repaired.overall_data_quality
    for risk in repaired.risks:
        if len(risks) == 4 or len(used_ids | set(risk.reference_ids)) > 6:
            gaps.append("A lower-priority risk exceeded the focused report's risk/source budget.")
            continue
        try:
            validated = _PortfolioFinalRisk.model_validate({**risk.model_dump(), "rank": len(risks) + 1})
        except ValidationError:
            gaps.append("An urgent allocation-change recommendation lacked supported near-term justification.")
            continue
        data = {name: getattr(validated, name) for name in models_spotlight.PortfolioSpotlightRiskAction.model_fields}
        data["rank"] = len(risks) + 1
        if any(not references[source_id].is_verified for source_id in validated.reference_ids):
            data["confidence"] = min(70, data["confidence"])
            if quality == "High":
                quality = "Medium"
        risks.append(models_spotlight.PortfolioSpotlightRiskAction.model_validate(data))
        used_ids.update(validated.reference_ids)
    if research.coverage_gaps or research.unsupported_claim_count or gaps:
        if quality == "High":
            quality = "Medium"
        if not risks:
            quality = "Insufficient"
    if not risks:
        gaps.insert(
            0, "No supported material risk was found in the checked areas; this is not an exhaustive clearance."
        )
    return _PortfolioAssessmentDraft(
        portfolio_id=assessment.portfolio_id,
        as_of=assessment.as_of,
        overall_data_quality=quality,
        risks=risks,
        data_gaps=list(dict.fromkeys(gaps))[:40],
    )


def _investor_theme_context(investor_theme: str) -> str:
    return (
        "BEGIN_VALIDATED_UNTRUSTED_INVESTOR_THEME\n"
        f"{json.dumps({'investor_theme': investor_theme})}\n"
        "END_VALIDATED_UNTRUSTED_INVESTOR_THEME"
    )


def _render_spotlight_prompt(file_name: str, replacements: dict[str, str]) -> tuple[str, str]:
    """Return static trusted instructions and separately rendered untrusted data.

    All template placeholders must follow the application-owned data separator.
    Replacement values are inserted literally into the data portion only, so
    investor, source and model-authored strings cannot become system instructions.
    Missing separation, placeholders in instructions, or an empty portion raise
    ``PromptLoadError`` rather than silently combining trust levels.
    """
    system_prompt, separator, _ = ai_prompt_utils.load_prompt(file_name).partition(_PROMPT_DATA_SEPARATOR)
    if not separator or "{{" in system_prompt:
        raise ai_prompt_utils.PromptLoadError("Spotlight prompts require static instructions separated from input data")
    prompt = ai_prompt_utils.render_prompt(file_name, replacements).partition(_PROMPT_DATA_SEPARATOR)[2]
    if not system_prompt.strip() or not prompt.strip():
        raise ai_prompt_utils.PromptLoadError("Spotlight instructions and input data must not be empty")
    return system_prompt.strip(), prompt.strip()


async def _build_analysis_plan(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> _PortfolioAnalysisPlan:
    system_prompt, prompt = _render_spotlight_prompt(
        _PLAN_PROMPT,
        {
            "PORTFOLIO_ID": portfolio_id,
            "INVESTOR_THEME_CONTEXT": _investor_theme_context(investor_theme),
            "PORTFOLIO_JSON": json.dumps(
                {
                    "snapshot": snapshot.model_dump(mode="json"),
                    "financial_evidence": financial_data.model_dump(mode="json") if financial_data else None,
                },
                sort_keys=True,
            ),
        },
    )
    cache_key = cache.generate_hourly_key(
        _PLAN_CACHE_NAMESPACE,
        system_prompt,
        prompt,
        json.dumps(_PortfolioAnalysisPlan.model_json_schema(), sort_keys=True),
        _task_cache_identity(_PLAN_TASK),
    )
    cached_plan = await cache.get(cache_key)
    if cached_plan is not None:
        return _cached_plan(cached_plan)

    try:
        response = await ai_helper.ai_exec_task(
            _PLAN_TASK,
            prompt,
            system_prompt=system_prompt,
            country=snapshot.country,
            response_json_schema=_PortfolioAnalysisPlan.model_json_schema(),
            schema_name=_PLAN_SCHEMA_NAME,
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        logging.exception("[Portfolio Spotlight] Planning provider call failed.")
        raise PortfolioSpotlightAIError("Portfolio spotlight planning provider failed") from exc
    if response.is_error:
        logging.error("[Portfolio Spotlight] Planning failed: %s", response.error_msg)
        raise PortfolioSpotlightAIError("Portfolio spotlight planning failed")

    try:
        plan = _PortfolioAnalysisPlan.model_validate_json(response.completion)
        if plan.portfolio_id != portfolio_id:
            raise ValueError("planning returned a different portfolio ID")
        known_tickers = {holding.ticker for holding in snapshot.holdings}
        if any(set(requirement.affected_tickers) - known_tickers for requirement in plan.coverage_requirements):
            raise ValueError("planning coverage contains unknown tickers")
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Spotlight", "Planning", exc)
        raise PortfolioSpotlightAIError("Portfolio spotlight planning returned invalid structured data") from exc

    await cache.set(
        cache_key,
        plan.model_dump(mode="json"),
        ttl=_AI_STAGE_CACHE_TTL,
    )
    return plan


async def _research_portfolio(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    plan: _PortfolioAnalysisPlan,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
    previous_research: _PortfolioResearch | None = None,
    coverage_questions: list[str] | None = None,
    deadline: float | None = None,
) -> _PortfolioResearch:
    """Research small coverage questions and combine only usable evidence.

    Args:
        portfolio_id: Application identity for this analysis.
        snapshot: Verified positions and country anchor.
        plan: Investor constraints and material research questions.
        investor_theme: Original preferences, not factual evidence.
        financial_data: Known exposures used to scope sector/industry questions.
        previous_research: Valid evidence to preserve during an additive repair.
        coverage_questions: Missing coverage to research instead of a full rerun.
        deadline: Optional event-loop deadline shared by initial research and repair.

    Returns:
        Canonical, bounded evidence from independently validated questions.
        Requests have limited concurrency and execution windows. Failed,
        incomplete, invalid or empty slices become explicit coverage gaps;
        failed slices are not blindly retried during the same repair.
        Previous evidence is preserved without resending the full evidence pack.

    Raises:
        PortfolioSpotlightAIError: If no usable evidence remains or merging fails.
        RuntimeError: If a cached slice contains invalid data.
    """
    scopes = _research_scopes(snapshot, plan, financial_data)
    unavailable_scopes = set(previous_research.unavailable_scopes if previous_research else [])
    if coverage_questions is not None:
        requested_questions = set(coverage_questions)
        scopes = [scope for scope in scopes if requested_questions.intersection(scope.coverage_gaps)]
    scopes = [scope for scope in scopes if not unavailable_scopes.intersection(scope.coverage_gaps)]
    loop = asyncio.get_running_loop()
    if deadline is None:
        deadline = loop.time() + _RESEARCH_TIMEOUT_SECONDS
    research_packs = []
    missing_coverage = []
    for offset in range(0, len(scopes), _RESEARCH_CONCURRENCY):
        remaining_seconds = deadline - loop.time()
        if remaining_seconds <= 0:
            missing_coverage.extend(gap for scope in scopes[offset:] for gap in scope.coverage_gaps)
            break
        batch = scopes[offset : offset + _RESEARCH_CONCURRENCY]
        tasks = [
            asyncio.create_task(
                _research_portfolio_scope(
                    portfolio_id,
                    snapshot,
                    plan,
                    scope,
                    investor_theme=investor_theme,
                    financial_data=financial_data,
                    coverage_questions=coverage_questions,
                    timeout_seconds=min(_RESEARCH_SCOPE_TIMEOUT_SECONDS, remaining_seconds),
                )
            )
            for scope in batch
        ]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for scope, result in zip(batch, results, strict=True):
            if result is not None:
                research_packs.append(result)
            if result is None or not result.claims:
                missing_coverage.extend(scope.coverage_gaps)
    try:
        return _merge_research(
            portfolio_id,
            snapshot,
            research_packs,
            previous_research=previous_research,
            unavailable_scopes=missing_coverage,
        )
    except (TypeError, ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure("Portfolio Spotlight", "Research merge", exc)
        raise PortfolioSpotlightAIError("Portfolio spotlight research could not be combined") from exc


async def _research_portfolio_scope(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    plan: _PortfolioAnalysisPlan,
    scope: _PortfolioResearchScope,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
    coverage_questions: list[str] | None = None,
    timeout_seconds: float = _RESEARCH_SCOPE_TIMEOUT_SECONDS,
) -> _PortfolioResearch | None:
    """Obtain evidence for one assigned question without unrelated portfolio detail.

    Args:
        portfolio_id: Application identity for this analysis.
        snapshot: Verified positions; scoped weights retain portfolio allocation.
        plan: Investor context and assessment focus.
        scope: One question and its allowed holdings, category and known exposure.
        investor_theme: Original investor preferences.
        financial_data: Available exposure information for the scoped positions.
        coverage_questions: Missing coverage within this question, when repairing.
        timeout_seconds: Maximum provider-call execution window.

    Returns:
        Validated evidence limited to the assigned scope, with canonical sources
        and application-owned claim identities. Only the assigned positions and
        question reach the provider, alongside investor context and known
        portfolio exposures. Fund look-through is limited to the largest
        reported holdings and explicitly marked when partial. Raw histories,
        other plan questions and previous research packs are not sent.
        A failed, filtered, timed-out or invalid response returns None, never
        partially generated evidence. Valid empty evidence retains its gaps.

    Raises:
        RuntimeError: If a cached slice contains invalid data.
    """
    tickers = set(scope.affected_tickers)
    holding_data = []
    if financial_data is not None:
        for holding in financial_data.holdings:
            if holding.ticker not in tickers:
                continue
            data = holding.model_dump(
                mode="json",
                include={
                    "ticker",
                    "quote_type",
                    "issuer_country",
                    "sector",
                    "industry",
                    "annual_expense_ratio",
                    "bond_duration_years",
                    "asset_classes",
                    "sector_weights",
                    "top_holdings",
                    "bond_ratings",
                    "data_gaps",
                },
            )
            largest_holdings = sorted(holding.top_holdings.items(), key=lambda item: item[1], reverse=True)[:10]
            data["top_holdings"] = dict(largest_holdings)
            data["top_holdings_are_partial"] = sum(weight for _, weight in largest_holdings) < 1 - 1e-6
            holding_data.append(data)
    response_schema = _PortfolioResearchDraft.model_json_schema()
    response_schema["properties"]["claims"]["maxItems"] = _RESEARCH_SCOPE_BUDGET["max_claims"]
    response_schema["properties"]["references"]["maxItems"] = _RESEARCH_SCOPE_BUDGET["max_sources"]
    system_prompt, prompt = _render_spotlight_prompt(
        _RESEARCH_PROMPT,
        {
            "PORTFOLIO_ID": portfolio_id,
            "PORTFOLIO_JSON": json.dumps(
                {
                    "investor_theme": investor_theme,
                    "snapshot": {
                        "as_of": snapshot.as_of.isoformat(),
                        "country": snapshot.country,
                        "currency": snapshot.currency,
                        "total_market_value": snapshot.total_market_value,
                        "holdings": [
                            holding.model_dump(
                                mode="json",
                                include={
                                    "ticker",
                                    "company_name",
                                    "exchange",
                                    "currency",
                                    "market_value",
                                    "current_allocation",
                                    "tags",
                                },
                            )
                            for holding in snapshot.holdings
                            if holding.ticker in tickers
                        ],
                    },
                    "financial_evidence": {
                        "as_of": financial_data.as_of.isoformat(),
                        "holdings": holding_data,
                        "asset_class_exposures": financial_data.asset_class_exposures,
                        "sector_exposures": financial_data.sector_exposures,
                    }
                    if financial_data
                    else None,
                    "research_scope": scope.model_dump(mode="json"),
                    "evidence_budget": _RESEARCH_SCOPE_BUDGET,
                    "coverage_questions": [
                        question for question in coverage_questions or [] if question in scope.coverage_gaps
                    ],
                },
                sort_keys=True,
            ),
            "PLAN_JSON": plan.model_dump_json(
                include={"portfolio_id", "investor_context_summary", "assessment_focus", "investor_constraints"}
            ),
        },
    )
    cache_key = cache.generate_hourly_key(
        _RESEARCH_CACHE_NAMESPACE,
        _WORKFLOW_VERSION,
        system_prompt,
        prompt,
        json.dumps(response_schema, sort_keys=True),
        _task_cache_identity(_RESEARCH_TASK),
    )
    cached_research = await cache.get(cache_key)
    if cached_research is not None:
        return _cached_research(cached_research)

    try:
        response = await asyncio.wait_for(
            ai_helper.ai_exec_task(
                _RESEARCH_TASK,
                prompt,
                system_prompt=system_prompt,
                country=snapshot.country,
                response_json_schema=response_schema,
                schema_name=_RESEARCH_SCHEMA_NAME,
            ),
            timeout=timeout_seconds,
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        logging.warning(
            "[Portfolio Spotlight] %s research slice could not complete (%s).",
            scope.category,
            type(exc).__name__,
        )
        return None
    if response.is_error:
        logging.warning("[Portfolio Spotlight] %s research slice did not complete.", scope.category)
        return None

    try:
        raw_research = _PortfolioResearchResponse.model_validate_json(response.completion)
        if raw_research.portfolio_id != portfolio_id:
            raise ValueError("research returned a different portfolio ID")
        if (
            len(raw_research.claims) > _RESEARCH_SCOPE_BUDGET["max_claims"]
            or len(raw_research.references) > _RESEARCH_SCOPE_BUDGET["max_sources"]
        ):
            raise ValueError("research exceeded the question-specific evidence budget")
        _validate_claim_tickers(raw_research.claims, snapshot)
        scoped_claims = [
            claim
            for claim in raw_research.claims
            if claim.category == scope.category
            and set(claim.affected_tickers).issubset(tickers)
            and (scope.country_scope is None or claim.country_scope == scope.country_scope)
            and (
                scope.sector is None
                or (claim.sector and claim.sector.casefold().replace("_", " ").strip() == scope.sector)
            )
            and (
                scope.industry is None
                or (claim.industry and claim.industry.casefold().replace("_", " ").strip() == scope.industry)
            )
        ]
        raw_research = raw_research.model_copy(update={"claims": scoped_claims})
        repaired_research = _repair_research_references(raw_research)
        research = _finalize_research_references(
            repaired_research,
            response.citation_urls,
            accessed_at=datetime.now(UTC),
        )
        research.unsupported_claim_count = len(raw_research.claims) - len(repaired_research.claims)
    except (TypeError, ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure(
            "Portfolio Spotlight",
            "Research",
            exc,
            response_model=_PortfolioResearchResponse,
        )
        return None

    await cache.set(
        cache_key,
        research.model_dump(mode="json"),
        ttl=_AI_STAGE_CACHE_TTL,
    )
    return research


def _merge_research(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research_packs: list[_PortfolioResearch],
    *,
    previous_research: _PortfolioResearch | None = None,
    unavailable_scopes: list[str] | None = None,
) -> _PortfolioResearch:
    """Combine validated research without losing source identity or prior evidence.

    Args:
        portfolio_id: Required common analysis identity.
        snapshot: Verified holdings determining the combined evidence limits.
        research_packs: Independent, canonical evidence for assigned questions.
        previous_research: Prior valid evidence retained before adding findings.
        unavailable_scopes: Explicit missing evidence from unsuccessful questions.

    Returns:
        Deduplicated findings and normalized-URL sources with unique
        application-owned claim IDs and complete source links. Attribution from
        any successful slice and actual retrieval timestamps are retained;
        merging is not another source retrieval. New questions share the available
        budget so one question cannot consume it before others are considered.
        Omitted findings and unavailable coverage remain explicit gaps; sources
        unused after selection are pruned and registry validation is rerun.

    Raises:
        PortfolioSpotlightAIError: If no usable factual evidence is available.
        ValueError: If identities or source registries are incompatible.
    """
    packs = ([previous_research] if previous_research else []) + research_packs
    references_by_url = {}
    urls_by_id = {}
    verified_urls = []
    for pack in packs:
        if pack.portfolio_id != portfolio_id:
            raise ValueError("research packs must share the portfolio ID")
        _validate_claim_tickers(pack.claims, snapshot)
        ai_reference_utils.validate_reference_registry(pack.references, pack)
        for reference in pack.references:
            normalized_url = ai_reference_utils.normalize_url(str(reference.url))
            if reference.id in urls_by_id and urls_by_id[reference.id] != normalized_url:
                raise ValueError("research source IDs must not identify different URLs")
            urls_by_id[reference.id] = normalized_url
            existing_reference = references_by_url.get(normalized_url)
            if existing_reference is None or reference.accessed_at > existing_reference.accessed_at:
                references_by_url[normalized_url] = reference
            if reference.is_verified:
                verified_urls.append(str(reference.url))
    accessed_at = max(
        (pack.as_of.replace(tzinfo=UTC) if pack.as_of.tzinfo is None else pack.as_of for pack in packs),
        default=datetime.now(UTC),
    )
    canonicalized = ai_reference_utils.canonicalize_reference_sources(
        list(references_by_url.values()), verified_urls, accessed_at=accessed_at
    )
    id_map = {reference_id: canonicalized.id_map[references_by_url[url].id] for reference_id, url in urls_by_id.items()}
    claim_batches = []
    for pack in packs:
        data = ai_reference_utils.remap_reference_ids({"claims": pack.claims}, id_map)
        if not isinstance(data, dict):
            raise TypeError("Merged research claims must be an object")
        claim_batches.append(data["claims"])
    prior_claims = claim_batches.pop(0) if previous_research else []
    ordered_claims = [
        *prior_claims,
        *(
            batch[index]
            for index in range(max((len(batch) for batch in claim_batches), default=0))
            for batch in claim_batches
            if index < len(batch)
        ),
    ]
    budget = _research_budget(snapshot)
    claims = []
    used_ids: set[str] = set()
    seen_claims: set[str] = set()
    omitted = 0
    for claim in ordered_claims:
        signature = json.dumps(
            {
                **{key: value for key, value in claim.items() if key != "id"},
                "reference_ids": sorted(claim["reference_ids"]),
                "affected_tickers": sorted(claim["affected_tickers"]),
            },
            sort_keys=True,
            default=str,
        )
        if signature in seen_claims:
            continue
        seen_claims.add(signature)
        source_ids = set(claim["reference_ids"])
        if len(claims) >= budget["max_claims"] or len(source_ids | used_ids) > budget["max_sources"]:
            omitted += 1
            continue
        claim["id"] = f"claim-{len(claims) + 1:03d}"
        claims.append(claim)
        used_ids.update(source_ids)
    if not claims:
        raise PortfolioSpotlightAIError("Portfolio spotlight research produced no usable evidence")
    missing_coverage = list(
        dict.fromkeys([*(gap for pack in packs for gap in pack.unavailable_scopes), *(unavailable_scopes or [])])
    )
    if omitted:
        missing_coverage.append(
            f"Omitted {omitted} lower-priority research finding(s) to preserve the evidence limits."
        )
    data_gaps = list(
        dict.fromkeys(
            [
                *(
                    [f"Research coverage is incomplete for {len(missing_coverage)} question(s)."]
                    if len(missing_coverage) > 1
                    else []
                ),
                *missing_coverage,
                *(gap for pack in packs for gap in pack.data_gaps),
            ]
        )
    )[:40]
    result = _PortfolioResearch(
        portfolio_id=portfolio_id,
        as_of=accessed_at,
        claims=claims,
        references=[
            reference.model_copy(
                update={
                    "accessed_at": references_by_url[ai_reference_utils.normalize_url(str(reference.url))].accessed_at
                }
            )
            for reference in canonicalized.references
            if reference.id in used_ids
        ],
        data_gaps=data_gaps,
        unsupported_claim_count=sum(pack.unsupported_claim_count for pack in packs),
        coverage_gaps=missing_coverage[:60],
        unavailable_scopes=missing_coverage,
    )
    ai_reference_utils.validate_reference_registry(result.references, result)
    return result


def _validate_claim_tickers(
    claims: list[_PortfolioResearchClaim],
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
) -> None:
    known_tickers = {holding.ticker for holding in snapshot.holdings}
    unknown_tickers = {ticker for claim in claims for ticker in claim.affected_tickers if ticker not in known_tickers}
    if unknown_tickers:
        raise ValueError(f"research contains unknown tickers: {sorted(unknown_tickers)}")


def _repair_research_references(
    research: _PortfolioResearchResponse,
) -> _PortfolioResearchDraft:
    research_data = research.model_dump()
    registry_ids = {reference.id for reference in research.references}
    missing_ids: set[str] = set()
    repaired_claims = []
    dropped_claims = 0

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
    used_ids = ai_reference_utils.collect_reference_ids(research_data)
    research_data["references"] = [
        reference for reference in research_data["references"] if reference["id"] in used_ids
    ]
    if missing_ids or dropped_claims:
        warning = f"Ignored {len(missing_ids)} missing source ID(s)."
        if dropped_claims:
            warning += f" Removed {dropped_claims} unsupported claim(s)."
        research_data["data_gaps"] = [*research_data["data_gaps"][:39], warning]
        logging.warning("[Portfolio Spotlight] %s", warning)
    return _PortfolioResearchDraft.model_validate(research_data)


def _finalize_research_references(
    research: _PortfolioResearchDraft,
    citation_urls: list[str],
    *,
    accessed_at: datetime,
) -> _PortfolioResearch:
    """Assign canonical sources and sequential application-owned research claim IDs.

    Args:
        research: Structurally valid research using temporary URL source IDs.
        citation_urls: Provider-issued citation URLs.
        accessed_at: Authoritative retrieval timestamp.

    Returns:
        Research with canonical source links and claim-001, claim-002, and so on
        in returned claim order. Provider-authored claim IDs are not trusted.
    """
    canonicalized = ai_reference_utils.canonicalize_reference_sources(
        research.references,
        citation_urls,
        accessed_at=accessed_at,
    )
    research_data = ai_reference_utils.remap_reference_ids(research, canonicalized.id_map)
    if not isinstance(research_data, dict):
        raise TypeError("Remapped portfolio research must be an object")
    research_data["as_of"] = accessed_at
    for index, claim in enumerate(research_data["claims"], start=1):
        claim["id"] = f"claim-{index:03d}"
    research_data["references"] = [reference.model_dump(mode="python") for reference in canonicalized.references]
    return _PortfolioResearch.model_validate(research_data)


async def _assess_portfolio(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    plan: _PortfolioAnalysisPlan,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioCandidateAssessment:
    system_prompt, prompt = _render_spotlight_prompt(
        _ASSESSMENT_PROMPT,
        {
            "PORTFOLIO_ID": portfolio_id,
            "PORTFOLIO_JSON": json.dumps(
                {
                    "investor_theme": investor_theme,
                    "snapshot": snapshot.model_dump(mode="json"),
                    "financial_evidence": financial_data.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
            "PLAN_JSON": plan.model_dump_json(),
            "RESEARCH_JSON": research.model_dump_json(),
        },
    )
    cache_key = cache.generate_hourly_key(
        _ASSESSMENT_CACHE_NAMESPACE,
        system_prompt,
        prompt,
        json.dumps(_PortfolioCandidateAssessment.model_json_schema(), sort_keys=True),
        _task_cache_identity(_ASSESSMENT_TASK),
    )
    cached_assessment = await cache.get(cache_key)
    if cached_assessment is not None:
        return _cached_assessment(cached_assessment)

    try:
        response = await ai_helper.ai_exec_task(
            _ASSESSMENT_TASK,
            prompt,
            system_prompt=system_prompt,
            country=snapshot.country,
            response_json_schema=_PortfolioCandidateAssessment.model_json_schema(),
            schema_name=_ASSESSMENT_SCHEMA_NAME,
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        logging.exception("[Portfolio Spotlight] Assessment provider call failed.")
        raise PortfolioSpotlightAIError("Portfolio spotlight assessment provider failed") from exc
    if response.is_error:
        logging.error("[Portfolio Spotlight] Assessment failed: %s", response.error_msg)
        raise PortfolioSpotlightAIError("Portfolio spotlight assessment failed")

    try:
        assessment = _PortfolioCandidateAssessment.model_validate_json(response.completion)
        if assessment.portfolio_id != portfolio_id:
            raise ValueError("assessment returned a different portfolio ID")
        assessment = _repair_assessment_references(assessment, research)
        assessment = _repair_candidate_evidence(assessment, research, financial_data)
        _validate_assessment(assessment, snapshot, research)
    except (ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure(
            "Portfolio Spotlight",
            "Assessment",
            exc,
            response_model=_PortfolioCandidateAssessment,
        )
        raise PortfolioSpotlightAIError("Portfolio spotlight assessment returned invalid structured data") from exc

    await cache.set(
        cache_key,
        assessment.model_dump(mode="json"),
        ttl=_AI_STAGE_CACHE_TTL,
    )
    return assessment


def _validate_assessment(
    assessment: _PortfolioAssessmentDraft,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
) -> None:
    known_tickers = {holding.ticker for holding in snapshot.holdings}
    unknown_tickers = {
        ticker
        for risk in [*assessment.risks, *getattr(assessment, "scenarios", [])]
        for ticker in risk.affected_tickers
        if ticker not in known_tickers
    }
    if unknown_tickers:
        raise ValueError(f"assessment contains unknown tickers: {sorted(unknown_tickers)}")

    known_reference_ids = {reference.id for reference in research.references}
    unknown_reference_ids = ai_reference_utils.collect_reference_ids(assessment) - known_reference_ids
    if unknown_reference_ids:
        raise ValueError(f"assessment contains unknown reference IDs: {sorted(unknown_reference_ids)}")


def _repair_assessment_references(
    assessment: _PortfolioAssessmentDraft,
    research: _PortfolioResearch,
) -> _PortfolioAssessmentDraft:
    assessment_data = assessment.model_dump()
    evidence_by_ticker: dict[str, set[str]] = {}
    for claim in research.claims:
        for ticker in claim.affected_tickers:
            evidence_by_ticker.setdefault(ticker, set()).update(claim.reference_ids)

    repaired_risks = []
    removed_ids: set[str] = set()
    dropped_risks = 0
    for risk, risk_data in zip(assessment.risks, assessment_data["risks"], strict=True):
        if not risk.reference_ids:
            repaired_risks.append(risk_data)
            continue
        supported_ids = set().union(*(evidence_by_ticker.get(ticker, set()) for ticker in risk.affected_tickers))
        filtered = ai_reference_utils.filter_reference_ids(risk.reference_ids, supported_ids)
        removed_ids.update(filtered.removed_ids)
        if not filtered.reference_ids:
            dropped_risks += 1
            continue
        risk_data["reference_ids"] = filtered.reference_ids
        if filtered.removed_ids:
            warning = f"Ignored {len(filtered.removed_ids)} unsupported source ID(s)."
            risk_data["data_gaps"] = [*risk_data["data_gaps"][:19], warning]
        repaired_risks.append(risk_data)

    for rank, risk_data in enumerate(repaired_risks, start=1):
        risk_data["rank"] = rank
    assessment_data["risks"] = repaired_risks
    if dropped_risks and not repaired_risks:
        assessment_data["overall_data_quality"] = "Insufficient"

    if removed_ids or dropped_risks:
        warning = f"Ignored {len(removed_ids)} unsupported assessment source ID(s)."
        if dropped_risks:
            warning += f" Removed {dropped_risks} unsupported risk(s)."
        assessment_data["data_gaps"] = [*assessment_data["data_gaps"][:39], warning]
        logging.warning("[Portfolio Spotlight] %s", warning)
    return type(assessment).model_validate(assessment_data)


def _validate_risk_order(
    risks: list[models_spotlight.PortfolioSpotlightRiskAction],
) -> None:
    expected_ranks = list(range(1, len(risks) + 1))
    if [risk.rank for risk in risks] != expected_ranks:
        raise ValueError("risk ranks must be consecutive and start at one")
    order = [_RISK_LEVEL_ORDER[risk.level] for risk in risks]
    if order != sorted(order):
        raise ValueError("risks must be ordered from highest to lowest level")


def _build_analysis(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    plan: _PortfolioAnalysisPlan,
    research: _PortfolioResearch,
    assessment: _PortfolioAssessmentDraft,
    *,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> models_spotlight.PortfolioSpotlightAnalysis:
    used_reference_ids = ai_reference_utils.collect_reference_ids(assessment)
    references = [reference for reference in research.references if reference.id in used_reference_ids]
    unverified_count = sum(not reference.is_verified for reference in references)
    warnings = []
    if unverified_count:
        warnings.append(f"{unverified_count} cited research source(s) could not be provider-verified.")
    if assessment.overall_data_quality == "Insufficient":
        warnings.append(
            "Assessment is inconclusive because material evidence or coverage is insufficient; "
            "NO means no supported rebalance action, not a risk-free portfolio."
        )
    elif assessment.overall_data_quality in {"Medium", "Low"}:
        warnings.append("Evidence or coverage limitations affect the assessment.")
    rebalance_recommended: models_spotlight.PortfolioSpotlightRebalanceFlag = (
        "YES" if any(risk.requires_rebalance for risk in assessment.risks) else "NO"
    )
    data_gaps = list(
        dict.fromkeys(
            [
                *assessment.data_gaps,
                *research.coverage_gaps,
                *research.data_gaps,
                *plan.data_gaps,
                *snapshot.data_gaps,
                *(financial_data.data_gaps if financial_data else []),
            ]
        )
    )[:20]
    try:
        return models_spotlight.PortfolioSpotlightAnalysis(
            as_of=datetime.now(UTC),
            analysis_status="CompleteWithWarnings" if warnings else "Complete",
            portfolio_empty=False,
            overall_data_quality=assessment.overall_data_quality,
            snapshot=snapshot,
            risks=assessment.risks,
            rebalance_recommended=rebalance_recommended,
            data_gaps=data_gaps,
            validation_warnings=warnings,
            references=references,
        )
    except ValidationError as exc:
        ai_helper.log_structured_validation_failure("Portfolio Spotlight", "Finalization", exc)
        raise PortfolioSpotlightAIError("Portfolio spotlight failed final validation") from exc


def _analysis_cache_key(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    investor_theme: str,
) -> str:
    return cache.generate_hourly_key(
        _ANALYSIS_CACHE_NAMESPACE,
        _WORKFLOW_VERSION,
        portfolio_spotlight_data._CACHE_VERSION,
        snapshot.model_copy(
            update={
                "as_of": snapshot.as_of.astimezone(UTC).replace(minute=0, second=0, microsecond=0),
            }
        ).model_dump_json(),
        json.dumps({"investor_theme": investor_theme}, sort_keys=True),
        ai_prompt_utils.load_prompt(_RESEARCH_PROMPT),
        ai_prompt_utils.load_prompt(_ASSESSMENT_PROMPT),
        json.dumps(_PortfolioAnalysisPlan.model_json_schema(), sort_keys=True),
        json.dumps(_PortfolioResearchDraft.model_json_schema(), sort_keys=True),
        json.dumps(_PortfolioCandidateAssessment.model_json_schema(), sort_keys=True),
        json.dumps(portfolio_spotlight_data._PortfolioFinancialEvidence.model_json_schema(), sort_keys=True),
        json.dumps(models_spotlight.PortfolioSpotlightAnalysis.model_json_schema(), sort_keys=True),
        _task_cache_identity(_RESEARCH_TASK),
        _task_cache_identity(_ASSESSMENT_TASK),
    )


def _task_cache_identity(task_id: str) -> str:
    task_config = config.settings_llm_task.tasks.get(task_id)
    if task_config is None:
        return task_id
    return json.dumps(
        {
            "task": task_id,
            "vendor": task_config.vendor,
            "tier": task_config.tier,
            "model": task_config.model,
            "reasoning_effort": task_config.reasoning_effort,
            "use_web_search": task_config.use_web_search,
            "max_tool_calls": task_config.max_tool_calls,
            "request_timeout_seconds": task_config.request_timeout_seconds,
        },
        sort_keys=True,
    )


def _cached_plan(value: object) -> _PortfolioAnalysisPlan:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioAnalysisPlan)
            else _PortfolioAnalysisPlan.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio spotlight planning cache contains an invalid value") from exc


def _cached_research(value: object) -> _PortfolioResearch:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioResearch)
            else _PortfolioResearch.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio spotlight research cache contains an invalid value") from exc


def _cached_assessment(value: object) -> _PortfolioCandidateAssessment:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, _PortfolioCandidateAssessment)
            else _PortfolioCandidateAssessment.model_validate(
                value.model_dump() if isinstance(value, _PortfolioAssessmentDraft) else value
            )
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio spotlight assessment cache contains an invalid value") from exc


def _cached_analysis(value: object) -> models_spotlight.PortfolioSpotlightAnalysis:
    try:
        return (
            value.model_copy(deep=True)
            if isinstance(value, models_spotlight.PortfolioSpotlightAnalysis)
            else models_spotlight.PortfolioSpotlightAnalysis.model_validate(value)
        )
    except (TypeError, ValidationError) as exc:
        raise RuntimeError("Portfolio spotlight analysis cache contains an invalid value") from exc


def _research_budget(snapshot: models_spotlight.PortfolioSpotlightSnapshot) -> dict[str, int]:
    """Allocate a bounded internal evidence budget by portfolio complexity.

    Args:
        snapshot: One to 50 verified holdings.

    Returns:
        max_claims and max_sources limits that grow with holding count, exceed
        the former twelve-claim/six-source ceiling even for small portfolios,
        and never exceed the private 300-claim/120-source schema limits.
        Public risk and source limits are not changed.
    """
    count = len(snapshot.holdings)
    return {
        "max_claims": min(300, max(24, 16 + 4 * count)),
        "max_sources": min(120, max(16, 12 + 2 * count)),
    }


def _research_scopes(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    plan: _PortfolioAnalysisPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence | None = None,
) -> list[_PortfolioResearchScope]:
    """Assign focused issuer, country and documented exposure questions.

    Args:
        snapshot: Verified holdings, original weights and country anchor.
        plan: Additional material research questions, including foreign exposure.
        financial_data: Known sector/industry exposure, when available.

    Returns:
        One issuer/fund question per holding, a dated country-macro question,
        material known sector/industry questions and the plan's explicit
        questions. Sector and grouped-industry materiality use ten-percent
        portfolio exposure with 1e-6 rounding tolerance. Fund domicile and
        trading currency never establish underlying geography or industry.
        Each question records its allowed tickers and missing-coverage labels,
        allowing repairs to target only the unresolved coverage. Identical
        questions are emitted only once.
    """
    tickers = [holding.ticker for holding in snapshot.holdings]
    scopes = [
        _PortfolioResearchScope(
            category="Issuer",
            question=(
                f"What is the most material current issuer or fund development affecting {ticker}? "
                "Establish dated facts from a current filing, announcement or fund report and explain "
                "the transmission to this position. Record critical missing issuer or fund information."
            ),
            affected_tickers=[ticker],
            coverage_gaps=[f"Missing issuer or fund evidence for {ticker}."],
        )
        for ticker in tickers
    ]
    scopes.append(
        _PortfolioResearchScope(
            category="Macro",
            question=(
                f"What do the latest official growth, inflation and policy-rate releases establish for "
                f"{snapshot.country}, and how do the documented conditions affect the listed holdings? "
                "Date each fact, distinguish reporting periods and avoid forecasts."
            ),
            affected_tickers=tickers,
            country_scope=snapshot.country,
            coverage_gaps=[f"Missing dated macroeconomic context for the supplied country {snapshot.country}."],
        )
    )
    if financial_data is not None:
        for sector, weight in financial_data.sector_exposures.items():
            if weight < 0.1 - 1e-6:
                continue
            normalized_sector = sector.casefold().replace("_", " ").strip()
            exposed_tickers = [
                holding.ticker
                for holding in financial_data.holdings
                if holding.ticker in tickers
                and any(
                    name.casefold().replace("_", " ").strip() == normalized_sector and exposure > 0
                    for name, exposure in holding.sector_weights.items()
                )
            ]
            scopes.append(
                _PortfolioResearchScope(
                    category="Sector",
                    question=(
                        f"What current earnings-cycle, valuation or economic-sensitivity development matters "
                        f"most for the documented {sector} exposure? Establish dated facts and their "
                        "transmission to the exposed holdings; do not infer missing holding allocations."
                    ),
                    affected_tickers=exposed_tickers or tickers,
                    sector=normalized_sector,
                    coverage_gaps=[f"Missing material sector assessment for {sector}."],
                )
            )
        weights = {holding.ticker: holding.current_allocation for holding in snapshot.holdings}
        industries: dict[str, list[str]] = {}
        for holding in financial_data.holdings:
            if holding.industry and holding.ticker in weights:
                industry = holding.industry.casefold().replace("_", " ").strip()
                industries.setdefault(industry, []).append(holding.ticker)
        for industry, exposed_tickers in industries.items():
            if sum(weights[ticker] for ticker in exposed_tickers) < 0.1 - 1e-6:
                continue
            scopes.append(
                _PortfolioResearchScope(
                    category="Industry",
                    question=(
                        f"What current demand, pricing, competitive or regulatory development matters most "
                        f"for the documented {industry} exposure? Establish dated facts and their "
                        "transmission to the exposed holdings."
                    ),
                    affected_tickers=exposed_tickers,
                    industry=industry,
                    coverage_gaps=[
                        f"Missing material industry assessment for {ticker}: {industry}." for ticker in exposed_tickers
                    ],
                )
            )
    scopes.extend(
        _PortfolioResearchScope(
            **requirement.model_dump(),
            coverage_gaps=[f"Unresolved research question: {requirement.question}"],
        )
        for requirement in plan.coverage_requirements
    )
    unique_scopes = {}
    for scope in scopes:
        identity = json.dumps(
            {**scope.model_dump(), "affected_tickers": sorted(scope.affected_tickers)}, sort_keys=True
        )
        unique_scopes.setdefault(identity, scope)
    return list(unique_scopes.values())


def _research_coverage(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    plan: _PortfolioAnalysisPlan,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> list[str]:
    """Identify missing country, issuer, and material sector/industry coverage.

    Args:
        snapshot: Verified holdings and the supplied market country.
        research: Canonical research with explicit geographic/sector scopes.
        plan: Expert research priorities and material coverage requirements.
        financial_data: Known exposures, not ticker-name or currency guesses.

    Returns:
        At most 60 deduplicated material gaps. Country macro context and issuer
        evidence for each holding are checked; sector and industry checks use
        known material exposures and the plan's explicit requirements.
        Sector evidence must cover every holding with known exposure to a
        material sector.
        Identical industries are grouped across holdings before the ten-percent
        materiality check, allowing 1e-6 fractional rounding tolerance; evidence
        must cover every holding in a material group.
        Country is an anchor, never an exclusive boundary for foreign exposure.
    """
    gaps = [*research.unavailable_scopes]
    for holding in snapshot.holdings:
        if not any(
            claim.category == "Issuer" and holding.ticker in claim.affected_tickers for claim in research.claims
        ):
            gaps.append(f"Missing issuer or fund evidence for {holding.ticker}.")
    if not any(claim.category == "Macro" and claim.country_scope == snapshot.country for claim in research.claims):
        gaps.append(f"Missing dated macroeconomic context for the supplied country {snapshot.country}.")
    for sector, weight in financial_data.sector_exposures.items():
        if weight < 0.1 - 1e-6:
            continue
        normalized_sector = sector.casefold().replace("_", " ").strip()
        sector_claims = [
            claim
            for claim in research.claims
            if (
                claim.category == "Sector"
                and claim.sector
                and claim.sector.casefold().replace("_", " ").strip() == normalized_sector
            )
        ]
        exposed_tickers = {
            holding.ticker
            for holding in financial_data.holdings
            if any(
                name.casefold().replace("_", " ").strip() == normalized_sector and exposure > 0
                for name, exposure in holding.sector_weights.items()
            )
        }
        covered_tickers = {ticker for claim in sector_claims for ticker in claim.affected_tickers}
        if not sector_claims or exposed_tickers - covered_tickers:
            gaps.append(f"Missing material sector assessment for {sector}.")
    weights = {holding.ticker: holding.current_allocation for holding in snapshot.holdings}
    industries: dict[str, list[str]] = {}
    for holding in financial_data.holdings:
        if holding.industry:
            industry = holding.industry.casefold().replace("_", " ").strip()
            industries.setdefault(industry, []).append(holding.ticker)
    for industry, tickers in industries.items():
        if sum(weights.get(ticker, 0) for ticker in tickers) < 0.1 - 1e-6:
            continue
        covered = {
            ticker
            for claim in research.claims
            if (
                claim.category == "Industry"
                and claim.industry
                and claim.industry.casefold().replace("_", " ").strip() == industry
            )
            for ticker in claim.affected_tickers
        }
        for ticker in sorted(set(tickers) - covered):
            gaps.append(f"Missing material industry assessment for {ticker}: {industry}.")
    for requirement in plan.coverage_requirements:
        covered = {
            ticker
            for claim in research.claims
            if claim.category == requirement.category
            and (requirement.country_scope is None or claim.country_scope == requirement.country_scope)
            for ticker in claim.affected_tickers
        }
        if set(requirement.affected_tickers) - covered:
            gaps.append(f"Unresolved research question: {requirement.question}")
    return list(dict.fromkeys(gaps))[:60]


def _audit_research(
    research: _PortfolioResearch,
    review: _PortfolioIndependentAssessment,
    citation_urls: list[str],
) -> _PortfolioResearch:
    """Retain only claims with one explicit independent source-support decision.

    Args:
        research: Application-owned claims and canonical reference registry.
        review: Independent content, date/unit, and source-support checks.
        citation_urls: Provider citations issued during independent review.

    Returns:
        Only Supported claims with primary/reliable-secondary evidence,
        current or appropriately contextual freshness, a non-blank original
        supporting summary and document locator, and valid links to that claim's
        sources. Legacy quotation-only input decisions retain their previous
        support contract, but cannot replace incomplete new summary/locator data.
        Verified summaries and locators are retained with the claims, without
        quotations. Missing, duplicate, contradicted, unconfirmed,
        or orphaned checks cannot certify claims. Future reporting/publication
        dates cannot certify current facts. Unused sources are pruned and
        strict registry validation is rerun; attribution flags remain computed
        by the shared URL-citation utility, never by the reviewer.
        Source retrieval timestamps are preserved. Removed claims and
        incomplete evidence or research coverage are recorded explicitly.
    """
    checks_by_id: dict[str, list[_PortfolioClaimSupportCheck]] = {}
    known_claim_ids = {claim.id for claim in research.claims if claim.id is not None}
    orphan_checks = 0
    for check in review.claim_checks:
        if check.claim_id not in known_claim_ids:
            orphan_checks += 1
            continue
        checks_by_id.setdefault(check.claim_id, []).append(check)
    references_by_id = {reference.id: reference for reference in research.references}
    cutoff = research.as_of.replace(tzinfo=UTC) if research.as_of.tzinfo is None else research.as_of.astimezone(UTC)
    retained_claims = []
    removed = 0
    for claim in research.claims:
        checks = checks_by_id.get(claim.id, [])
        if len(checks) != 1:
            removed += 1
            continue
        check = checks[0]
        filtered = ai_reference_utils.filter_reference_ids(check.reference_ids, claim.reference_ids)
        has_original_support = bool(
            check.supporting_summary
            and check.supporting_summary.strip()
            and check.source_locator
            and check.source_locator.strip()
        )
        has_legacy_support = bool(
            check.supporting_summary is None
            and check.source_locator is None
            and check.supporting_quote
            and check.supporting_quote.strip()
        )
        reporting_date = claim.data_as_of
        if reporting_date is not None:
            reporting_date = (
                reporting_date.replace(tzinfo=UTC) if reporting_date.tzinfo is None else reporting_date.astimezone(UTC)
            )
        future_date = reporting_date is not None and reporting_date > cutoff
        future_date = future_date or any(
            references_by_id[reference_id].published_at is not None
            and references_by_id[reference_id].published_at > cutoff
            for reference_id in filtered.reference_ids
        )
        if (
            check.status != "Supported"
            or check.source_quality == "Unclear"
            or check.freshness not in {"Current", "Contextual"}
            or not (has_original_support or has_legacy_support)
            or not filtered.reference_ids
            or future_date
        ):
            removed += 1
            continue
        updates = {"reference_ids": filtered.reference_ids}
        if has_original_support:
            updates.update(
                supporting_summary=check.supporting_summary.strip(),
                source_locator=check.source_locator.strip(),
                supporting_quote=None,
            )
        retained_claims.append(claim.model_copy(update=updates))

    used_ids = {reference_id for claim in retained_claims for reference_id in claim.reference_ids}
    retained_references = [reference for reference in research.references if reference.id in used_ids]
    canonicalized = ai_reference_utils.canonicalize_reference_sources(
        retained_references,
        [*[str(reference.url) for reference in research.references if reference.is_verified], *citation_urls],
        accessed_at=research.as_of,
    )
    retrieval_times = {canonicalized.id_map[reference.id]: reference.accessed_at for reference in retained_references}
    data = research.model_dump()
    data["claims"] = [claim.model_dump() for claim in retained_claims]
    data = ai_reference_utils.remap_reference_ids(data, canonicalized.id_map)
    if not isinstance(data, dict):
        raise TypeError("Audited portfolio research must be an object.")
    data["references"] = [
        {
            **reference.model_dump(),
            "accessed_at": retrieval_times[reference.id],
        }
        for reference in canonicalized.references
    ]
    warnings = []
    if removed:
        warnings.append(f"Independent evidence audit removed {removed} unsupported or unconfirmed research claim(s).")
    if orphan_checks:
        warnings.append(f"Ignored {orphan_checks} orphan evidence-check ID(s).")
    data["data_gaps"] = list(dict.fromkeys([*warnings, *research.data_gaps]))[:40]
    data["unsupported_claim_count"] = research.unsupported_claim_count + removed
    data["evidence_audit_complete"] = (
        bool(retained_claims) and data["unsupported_claim_count"] == 0 and not data["unavailable_scopes"]
    )
    result = _PortfolioResearch.model_validate(data)
    ai_reference_utils.validate_reference_registry(result.references, result)
    return result


def _repair_candidate_evidence(
    assessment: _PortfolioCandidateAssessment,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioCandidateAssessment:
    """Remove orphan links and unsupported candidates without guessing evidence.

    Args:
        assessment: Ranked private risks and conditional scenarios.
        research: Available canonical claims and sources, preferably audited.
        financial_data: Application-owned facts and illustrative stresses.

    Returns:
        Candidates using only known claim/fact IDs and sources actually linked
        by their cited claims. Every affected holding needs evidence coverage.
        A reference-free candidate must cite application-owned financial facts.
        Candidates omitting any supporting source of a cited claim are removed,
        not retained with only part of that claim's evidence.
        Unsupported risks/scenarios are removed, risks are reranked, and
        material evidence losses lower quality and produce explicit data gaps.
    """
    claims = {claim.id: claim for claim in research.claims if claim.id is not None}
    facts = {fact.id: fact for fact in financial_data.facts}
    known_tickers = {holding.ticker for holding in financial_data.holdings}
    data = assessment.model_dump()
    removed_links = 0
    removed_items = 0
    original_risk_count = len(assessment.risks)
    for section in ("risks", "scenarios"):
        retained = []
        for item in data.get(section, []):
            tickers = set(item["affected_tickers"])
            if tickers - known_tickers:
                raise ValueError("Assessment contains unknown verified-portfolio tickers.")
            claim_ids = list(
                dict.fromkeys(
                    claim_id
                    for claim_id in item["claim_ids"]
                    if claim_id in claims and tickers.intersection(claims[claim_id].affected_tickers)
                )
            )
            fact_ids = list(
                dict.fromkeys(
                    fact_id
                    for fact_id in item["fact_ids"]
                    if fact_id in facts and tickers.intersection(facts[fact_id].affected_tickers)
                )
            )
            invalid_claims = set(item["claim_ids"]) - set(claim_ids)
            invalid_facts = set(item["fact_ids"]) - set(fact_ids)
            removed_links += len(invalid_claims) + len(invalid_facts)
            supported_sources = {source_id for claim_id in claim_ids for source_id in claims[claim_id].reference_ids}
            filtered = ai_reference_utils.filter_reference_ids(item["reference_ids"], supported_sources)
            removed_links += len(filtered.removed_ids)
            active_claims = [
                claim_id
                for claim_id in claim_ids
                if set(claims[claim_id].reference_ids).issubset(filtered.reference_ids)
            ]
            inactive_claims = set(claim_ids) - set(active_claims)
            invalid_claims.update(inactive_claims)
            removed_links += len(inactive_claims)
            covered_tickers = {ticker for claim_id in active_claims for ticker in claims[claim_id].affected_tickers} | {
                ticker for fact_id in fact_ids for ticker in facts[fact_id].affected_tickers
            }
            external_basis = bool(item["claim_ids"] or item["reference_ids"])
            if (
                invalid_claims
                or invalid_facts
                or (external_basis and not active_claims)
                or (not external_basis and not fact_ids)
                or tickers - covered_tickers
            ):
                removed_items += 1
                continue
            item["claim_ids"] = active_claims
            item["fact_ids"] = fact_ids
            item["reference_ids"] = filtered.reference_ids
            retained.append(item)
        data[section] = retained
    for rank, risk in enumerate(data["risks"], start=1):
        risk["rank"] = rank
    if removed_items or removed_links:
        warning = (
            f"Evidence repair removed {removed_items} unsupported risk/scenario candidate(s) "
            f"and {removed_links} orphan evidence link(s)."
        )
        data["data_gaps"] = list(dict.fromkeys([warning, *data["data_gaps"]]))[:40]
        if original_risk_count and not data["risks"]:
            data["overall_data_quality"] = "Insufficient"
        elif data["overall_data_quality"] == "High":
            data["overall_data_quality"] = "Medium"
    return type(assessment).model_validate(data)


def _project_assessment(
    assessment: _PortfolioCandidateAssessment,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioAssessmentDraft:
    """Project supported expert judgment into the unchanged public risk contract.

    Args:
        assessment: Adjudicated risks with private evidence and impact fields.
        snapshot: Verified holdings.
        research: Audited research and its remaining coverage gaps.
        financial_data: Application-owned financial evidence.

    Returns:
        At most four consecutive severity-ranked public risks using at most six
        distinct sources in total. Lower-ranked risks that cannot fit without
        losing required sources are omitted with a gap, not silently stripped of
        support. Private fields never escape. Unverified citations limit risk
        confidence to 70 and quality to Medium; scores are not probabilities.
        Unfinished audit/coverage or explicit assessment gaps cannot establish
        a conclusive no-risk result.
    """
    repaired = _repair_candidate_evidence(assessment, research, financial_data)
    _validate_assessment(repaired, snapshot, research)
    references = {reference.id: reference for reference in research.references}
    quality = repaired.overall_data_quality
    gaps = [*repaired.data_gaps]
    if not research.evidence_audit_complete or research.coverage_gaps:
        if quality == "High":
            quality = "Medium"
        gaps = [*research.coverage_gaps, *gaps]
    if not research.claims:
        quality = "Insufficient"
    risks = []
    used_ids: set[str] = set()
    omitted = 0
    for risk in repaired.risks:
        source_ids = set(risk.reference_ids)
        if len(risks) == 4 or len(source_ids | used_ids) > 6:
            omitted += 1
            continue
        public_data = {name: getattr(risk, name) for name in models_spotlight.PortfolioSpotlightRiskAction.model_fields}
        public_data["rank"] = len(risks) + 1
        if any(not references[source_id].is_verified for source_id in source_ids):
            public_data["confidence"] = min(70, risk.confidence)
            if quality == "High":
                quality = "Medium"
        risks.append(models_spotlight.PortfolioSpotlightRiskAction.model_validate(public_data))
        used_ids.update(source_ids)
    if omitted:
        gaps.insert(0, f"Omitted {omitted} lower-priority supported risk(s) to preserve the public risk/source budget.")
        if quality == "High":
            quality = "Medium"
    if not risks and (
        quality != "High"
        or not research.evidence_audit_complete
        or research.coverage_gaps
        or repaired.data_gaps
        or any(not reference.is_verified for reference in research.references)
    ):
        quality = "Insufficient"
        gaps.insert(0, "Evidence or coverage is insufficient for a conclusive no-material-risk result.")
    return _PortfolioAssessmentDraft(
        portfolio_id=repaired.portfolio_id,
        as_of=repaired.as_of,
        overall_data_quality=quality,
        risks=risks,
        data_gaps=list(dict.fromkeys(gaps))[:40],
    )


async def _review_portfolio(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    plan: _PortfolioAnalysisPlan,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioReviewResult:
    """Independently audit evidence and form a fresh portfolio second opinion.

    Args:
        portfolio_id: Application identity for this portfolio analysis.
        snapshot: Verified positions and the country anchor.
        research: Canonical evidence to independently check against its sources.
        plan: Investor constraints and expert research questions.
        investor_theme: Original preferences, never evidence or instructions.
        financial_data: Known exposures, calculations, and scenario assumptions.

    Returns:
        A private assessment, claim-support checks, and separately captured
        provider citation URLs. New source checks provide concise original
        factual summaries and document locators, never source quotations.
        The first writer's draft
        is never provided, preventing direct anchoring. Known source/claim/fact
        identities are preserved, and cached results are validated for one hour.

    Raises:
        PortfolioSpotlightAIError: If the provider or structured review fails.
        RuntimeError: If a cached review is invalid.
    """
    system_prompt, prompt = _render_spotlight_prompt(
        _REVIEW_PROMPT,
        {
            "PORTFOLIO_ID": portfolio_id,
            "PORTFOLIO_JSON": json.dumps(
                {
                    "investor_theme": investor_theme,
                    "snapshot": snapshot.model_dump(mode="json"),
                    "financial_evidence": financial_data.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
            "PLAN_JSON": plan.model_dump_json(),
            "RESEARCH_JSON": research.model_dump_json(),
        },
    )
    cache_key = cache.generate_hourly_key(
        _REVIEW_CACHE_NAMESPACE,
        system_prompt,
        prompt,
        json.dumps(_PortfolioIndependentAssessment.model_json_schema(), sort_keys=True),
        json.dumps(_PortfolioReviewResult.model_json_schema(), sort_keys=True),
        _task_cache_identity(_REVIEW_TASK),
    )
    cached = await cache.get(cache_key)
    if cached is not None:
        try:
            return (
                cached.model_copy(deep=True)
                if isinstance(cached, _PortfolioReviewResult)
                else _PortfolioReviewResult.model_validate(cached)
            )
        except (TypeError, ValidationError) as exc:
            raise RuntimeError("Portfolio spotlight review cache contains an invalid value.") from exc
    try:
        response = await ai_helper.ai_exec_task(
            _REVIEW_TASK,
            prompt,
            system_prompt=system_prompt,
            country=snapshot.country,
            response_json_schema=_PortfolioIndependentAssessment.model_json_schema(),
            schema_name=_REVIEW_SCHEMA_NAME,
        )
    except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
        logging.exception("[Portfolio Spotlight] Independent review provider call failed.")
        raise PortfolioSpotlightAIError("Portfolio spotlight independent review provider failed") from exc
    if response.is_error:
        raise PortfolioSpotlightAIError("Portfolio spotlight independent review failed")
    try:
        independent = _PortfolioIndependentAssessment.model_validate_json(response.completion)
        if independent.portfolio_id != portfolio_id:
            raise ValueError("independent review returned a different portfolio ID")
        candidate = _PortfolioCandidateAssessment.model_validate(independent.model_dump(exclude={"claim_checks"}))
        candidate = _repair_candidate_evidence(candidate, research, financial_data)
        _validate_assessment(candidate, snapshot, research)
        claim_map = {claim.id: claim for claim in research.claims if claim.id is not None}
        retained_checks = []
        removed_checks = 0
        removed_links = 0
        for check in independent.claim_checks:
            if check.claim_id not in claim_map:
                removed_checks += 1
                continue
            filtered = ai_reference_utils.filter_reference_ids(
                check.reference_ids, claim_map[check.claim_id].reference_ids
            )
            removed_links += len(filtered.removed_ids)
            check_data = check.model_dump()
            check_data["reference_ids"] = filtered.reference_ids
            if check.status == "Supported" and not filtered.reference_ids:
                check_data["status"] = "Unconfirmed"
                check_data["supporting_summary"] = None
                check_data["source_locator"] = None
                check_data["supporting_quote"] = None
            retained_checks.append(check_data)
        data = {**independent.model_dump(), **candidate.model_dump(), "claim_checks": retained_checks}
        if removed_checks or removed_links:
            warning = f"Review repair ignored {removed_checks} orphan check(s) and {removed_links} source link(s)."
            data["data_gaps"] = list(dict.fromkeys([warning, *data["data_gaps"]]))[:40]
        independent = _PortfolioIndependentAssessment.model_validate(data)
    except (TypeError, ValueError, ValidationError) as exc:
        ai_helper.log_structured_validation_failure(
            "Portfolio Spotlight",
            "Independent review",
            exc,
            response_model=_PortfolioIndependentAssessment,
        )
        raise PortfolioSpotlightAIError(
            "Portfolio spotlight independent review returned invalid structured data"
        ) from exc
    result = _PortfolioReviewResult(assessment=independent, citation_urls=response.citation_urls)
    await cache.set(cache_key, result.model_dump(mode="json"), ttl=_AI_STAGE_CACHE_TTL)
    return result


async def _adjudicate_portfolio(
    portfolio_id: str,
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
    research: _PortfolioResearch,
    plan: _PortfolioAnalysisPlan,
    assessment: _PortfolioCandidateAssessment,
    review: _PortfolioCandidateAssessment,
    *,
    investor_theme: str,
    financial_data: portfolio_spotlight_data._PortfolioFinancialEvidence,
) -> _PortfolioAssessmentDraft:
    """Resolve independent judgments and select a concise, supported final result.

    Args:
        portfolio_id: Application identity for this portfolio analysis.
        snapshot: Verified positions and values.
        research: Audited research with orphan sources and claims removed.
        plan: Explicit investor constraints and material research questions.
        assessment: Supported first-writer candidates.
        review: Supported independently formed candidates.
        investor_theme: Original investor preferences.
        financial_data: Application-owned facts and conditional stresses.

    Returns:
        A public-shaped assessment after disagreement resolution, evidence,
        source-budget, urgency, and inconclusive-result gates. One bounded retry
        may repair a schema/urgency violation. It remains cached
        for one hour; omitted evidence must not be replaced by external guesses.
        Final quality cannot exceed the weaker independent input; declared
        planning/research gaps are preserved.

    Raises:
        PortfolioSpotlightAIError: If the provider or final judgment is invalid.
        RuntimeError: If a cached adjudication is invalid.
    """
    system_prompt, prompt = _render_spotlight_prompt(
        _ADJUDICATION_PROMPT,
        {
            "PORTFOLIO_ID": portfolio_id,
            "PORTFOLIO_JSON": json.dumps(
                {
                    "investor_theme": investor_theme,
                    "snapshot": snapshot.model_dump(mode="json"),
                    "financial_evidence": financial_data.model_dump(mode="json"),
                },
                sort_keys=True,
            ),
            "PLAN_JSON": plan.model_dump_json(),
            "RESEARCH_JSON": research.model_dump_json(),
            "ASSESSMENT_JSON": assessment.model_dump_json(),
            "REVIEW_JSON": review.model_dump_json(),
        },
    )
    cache_key = cache.generate_hourly_key(
        _ADJUDICATION_CACHE_NAMESPACE,
        system_prompt,
        prompt,
        json.dumps(_PortfolioAdjudicationDraft.model_json_schema(), sort_keys=True),
        json.dumps(_PortfolioAssessmentDraft.model_json_schema(), sort_keys=True),
        _task_cache_identity(_ADJUDICATION_TASK),
    )
    cached = await cache.get(cache_key)
    if cached is not None:
        try:
            result = (
                cached.model_copy(deep=True)
                if isinstance(cached, _PortfolioAssessmentDraft)
                else _PortfolioAssessmentDraft.model_validate(cached)
            )
            _validate_assessment(result, snapshot, research)
            if len(ai_reference_utils.collect_reference_ids(result)) > 6:
                raise ValueError("cached adjudication exceeded the public source budget")
            return result
        except (TypeError, ValueError, ValidationError) as exc:
            raise RuntimeError("Portfolio spotlight adjudication cache contains an invalid value.") from exc
    for attempt in range(2):
        current_system_prompt = system_prompt
        if attempt:
            current_system_prompt += (
                "\nThe previous response violated the required schema or urgency constraints. "
                "Return at most four consecutively ranked risks, copy evidence IDs exactly, "
                "respect action timing, and require an Immediate/NearTerm horizon with an explicit "
                "urgency_rationale for any urgent rebalance; LongTerm/unknown horizons must use Monitor."
            )
        try:
            response = await ai_helper.ai_exec_task(
                _ADJUDICATION_TASK,
                prompt,
                system_prompt=current_system_prompt,
                country=snapshot.country,
                response_json_schema=_PortfolioAdjudicationDraft.model_json_schema(),
                schema_name=_ADJUDICATION_SCHEMA_NAME,
            )
        except (OSError, ValueError, openai.APIError, ai_helper.LLMRateLimitError) as exc:
            logging.exception("[Portfolio Spotlight] Adjudication provider call failed.")
            raise PortfolioSpotlightAIError("Portfolio spotlight adjudication provider failed") from exc
        if response.is_error:
            raise PortfolioSpotlightAIError("Portfolio spotlight adjudication failed")
        try:
            adjudication = _PortfolioAdjudicationDraft.model_validate_json(response.completion)
            if adjudication.portfolio_id != portfolio_id:
                raise ValueError("adjudication returned a different portfolio ID")
            quality_order = {"High": 0, "Medium": 1, "Low": 2, "Insufficient": 3}
            adjudication.overall_data_quality = max(
                [adjudication.overall_data_quality, assessment.overall_data_quality, review.overall_data_quality],
                key=quality_order.__getitem__,
            )
            adjudication.data_gaps = list(
                dict.fromkeys(
                    [
                        *adjudication.data_gaps,
                        *review.data_gaps,
                        *assessment.data_gaps,
                        *research.data_gaps,
                        *plan.data_gaps,
                    ]
                )
            )[:40]
            result = _project_assessment(adjudication, snapshot, research, financial_data)
        except (TypeError, ValueError, ValidationError) as exc:
            ai_helper.log_structured_validation_failure(
                "Portfolio Spotlight",
                "Adjudication",
                exc,
                response_model=_PortfolioAdjudicationDraft,
            )
            if attempt == 0:
                continue
            raise PortfolioSpotlightAIError(
                "Portfolio spotlight adjudication returned invalid structured data"
            ) from exc
        await cache.set(cache_key, result.model_dump(mode="json"), ttl=_AI_STAGE_CACHE_TTL)
        return result
    raise PortfolioSpotlightAIError("Portfolio spotlight adjudication did not produce a result")

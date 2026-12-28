"""Black-box cases for the documented expert spotlight flow and trust boundaries."""

import asyncio
import datetime
from unittest import mock

import pytest

from app.models import ai_portfolio_spotlight as models_spotlight
from app.models import portfolio as models_portfolio
from app.services import msai_spotlight_portfolio as service
from app.services import portfolio_spotlight_data
from app.utils import ai_reference
from tests import portfolio_service_fixtures as boundaries
from tests import portfolio_spotlight_fixtures as fixtures

_AS_OF = datetime.datetime(2026, 12, 26, tzinfo=datetime.UTC)
_ISSUER_URL = "https://example.com/issuer"
_MACRO_URL = "https://example.com/macro"
_ISSUER_ID = ai_reference.generate_source_id(_ISSUER_URL)


def _snapshot(count=1, country="US"):
    tickers = ["NASDAQ:AAPL"] if count == 1 else [f"NASDAQ:T{index}" for index in range(count)]
    return models_spotlight.PortfolioSpotlightSnapshot(
        as_of=_AS_OF,
        country=country,
        currency="USD",
        total_market_value=100,
        holdings=[
            models_portfolio.PortfolioVerifiedHolding(
                ticker=ticker,
                company_name=ticker,
                exchange="NASDAQ",
                currency="USD",
                num_shares=100 / count,
                avg_price=0,
                market_price=1,
                price_source="MarketData",
                market_value=100 / count,
                current_allocation=1 / count,
                target_allocation=None,
                allocation_drift=None,
                unrealized_profit_loss=None,
                tags=None,
            )
            for ticker in tickers
        ],
        data_gaps=[],
    )


def _plan_data():
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "investor_context_summary": "Explicit growth preference; withdrawal needs are unspecified.",
        "research_priorities": ["Issuer", "Macro", "Portfolio"],
        "assessment_focus": ["Assess issuer and country conditions against the actual positions."],
        "investor_constraints": ["Prioritize growth."],
        "data_gaps": [],
        "hypotheses": ["Concentration may impair diversification; verify rather than assume."],
        "coverage_requirements": [],
    }


def _research_data():
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "as_of": _AS_OF.isoformat(),
        "claims": [
            {
                "id": "provider-claim",
                "category": "Issuer",
                "text": "Reported sales declined by five percent.",
                "affected_tickers": ["NASDAQ:AAPL"],
                "reference_ids": [_ISSUER_URL],
                "country_scope": None,
                "sector": None,
                "industry": None,
                "data_as_of": _AS_OF.isoformat(),
                "supporting_quote": "Sales declined by five percent.",
                "transmission_to_portfolio": "A weaker sales trend could affect earnings.",
            },
            {
                "id": None,
                "category": "Macro",
                "text": "The supplied market's policy rate is unchanged.",
                "affected_tickers": ["NASDAQ:AAPL"],
                "reference_ids": [_MACRO_URL],
                "country_scope": "US",
                "sector": None,
                "industry": None,
                "data_as_of": _AS_OF.isoformat(),
                "supporting_quote": "The policy rate is unchanged.",
                "transmission_to_portfolio": "Discount-rate sensitivity remains relevant.",
            },
        ],
        "data_gaps": [],
        "references": [
            {
                "id": url,
                "title": "Synthetic source for an offline contract test",
                "publisher": "Issuer" if url == _ISSUER_URL else "Central bank",
                "source_type": "Issuer" if url == _ISSUER_URL else "Regulatory",
                "published_at": _AS_OF.isoformat(),
                "accessed_at": None,
                "url": url,
            }
            for url in (_ISSUER_URL, _MACRO_URL)
        ],
    }


def _canonical_research():
    data = _research_data()
    data["portfolio_id"] = "portfolio-test"
    return service._finalize_research_references(
        service._PortfolioResearchDraft.model_validate(data),
        [_ISSUER_URL, _MACRO_URL],
        accessed_at=_AS_OF,
    )


def _risk_data(**updates):
    data = fixtures.risk(level="Medium", reference_ids=[_ISSUER_ID]).model_dump(mode="json")
    data.update(
        {
            "impact": "Material",
            "likelihood": "Plausible",
            "horizon": "LongTerm",
            "urgency_rationale": "A persistent earnings risk requires monitoring, not urgent trading.",
            "claim_ids": ["claim-001"],
            "fact_ids": [],
        }
    )
    data.update(updates)
    return data


def _assessment_data(*risks):
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "as_of": _AS_OF.isoformat(),
        "overall_data_quality": "High",
        "risks": list(risks),
        "scenarios": [],
        "data_gaps": [],
    }


def _review_data(*, statuses=("Supported", "Supported"), risks=None):
    data = _assessment_data(*(risks if risks is not None else [_risk_data()]))
    data["claim_checks"] = [
        {
            "claim_id": f"claim-{index:03d}",
            "status": status,
            "source_quality": "Primary",
            "freshness": "Current",
            "reference_ids": [ai_reference.generate_source_id(url)],
            "supporting_quote": "Source text supports this claim." if status == "Supported" else None,
            "reason": "Independently checked source content, reporting date, and units.",
        }
        for index, (status, url) in enumerate(zip(statuses, (_ISSUER_URL, _MACRO_URL), strict=True), start=1)
    ]
    return data


def _candidate(*risks):
    data = _assessment_data(*risks)
    data["portfolio_id"] = "portfolio-test"
    return service._PortfolioCandidateAssessment.model_validate(data)


def _review(**kwargs):
    data = _review_data(**kwargs)
    data["portfolio_id"] = "portfolio-test"
    return service._PortfolioIndependentAssessment.model_validate(data)


def _plan():
    data = _plan_data()
    data["portfolio_id"] = "portfolio-test"
    return service._PortfolioAnalysisPlan.model_validate(data)


def _financial():
    return portfolio_spotlight_data._portfolio_evidence(_snapshot(), [])


class _ExpertAI:
    def __init__(self, *, verified=True, statuses=("Supported", "Supported"), fail_review=False):
        self.calls = []
        self.verified = verified
        self.statuses = statuses
        self.fail_review = fail_review

    async def __call__(self, task_id, prompt, **kwargs):
        self.calls.append((task_id, prompt))
        if task_id == "SPOTLIGHT_PORTFOLIO_REVIEW" and self.fail_review:
            raise OSError("independent reviewer unavailable")
        payloads = {
            "SPOTLIGHT_PORTFOLIO_PLAN": _plan_data(),
            "SPOTLIGHT_PORTFOLIO_RESEARCH": _research_data(),
            "SPOTLIGHT_PORTFOLIO_ASSESS": _assessment_data(_risk_data(risk="INITIAL_WRITER_ONLY sales risk.")),
            "SPOTLIGHT_PORTFOLIO_REVIEW": _review_data(statuses=self.statuses),
            "SPOTLIGHT_PORTFOLIO_ADJUDICATE": _assessment_data(_risk_data()),
        }
        citations = (_ISSUER_URL, _MACRO_URL) if self.verified else ()
        queued = boundaries.QueuedAI(boundaries.AIResponse(payloads[task_id], citation_urls=citations))
        return await queued(task_id, prompt, **kwargs)


def _invoke(ai, *, memory=None):
    memory = memory or boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=ai),
        mock.patch.object(
            service.portfolio_verification.services_stock,
            "resolve_symbol",
            new=boundaries.market_resolver({"NASDAQ:AAPL": 100}),
        ),
    ):
        return asyncio.run(
            service.ai_spotlight_portfolio(
                portfolio=[fixtures.request_holding()],
                country="US",
                investor_theme="Prioritize growth.",
            )
        )


def test_unconfirmed_evidence_cannot_produce_a_clean_no_risk_result():
    result = _invoke(_ExpertAI(statuses=("Unconfirmed", "Unconfirmed")))

    assert result.risks == []
    assert result.rebalance_recommended == "NO"
    assert result.overall_data_quality == "Insufficient"
    assert result.analysis_status == "CompleteWithWarnings"
    assert any("inconclusive" in warning.lower() for warning in result.validation_warnings)


def test_independent_provider_failure_preserves_existing_service_error_contract():
    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke(_ExpertAI(fail_review=True))


@pytest.mark.parametrize(
    ("source_quality", "freshness"),
    [("Primary", "Current"), ("ReliableSecondary", "Contextual")],
)
def test_evidence_audit_accepts_original_summaries_and_source_locators_without_quotes(source_quality, freshness):
    research = _canonical_research()
    data = _review_data(risks=[])
    data["portfolio_id"] = research.portfolio_id
    for check in data["claim_checks"]:
        check.pop("supporting_quote")
        check.update(
            supporting_summary="The cited document confirms the reported figure and its reporting period.",
            source_locator="Results section, reported figures table.",
            source_quality=source_quality,
            freshness=freshness,
        )
    review = service._PortfolioIndependentAssessment.model_validate(data)

    result = service._audit_research(research, review, [_ISSUER_URL, _MACRO_URL])

    assert {claim.id for claim in result.claims} == {claim.id for claim in research.claims}
    assert result.evidence_audit_complete is True
    assert all(
        claim.supporting_summary == "The cited document confirms the reported figure and its reporting period."
        and claim.source_locator == "Results section, reported figures table."
        and claim.supporting_quote is None
        for claim in result.claims
    )
    assert {str(source.url) for source in result.references} == {_ISSUER_URL, _MACRO_URL}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("supporting_summary", None),
        ("supporting_summary", "   "),
        ("source_locator", None),
        ("source_locator", "   "),
        ("status", "Contradicted"),
        ("source_quality", "Unclear"),
        ("freshness", "Stale"),
        ("reference_ids", ["unknown-source"]),
    ],
)
def test_quote_free_evidence_still_requires_complete_independent_source_support(field, value):
    research = _canonical_research()
    data = _review_data(risks=[])
    data["portfolio_id"] = research.portfolio_id
    for check in data["claim_checks"]:
        check.pop("supporting_quote")
        check.update(
            supporting_summary="The document supports the specific claim and reporting date.",
            source_locator="Reported results section.",
        )
    data["claim_checks"][0][field] = value
    review = service._PortfolioIndependentAssessment.model_validate(data)

    result = service._audit_research(research, review, [_ISSUER_URL, _MACRO_URL])

    assert [claim.id for claim in result.claims] == [research.claims[1].id]
    assert {str(source.url) for source in result.references} == {_MACRO_URL}
    assert result.evidence_audit_complete is False
    assert result.data_gaps


def test_quote_free_evidence_cannot_certify_future_reporting_dates():
    research = _canonical_research()
    research.claims[0] = research.claims[0].model_copy(update={"data_as_of": _AS_OF + datetime.timedelta(days=1)})
    data = _review_data(risks=[])
    data["portfolio_id"] = research.portfolio_id
    for check in data["claim_checks"]:
        check.pop("supporting_quote")
        check.update(
            supporting_summary="The document supports the reported figure.",
            source_locator="Reported results table.",
        )
    review = service._PortfolioIndependentAssessment.model_validate(data)

    result = service._audit_research(research, review, [_ISSUER_URL, _MACRO_URL])

    assert [claim.id for claim in result.claims] == [research.claims[1].id]
    assert result.evidence_audit_complete is False
    assert result.data_gaps

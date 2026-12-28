import asyncio
import datetime
import json
import re
from unittest import mock

import pytest

from app.services import ai_helper, portfolio_verification
from app.services import msai_spotlight_portfolio as service
from app.utils import ai_reference
from tests import portfolio_service_fixtures as boundaries
from tests import portfolio_spotlight_fixtures as fixtures

_SOURCE_URL = "https://example.com/issuer-announcement"
_MACRO_URL = "https://example.com/monetary-policy"
_SOURCE_ID = ai_reference.generate_source_id(_SOURCE_URL)
_AS_OF = datetime.datetime.now(datetime.UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _plan_data() -> dict[str, object]:
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "investor_context_summary": "Growth-focused investor context.",
        "research_priorities": ["Issuer", "Macro", "Portfolio"],
        "assessment_focus": ["Assess concentration and alignment with the investor context."],
        "investor_constraints": ["Prioritize growth."],
        "data_gaps": [],
    }


def _research_data() -> dict[str, object]:
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "as_of": _AS_OF.isoformat(),
        "claims": [
            {
                "category": "Issuer",
                "text": (
                    "The issuer reported a covenant deadline within one week, a refinancing requirement "
                    "within two weeks, and a sustained earnings decline."
                ),
                "affected_tickers": ["NASDAQ:AAPL"],
                "reference_ids": [_SOURCE_URL],
                "data_as_of": _AS_OF.isoformat(),
                "supporting_quote": (
                    "The covenant deadline is within one week, refinancing is required within two weeks, "
                    "and earnings declined."
                ),
                "transmission_to_portfolio": "Issuer funding and earnings risks affect the concentrated holding.",
            },
            {
                "category": "Macro",
                "text": "The US policy rate remains unchanged.",
                "affected_tickers": ["NASDAQ:AAPL"],
                "reference_ids": [_MACRO_URL],
                "country_scope": "US",
                "data_as_of": _AS_OF.isoformat(),
                "supporting_quote": "The policy rate remains unchanged.",
                "transmission_to_portfolio": "Funding costs remain relevant to the issuer's refinancing.",
            },
        ],
        "data_gaps": [],
        "references": [
            {
                "id": url,
                "title": "Synthetic source for an offline contract test",
                "publisher": "Issuer" if url == _SOURCE_URL else "Central bank",
                "source_type": "Issuer" if url == _SOURCE_URL else "Regulatory",
                "published_at": _AS_OF.isoformat(),
                "accessed_at": None,
                "url": url,
            }
            for url in (_SOURCE_URL, _MACRO_URL)
        ],
    }


def _research_context(prompt: str) -> dict[str, object]:
    """Echo evidence supplied to the provider without assuming an identifier format."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", prompt):
        try:
            data, _ = decoder.raw_decode(prompt, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data.get("claims"), list) and isinstance(data.get("references"), list):
            return data
    raise AssertionError("The mocked AI request did not include research evidence")


def _assessment_data(risks, research) -> dict[str, object]:
    source_id = next(source["id"] for source in research["references"] if source["url"] == _SOURCE_URL)
    claim_ids = [claim["id"] for claim in research["claims"] if source_id in claim["reference_ids"]]
    return {
        "portfolio_id": boundaries.PORTFOLIO_ID,
        "as_of": _AS_OF.isoformat(),
        "overall_data_quality": "High",
        "risks": [
            {
                **risk.model_dump(mode="json"),
                "claim_ids": claim_ids,
                "impact": "Severe" if risk.level == "Critical" else "Material",
                "likelihood": "Likely",
                "horizon": {"Critical": "Immediate", "High": "NearTerm", "Medium": "LongTerm"}[risk.level],
                "urgency_rationale": risk.action,
            }
            for risk in risks
        ],
        "data_gaps": [],
    }


def _risk(**kwargs):
    risk = fixtures.risk(reference_ids=[_SOURCE_ID], **kwargs)
    return risk.model_copy(
        update={
            "risk": {
                "Critical": "The issuer's imminent covenant deadline threatens the concentrated position.",
                "High": "Near-term refinancing may impair the issuer's funding.",
                "Medium": "Sustained earnings deterioration may impair the growth objective.",
            }[risk.level],
            "action": {
                "Critical": "Reduce the position before the covenant deadline within one week.",
                "High": "Review issuer funding before refinancing is required within two weeks.",
                "Medium": (
                    "Gradually reduce issuer concentration and monitor the next earnings report."
                    if risk.requires_rebalance
                    else "Monitor the next earnings report and the portfolio's concentration."
                ),
            }[risk.level],
        }
    )


def _spotlight_ai(
    *,
    risks,
    citation_urls: tuple[str, ...] = (_SOURCE_URL,),
):
    async def respond(task_id, prompt, **kwargs):
        if task_id == "SPOTLIGHT_PORTFOLIO_PLAN":
            data = _plan_data()
        elif task_id == "SPOTLIGHT_PORTFOLIO_RESEARCH":
            data = _research_data()
        elif task_id in {
            "SPOTLIGHT_PORTFOLIO_ASSESS",
            "SPOTLIGHT_PORTFOLIO_REVIEW",
            "SPOTLIGHT_PORTFOLIO_ADJUDICATE",
        }:
            research = _research_context(prompt)
            data = _assessment_data(risks, research)
            if task_id == "SPOTLIGHT_PORTFOLIO_REVIEW":
                data["claim_checks"] = [
                    {
                        "claim_id": claim["id"],
                        "status": "Supported",
                        "source_quality": "Primary",
                        "freshness": "Current",
                        "reference_ids": claim["reference_ids"],
                        "supporting_quote": claim["supporting_quote"],
                        "reason": "The supplied source supports the claim and its reporting period.",
                    }
                    for claim in research["claims"]
                ]
        else:
            raise AssertionError(f"Unexpected AI task: {task_id}")
        response = boundaries.QueuedAI(boundaries.AIResponse(data, citation_urls=citation_urls))
        return await response(task_id, prompt, **kwargs)

    return respond


def _invoke_spotlight(
    portfolio,
    *,
    country: str,
    investor_theme: str,
    ai,
    cache: boundaries.MemoryCache | None = None,
    market=None,
):
    memory_cache = cache or boundaries.MemoryCache()
    resolver = market or boundaries.market_resolver({"NASDAQ:AAPL": 200, "NASDAQ:MSFT": 300})
    with (
        mock.patch.object(service.cache, "get", new=memory_cache.get),
        mock.patch.object(service.cache, "set", new=memory_cache.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=ai),
        mock.patch.object(
            service.portfolio_verification.services_stock,
            "resolve_symbol",
            new=resolver,
        ),
    ):
        return asyncio.run(
            service.ai_spotlight_portfolio(
                portfolio=portfolio,
                country=country,
                investor_theme=investor_theme,
            )
        )


def test_ai_spotlight_portfolio_filters_zero_positions_and_returns_ordered_risks():
    risks = [
        _risk(rank=1, level="Critical", requires_rebalance=True),
        _risk(rank=2, level="High", requires_rebalance=False),
        _risk(rank=3, level="Medium", requires_rebalance=False),
    ]
    result = _invoke_spotlight(
        [
            fixtures.request_holding("NASDAQ:MSFT", num_shares=0),
            fixtures.request_holding(num_shares=1.5),
        ],
        country="United States",
        investor_theme="  Growth focused  ",
        ai=_spotlight_ai(risks=risks),
    )

    assert result.portfolio_empty is False
    assert result.snapshot is not None
    assert result.snapshot.country == "US"
    assert result.snapshot.total_market_value == 300
    assert [holding.ticker for holding in result.snapshot.holdings] == ["NASDAQ:AAPL"]
    assert result.snapshot.holdings[0].num_shares == 1.5
    assert [risk.rank for risk in result.risks] == [1, 2, 3]
    assert [risk.level for risk in result.risks] == ["Critical", "High", "Medium"]
    assert result.rebalance_recommended == "YES"
    assert result.references[0].id == _SOURCE_ID
    assert result.references[0].is_verified is True


def test_ai_spotlight_portfolio_returns_no_risks_without_rebalance_or_sources():
    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme="Growth focused",
        ai=_spotlight_ai(risks=[]),
    )

    assert result.risks == []
    assert result.rebalance_recommended == "NO"
    assert result.references == []
    assert result.snapshot is not None


@pytest.mark.parametrize(
    "citation_urls",
    [
        pytest.param((), id="no-citations"),
        pytest.param(("https://example.com/unrelated",), id="unmatched-citation"),
    ],
)
def test_ai_spotlight_portfolio_retains_unmatched_structural_sources_as_unverified(citation_urls):
    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme="Growth focused",
        ai=_spotlight_ai(
            risks=[_risk()],
            citation_urls=citation_urls,
        ),
    )

    assert result.references
    assert result.references[0].is_verified is False
    assert result.analysis_status == "CompleteWithWarnings"
    assert result.validation_warnings


@pytest.mark.parametrize("requires_rebalance", [False, True])
def test_ai_spotlight_portfolio_rebalance_recommendation_matches_returned_actions(requires_rebalance):
    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme="Growth focused",
        ai=_spotlight_ai(risks=[_risk(level="Medium", requires_rebalance=requires_rebalance)]),
    )

    assert len(result.risks) == 1
    assert result.risks[0].requires_rebalance is requires_rebalance
    assert result.rebalance_recommended == ("YES" if requires_rebalance else "NO")


@pytest.mark.parametrize(
    ("portfolio", "country", "theme"),
    [
        ([], "US", "Growth focused"),
        ([fixtures.request_holding(num_shares=0)], "US", "Growth focused"),
        ([fixtures.request_holding()], "unknown-market", "Growth focused"),
        ([fixtures.request_holding()], "US", "   "),
    ],
)
def test_ai_spotlight_portfolio_rejects_invalid_inputs(portfolio, country, theme):
    with pytest.raises(portfolio_verification.PortfolioInputError):
        _invoke_spotlight(
            portfolio,
            country=country,
            investor_theme=theme,
            ai=boundaries.QueuedAI(),
        )


def test_ai_spotlight_portfolio_surfaces_market_verification_failure():
    market = boundaries.market_resolver(
        {"NASDAQ:AAPL": 200},
        failures={"NASDAQ:AAPL": OSError("provider unavailable")},
    )

    with pytest.raises(portfolio_verification.PortfolioVerificationError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=boundaries.QueuedAI(),
            market=market,
        )


def test_ai_spotlight_portfolio_reports_ai_provider_failure():
    async def rate_limited(*args, **kwargs):
        del args, kwargs
        raise ai_helper.LLMRateLimitError("retry budget exhausted")

    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=rate_limited,
        )


def test_ai_spotlight_portfolio_rejects_invalid_structured_ai_output():
    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=boundaries.QueuedAI(boundaries.AIResponse({"unexpected": "response"})),
        )


def test_ai_spotlight_keeps_investor_and_generated_evidence_out_of_trusted_instructions():
    investor_marker = "Investor-only-context-marker"
    plan_marker = "Generated-plan-context-marker"
    source_marker = "External-source-context-marker"
    draft_marker = "Generated-assessment-context-marker"
    plan = _plan_data()
    plan["assessment_focus"].append(plan_marker)
    research = _research_data()
    research["claims"][0]["supporting_quote"] += f" {source_marker}."
    risk = _risk()
    risk = risk.model_copy(update={"risk": f"{risk.risk} {draft_marker}."})
    scripted = _spotlight_ai(risks=[risk])
    requests = []

    async def respond(task_id, prompt, **kwargs):
        system_prompt = kwargs.get("system_prompt")
        assert isinstance(system_prompt, str) and system_prompt.strip()
        assert all(
            marker not in system_prompt for marker in (investor_marker, plan_marker, source_marker, draft_marker)
        )
        assert investor_marker in prompt
        if task_id != "SPOTLIGHT_PORTFOLIO_PLAN":
            assert plan_marker in prompt
        if task_id in {
            "SPOTLIGHT_PORTFOLIO_ASSESS",
            "SPOTLIGHT_PORTFOLIO_REVIEW",
            "SPOTLIGHT_PORTFOLIO_ADJUDICATE",
        }:
            assert source_marker in prompt
        if task_id == "SPOTLIGHT_PORTFOLIO_ADJUDICATE":
            assert draft_marker in prompt
        requests.append(task_id)
        return await scripted(task_id, prompt, **kwargs)

    with (
        mock.patch(f"{__name__}._plan_data", return_value=plan),
        mock.patch(f"{__name__}._research_data", return_value=research),
    ):
        result = _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme=investor_marker,
            ai=respond,
        )

    assert requests
    assert result.snapshot is not None


@pytest.mark.parametrize("citation_urls", [(_SOURCE_URL, _MACRO_URL), ()])
def test_ai_spotlight_uses_quote_free_provider_contracts_and_retains_supported_risks(citation_urls):
    risks = [_risk()]
    research_data = _research_data()
    for claim in research_data["claims"]:
        claim.pop("supporting_quote")
        claim["supporting_summary"] = claim["text"]
        claim["source_locator"] = "Results section." if claim["category"] == "Issuer" else "Policy decision section."

    async def respond(task_id, prompt, **kwargs):
        assert "supporting_quote" not in json.dumps(kwargs["response_json_schema"])
        if task_id == "SPOTLIGHT_PORTFOLIO_PLAN":
            data = _plan_data()
        elif task_id == "SPOTLIGHT_PORTFOLIO_RESEARCH":
            data = research_data
        else:
            research = _research_context(prompt)
            data = _assessment_data(risks, research)
            if task_id == "SPOTLIGHT_PORTFOLIO_REVIEW":
                assert all(claim["supporting_summary"] and claim["source_locator"] for claim in research["claims"])
                data["claim_checks"] = [
                    {
                        "claim_id": claim["id"],
                        "status": "Supported",
                        "source_quality": "Primary",
                        "freshness": "Current",
                        "reference_ids": claim["reference_ids"],
                        "supporting_summary": "The source independently confirms the specific finding and its date.",
                        "source_locator": claim["source_locator"],
                        "reason": "Checked the reported facts, units, date and portfolio scope against the document.",
                    }
                    for claim in research["claims"]
                ]
        queued = boundaries.QueuedAI(boundaries.AIResponse(data, citation_urls=citation_urls))
        return await queued(task_id, prompt, **kwargs)

    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme="Growth focused",
        ai=respond,
    )

    assert len(result.risks) == 1
    assert result.references[0].id == _SOURCE_ID
    assert result.references[0].is_verified is bool(citation_urls)
    assert result.overall_data_quality != "Insufficient"
    if not citation_urls:
        assert result.analysis_status == "CompleteWithWarnings"


def test_quote_free_research_does_not_consume_filtered_partial_evidence():
    async def respond(task_id, prompt, **kwargs):
        if task_id == "SPOTLIGHT_PORTFOLIO_PLAN":
            queued = boundaries.QueuedAI(boundaries.AIResponse(_plan_data()))
            return await queued(task_id, prompt, **kwargs)
        assert task_id == "SPOTLIGHT_PORTFOLIO_RESEARCH"
        return ai_helper.LLMResponse(
            is_error=True,
            completion=json.dumps(_research_data()),
            error_msg="Provider filtered the incomplete research output.",
        )

    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=respond,
        )

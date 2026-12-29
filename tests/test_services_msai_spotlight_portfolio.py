"""Cases derived from the public portfolio Spotlight contract."""

import asyncio
import datetime
import json
import re
from unittest import mock

import pytest

from app.services import ai_helper, portfolio_verification, stocks
from app.services import msai_spotlight_portfolio as service
from app.utils import ai_reference
from app.utils import cache as cache_store
from tests import portfolio_service_fixtures as boundaries
from tests import portfolio_spotlight_fixtures as fixtures

_SOURCE_URL = "https://example.com/issuer-announcement"
_MACRO_URL = "https://example.com/monetary-policy"
_SOURCE_ID = ai_reference.generate_source_id(_SOURCE_URL)
_AS_OF = datetime.datetime.now(datetime.UTC).replace(hour=0, minute=0, second=0, microsecond=0)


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
                "supporting_summary": "The disclosed deadlines and earnings trend establish the funding uncertainty.",
                "source_locator": "Funding and results update",
                "transmission_to_portfolio": "Issuer funding and earnings risks affect the concentrated holding.",
            },
            {
                "category": "Macro",
                "text": "The US policy rate remains unchanged.",
                "affected_tickers": ["NASDAQ:AAPL"],
                "reference_ids": [_MACRO_URL],
                "country_scope": "US",
                "data_as_of": _AS_OF.isoformat(),
                "supporting_summary": "The latest policy decision confirms the unchanged rate.",
                "source_locator": "Policy decision",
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
    research_data: dict[str, object] | None = None,
):
    async def respond(task_id, prompt, **kwargs):
        if task_id == "SPOTLIGHT_PORTFOLIO_RESEARCH":
            data = research_data if research_data is not None else _research_data()
        elif task_id == "SPOTLIGHT_PORTFOLIO_ASSESS":
            research = _research_context(prompt)
            data = _assessment_data(risks, research)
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
        mock.patch.object(cache_store, "get", new=memory_cache.get),
        mock.patch.object(cache_store, "set", new=memory_cache.set),
        mock.patch.object(ai_helper, "ai_exec_task", new=ai),
        mock.patch.object(stocks, "resolve_symbol", new=resolver),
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
        _risk(rank=1, level="Medium", requires_rebalance=False),
        _risk(rank=2, level="Critical", requires_rebalance=True),
        _risk(rank=3, level="High", requires_rebalance=False),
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
    assert [risk.action_timing for risk in result.risks] == [
        "AsSoonAsPossibleWithinOneWeek",
        "WithinOneToTwoWeeks",
        "Monitor",
    ]
    assert result.rebalance_recommended == "YES"
    referenced_ids = {reference_id for risk in result.risks for reference_id in risk.reference_ids}
    assert referenced_ids == {reference.id for reference in result.references}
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


@pytest.mark.parametrize("failure", ["rate-limited", "unavailable", "timeout", "filtered"])
def test_ai_spotlight_portfolio_reports_ai_provider_failure(failure):
    async def unavailable(*args, **kwargs):
        if failure == "rate-limited":
            raise ai_helper.LLMRateLimitError("retry budget exhausted")
        if failure == "unavailable":
            raise OSError("provider unavailable")
        if failure == "timeout":
            raise TimeoutError("provider request timed out")
        return ai_helper.LLMResponse(
            is_error=True,
            error_msg="The provider could not complete the request.",
            completion="",
        )

    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=unavailable,
        )


@pytest.mark.parametrize("completion", ["not-json", '{"unexpected": "response"}'])
def test_ai_spotlight_portfolio_rejects_invalid_structured_ai_output(completion):
    with pytest.raises(service.PortfolioSpotlightAIError):
        _invoke_spotlight(
            [fixtures.request_holding()],
            country="US",
            investor_theme="Growth focused",
            ai=mock.AsyncMock(return_value=ai_helper.LLMResponse(completion=completion)),
        )


@pytest.mark.parametrize("count", [1, 20, 50])
def test_ai_spotlight_portfolio_accepts_documented_sizes_with_bounded_public_results(count):
    tickers = ["NASDAQ:AAPL", *(f"NASDAQ:T{index}" for index in range(count - 1))]
    result = _invoke_spotlight(
        [fixtures.request_holding(ticker) for ticker in tickers],
        country="US",
        investor_theme="Growth focused",
        ai=_spotlight_ai(risks=[_risk()]),
        market=boundaries.market_resolver(dict.fromkeys(tickers, 200)),
    )

    assert result.snapshot is not None
    assert {holding.ticker for holding in result.snapshot.holdings} == set(tickers)
    assert len(result.risks) <= 4
    assert len(result.references) <= 6


def test_ai_spotlight_portfolio_accepts_the_documented_investor_context_limit():
    theme = "Growth goals. " + "x" * (4000 - len("Growth goals. "))
    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme=theme,
        ai=_spotlight_ai(risks=[_risk()]),
    )

    assert result.snapshot is not None
    assert result.risks


def test_ai_spotlight_portfolio_discloses_known_evidence_gaps():
    research = _research_data()
    research["data_gaps"] = ["Debt maturity detail is unavailable."]
    result = _invoke_spotlight(
        [fixtures.request_holding()],
        country="US",
        investor_theme="Growth focused",
        ai=_spotlight_ai(risks=[_risk()], research_data=research),
    )

    assert any("debt maturity" in gap.casefold() for gap in result.data_gaps)

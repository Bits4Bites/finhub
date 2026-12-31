"""Black-box cases for the approved reduced-call, hybrid-planner Review."""

import asyncio
import datetime
import functools
import json
import re
import types
from unittest import mock

import pytest

from app.models import portfolio as models_portfolio
from app.services import ai_helper, portfolio_review_sources, portfolio_verification, stocks
from app.services import msai_review_portfolio as service
from app.utils import ai_reference, cache
from tests import portfolio_review_fixtures, portfolio_service_fixtures


def _input(prompt, tag):
    return json.loads(re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", prompt, re.DOTALL).group(1))


def _issuer_url(ticker):
    return f"https://example.com/issuer/{ticker.split(':')[1]}"


class _ReviewProvider:
    def __init__(
        self, *, planner="ok", unsupported_ticker=None, unknown_option=False, independent_refusal=False, now=None
    ):
        self.planner = planner
        self.unsupported_ticker = unsupported_ticker
        self.unknown_option = unknown_option
        self.independent_refusal = independent_refusal
        self.calls = []
        self.now = now or datetime.datetime.now(datetime.UTC)

    async def __call__(self, task_id, prompt, **kwargs):
        self.calls.append(task_id)
        if task_id == "REVIEW_PORTFOLIO_VERIFY":
            evidence = _input(prompt, "research")
            documents = {document["source_id"]: document for document in evidence["documents"]}
            checks = []
            for item in evidence["evidence"]:
                supported = not (
                    item.get("category") == "Issuer" and self.unsupported_ticker in item["affected_tickers"]
                )
                checks.append(
                    {
                        "evidence_id": item["evidence_id"],
                        "status": "Supported" if supported else "Unconfirmed",
                        "source_quality": "Primary",
                        "freshness": "Current",
                        "reference_ids": item["reference_ids"] if supported else [],
                        "passage_ids": [
                            documents[source_id]["passages"][0]["id"] for source_id in item["reference_ids"]
                        ]
                        if supported
                        else [],
                        "supporting_summary": "The dated source supports the reported financial conditions."
                        if supported
                        else None,
                        "source_locator": "Reported financial conditions table" if supported else None,
                        "reason": "The supplied captured passages support the finding."
                        if supported
                        else "The supplied passages do not independently establish the finding.",
                    }
                )
            data = {
                "checks": checks,
            }
            citations = [source["url"] for source in evidence["references"]]
        else:
            context = _input(prompt, "review_input")
            portfolio_id = context.get("portfolio_id")
            citations = []
            if task_id == "REVIEW_PORTFOLIO_PLAN":
                if self.planner == "rate-limited":
                    raise ai_helper.LLMRateLimitError("offline planning quota unavailable")
                if self.planner == "timeout":
                    raise TimeoutError("offline planning deadline")
                if self.planner == "invalid":
                    return ai_helper.LLMResponse(completion="not-json")
                budget = models_portfolio.PortfolioBudget.model_validate(context["budget"])
                data = portfolio_review_fixtures.plan_data(portfolio_id=portfolio_id, budget=budget)
                if self.planner == "wrong-budget":
                    data["budget"]["amount"] = 999
            elif task_id == "REVIEW_PORTFOLIO_RESEARCH":
                data = self._research(prompt, portfolio_id)
                citations = [source["url"] for source in data["references"]]
            elif task_id in {"REVIEW_PORTFOLIO_ASSESS", "REVIEW_PORTFOLIO_INDEPENDENT", "REVIEW_PORTFOLIO_TARGET"}:
                assessment, target = self._judgment(context)
                data = (
                    {
                        "portfolio_id": portfolio_id,
                        "assessment": assessment,
                        "alternatives": [{"name": "Retain supported holdings", "target": target}],
                    }
                    if task_id == "REVIEW_PORTFOLIO_TARGET"
                    else assessment
                )
            elif task_id in {"REVIEW_PORTFOLIO_CRITIQUE", "REVIEW_PORTFOLIO_DECIDE"}:
                options = _input(prompt, "options")
                option_id = "unknown-option" if self.unknown_option else options[0]["option_id"]
                if self.independent_refusal:
                    option_id = "NO_SUPPORTED_OPTION"
                data = (
                    {
                        "portfolio_id": portfolio_id,
                        "analysis": "The existing option respects the stated constraints and funded-step limitations.",
                        "preferred_option_id": option_id,
                        "concerns": [],
                    }
                    if task_id == "REVIEW_PORTFOLIO_CRITIQUE"
                    else {
                        "portfolio_id": portfolio_id,
                        "selected_option_id": option_id,
                        "summary": "Retain the supported positions and invest only affordable whole shares.",
                        "data_gaps": [],
                    }
                )
            elif task_id == "REVIEW_PORTFOLIO_ACTION_PLAN":
                actions = _input(prompt, "calculated_actions")["actions"]
                data = {
                    "summary": "Follow the supported whole-share actions.",
                    "actions": [
                        {
                            "action_id": action["action_id"],
                            "priority": index,
                            "reasoning": "Follow the supported target.",
                        }
                        for index, action in enumerate(actions, 1)
                    ],
                }
            else:
                raise AssertionError(f"Unexpected offline Review role: {task_id}")
        return ai_helper.LLMResponse(completion=json.dumps(data), citation_urls=citations)

    def _research(self, prompt, portfolio_id):
        plan = _input(prompt, "plan")
        scopes = [plan["scope"], *plan.get("additional_scopes", [])]
        now = self.now.isoformat()
        claims = []
        sources = {}
        for scope in scopes:
            if scope["candidate_search"]:
                continue
            groups = (
                [[ticker] for ticker in scope["affected_tickers"]]
                if scope["category"] == "Issuer"
                else [scope["affected_tickers"]]
            )
            for tickers in groups:
                url = _issuer_url(tickers[0]) if scope["category"] == "Issuer" else "https://example.com/market"
                claims.append(
                    {
                        "id": None,
                        "category": scope["category"],
                        "text": f"Dated financial conditions establish the current {scope['category']} evidence.",
                        "affected_tickers": tickers,
                        "reference_ids": [url],
                        "country_scope": scope["country_scope"],
                        "sector": scope["sector"],
                        "industry": scope["industry"],
                        "data_as_of": now,
                        "supporting_summary": "The reported conditions establish the factual baseline.",
                        "source_locator": "Financial conditions and risks",
                    }
                )
                sources[url] = {
                    "id": url,
                    "title": "Dated financial evidence",
                    "publisher": "Offline Research",
                    "source_type": "Research",
                    "published_at": now,
                    "accessed_at": None,
                    "url": url,
                }
        return {
            "portfolio_id": portfolio_id,
            "claims": claims,
            "additions": [],
            "data_gaps": [],
            "references": list(sources.values()),
        }

    def _judgment(self, context):
        holdings = context["snapshot"]["holdings"]
        portfolio_id = context["portfolio_id"]
        tickers = [holding["ticker"] for holding in holdings]
        refs = {ticker: ai_reference.generate_source_id(_issuer_url(ticker)) for ticker in tickers}
        assessment = {
            "portfolio_id": portfolio_id,
            "summary": "The supported holdings remain aligned with the original investor context.",
            "strengths": [
                {
                    "title": "Established issuers",
                    "analysis": "Dated issuer evidence supports the retained positions.",
                    "affected_tickers": tickers[:2],
                    "confidence": 80,
                    "data_gaps": [],
                    "reference_ids": [refs[ticker] for ticker in tickers[:2]],
                }
            ],
            "risks": [
                {
                    "level": "Medium",
                    "risk": "Related exposures can respond to the same market conditions.",
                    "impact": "A common repricing can reduce diversification benefits.",
                    "mitigation": "Monitor the known exposures and funded-step constraints.",
                    "affected_tickers": tickers[:3],
                    "confidence": 75,
                    "data_gaps": [],
                    "reference_ids": [refs[ticker] for ticker in tickers[:3]],
                }
            ],
            "holding_reviews": [
                {
                    "ticker": ticker,
                    "role_category": "CoreGrowth",
                    "role_description": "Supported retained issuer",
                    "thesis": "Dated issuer evidence supports retaining the current position.",
                    "strengths": ["Reported financial resilience."],
                    "risks": ["Known market and operating uncertainty."],
                    "recommendation": "HOLD",
                    "exit_reason": None,
                    "confidence": 80,
                    "data_gaps": [],
                    "reference_ids": [refs[ticker]],
                }
                for ticker in tickers
            ],
            "eligible_additions": [],
            "overall_data_quality": "Medium",
            "data_gaps": [],
        }
        target = {
            "portfolio_id": portfolio_id,
            "summary": "Retain the supported portfolio while respecting the next contribution.",
            "positions": [
                {
                    "ticker": holding["ticker"],
                    "allocation": holding["current_allocation"],
                    "role_category": "CoreGrowth",
                    "role_description": "Supported retained issuer",
                    "rationale": "The issuer evidence supports the existing portfolio role.",
                    "reference_ids": [refs[holding["ticker"]]],
                }
                for holding in holdings
            ],
            "data_gaps": [],
        }
        return assessment, target


@pytest.fixture
def review_environment(monkeypatch):
    memory = portfolio_service_fixtures.MemoryCache()
    monkeypatch.setattr(cache, "get", memory.get)
    monkeypatch.setattr(cache, "set", memory.set)
    wall_time = datetime.datetime.now(datetime.UTC)

    class ReviewDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return wall_time.astimezone(tz) if tz is not None else wall_time.replace(tzinfo=None)

    monkeypatch.setattr(service, "datetime", ReviewDateTime)
    monkeypatch.setattr(portfolio_verification, "datetime", ReviewDateTime)
    monkeypatch.setattr(
        portfolio_review_sources,
        "capture_source",
        functools.partial(portfolio_review_fixtures.capture_source, as_of=wall_time),
    )

    def resolve(ticker):
        exchange, symbol = ticker.split(":")
        return stocks.ResolvedSymbol(
            symbol=symbol,
            normalized_symbol=ticker,
            exchange=exchange,
            country="US",
            currency="USD",
            quote_type="EQUITY",
            company_name=f"{symbol} Corporation",
            market_price=100,
            _provider=types.SimpleNamespace(
                info={"country": "United States", "sector": "Technology", "industry": "Software"},
                history=mock.Mock(side_effect=OSError("offline historical data unavailable")),
            ),
        )

    monkeypatch.setattr(stocks, "resolve_symbol", resolve)

    def invoke(
        *,
        planner="ok",
        unsupported_ticker=None,
        unknown_option=False,
        independent_refusal=False,
        budget=500,
        holding_count=10,
    ):
        provider = _ReviewProvider(
            planner=planner,
            unsupported_ticker=unsupported_ticker,
            unknown_option=unknown_option,
            independent_refusal=independent_refusal,
            now=wall_time,
        )
        monkeypatch.setattr(ai_helper, "ai_exec_task", provider)
        portfolio = [
            models_portfolio.PortfolioHolding(ticker=ticker, num_shares=10, market_price=100)
            for ticker in (f"NASDAQ:STOCK{index}" for index in range(holding_count))
        ]
        result = asyncio.run(
            service.ai_review_portfolio(
                portfolio,
                country="US",
                investor_theme=f"Long-term income resilience; avoid forced sales. Total budget USD {budget}.",
            )
        )
        return result, provider

    return invoke


def test_ten_holding_deep_review_uses_at_most_nine_ai_calls(review_environment):
    result, provider = review_environment()

    assert len(provider.calls) <= 9
    assert len(result.holding_reviews) == 10
    assert len(result.target_portfolio) == 10
    assert all(reference.is_verified for reference in result.references)
    ai_reference.validate_reference_registry(result.references, result)
    assert result.action_plan is not None
    assert all(action.reasoning for action in result.action_plan.actions)
    assert all(action.quantity is None or isinstance(action.quantity, int) for action in result.action_plan.actions)
    ledger = result.action_plan.cash_ledger
    assert ledger.new_money_budget + ledger.estimated_sale_proceeds == pytest.approx(
        ledger.purchase_spend + ledger.unallocated_cash
    )


@pytest.mark.parametrize("planner", ["rate-limited", "timeout", "invalid", "wrong-budget"])
def test_optional_planner_failure_preserves_context_budget_and_complete_review(review_environment, planner):
    result, provider = review_environment(planner=planner)

    assert result.investor_theme == "Long-term income resilience; avoid forced sales. Total budget USD 500."
    assert result.strategy == "LongTerm"
    assert result.budget.amount == 500
    assert result.budget.is_inferred is False
    assert len(result.holding_reviews) == 10
    assert len(provider.calls) <= 9
    ai_reference.validate_reference_registry(result.references, result)


def test_hybrid_review_retains_unconfirmed_issuer_evidence_with_explicit_limitations(review_environment):
    result, provider = review_environment(unsupported_ticker="NASDAQ:STOCK3")

    assert result.review_status == "CompleteWithWarnings"
    assert result.error is None
    assert result.overall_data_quality == "Low"
    assert len(result.holding_reviews) == 10
    affected = next(holding for holding in result.holding_reviews if holding.ticker == "NASDAQ:STOCK3")
    assert affected.recommendation in {"HOLD", "BUY_MORE"}
    assert affected.confidence <= 60
    assert "provisional" in " ".join(affected.data_gaps).lower()
    assert "provisional" in " ".join(result.validation_warnings).lower()
    assert "NASDAQ:STOCK3" in " ".join(result.data_gaps)
    assert len(provider.calls) <= 9
    ai_reference.validate_reference_registry(result.references, result)


def test_hybrid_review_rejects_an_independent_selection_outside_validated_options(review_environment):
    result, _ = review_environment(unknown_option=True)

    portfolio_review_fixtures.assert_failed_review(result)


def test_hybrid_review_does_not_force_a_target_rejected_by_independent_judgment(review_environment):
    result, _ = review_environment(independent_refusal=True)

    portfolio_review_fixtures.assert_failed_review(result)


def test_changed_contribution_reuses_checked_sources_without_reusing_the_old_budget(review_environment):
    first, first_provider = review_environment(budget=500)
    second, second_provider = review_environment(budget=700)

    assert second.budget.amount == 700
    assert second.action_plan.cash_ledger.new_money_budget == 700
    assert second.snapshot == first.snapshot
    assert len(second_provider.calls) < len(first_provider.calls)
    ai_reference.validate_reference_registry(second.references, second)


def test_fifty_holdings_remain_supported_without_one_ai_call_per_holding(review_environment):
    result, provider = review_environment(holding_count=50)

    assert len(result.holding_reviews) == 50
    assert len(result.target_portfolio) == 50
    assert len(provider.calls) < len(result.holding_reviews)
    ai_reference.validate_reference_registry(result.references, result)

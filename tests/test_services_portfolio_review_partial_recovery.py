"""Public Review cases for recovering incomplete, sourced mandatory research."""

import asyncio
import datetime
import json
import types
from unittest import mock

import pytest

from app.models import portfolio as models_portfolio
from app.services import ai_helper, stocks
from app.services import msai_review_portfolio as service
from app.utils import ai_reference, cache
from tests import portfolio_service_fixtures
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = hybrid_cases.review_environment
_TICKERS = ["ASX:ANZ", "ASX:CBA", "ASX:MQG", "ASX:NAB", "ASX:QBE"]


class _PartialResearchProvider(hybrid_cases._ReviewProvider):
    def __init__(
        self,
        *,
        missing_category,
        timeout_first,
        recovery,
        optional,
        require_classification,
        initial_complete,
    ):
        super().__init__(now=datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1))
        self.missing_category = missing_category
        self.timeout_first = timeout_first
        self.recovery = recovery
        self.optional = optional
        self.require_classification = require_classification
        self.initial_complete = initial_complete
        self.research_requests = []
        self.audited_evidence = []

    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_RESEARCH":
            plan = hybrid_cases._input(prompt, "plan")
            scopes = [plan["scope"], *plan.get("additional_scopes", [])]
            self.research_requests.append(scopes)
            if self.recovery == "initial-filtered":
                self.calls.append(task_id)
                return ai_helper.LLMResponse(is_error=True, error_msg="Offline initial request was filtered.")
            if self.timeout_first and len(self.research_requests) == 1:
                self.calls.append(task_id)
                raise TimeoutError("Offline initial issuer request timed out.")
            if any(scope["focused_recovery"] for scope in scopes):
                if self.recovery == "filtered":
                    self.calls.append(task_id)
                    return ai_helper.LLMResponse(is_error=True, error_msg="Offline request was filtered.")
                if self.recovery == "timeout":
                    self.calls.append(task_id)
                    raise TimeoutError("Offline focused research timed out.")
        if task_id == "REVIEW_PORTFOLIO_VERIFY":
            evidence = hybrid_cases._input(prompt, "research")["evidence"]
            self.audited_evidence.extend(evidence)
        response = await super().__call__(task_id, prompt, **kwargs)
        if task_id == "REVIEW_PORTFOLIO_PLAN" and self.optional:
            data = json.loads(response.completion)
            data["candidate_addition_queries"] = ["Research an optional non-held diversifier."]
            response.completion = json.dumps(data)
        if task_id == "REVIEW_PORTFOLIO_VERIFY" and self.recovery == "unconfirmed":
            unsupported = {
                item["evidence_id"]
                for item in evidence
                if item.get("category") == "Sector" and "ASX:QBE" in item["affected_tickers"]
            }
            data = json.loads(response.completion)
            for check in data["checks"]:
                if check["evidence_id"] in unsupported:
                    check["status"] = "Unconfirmed"
            response.completion = json.dumps(data)
        return response

    def _research(self, prompt, portfolio_id):
        data = super()._research(prompt, portfolio_id)
        plan = hybrid_cases._input(prompt, "plan")
        scopes = [plan["scope"], *plan.get("additional_scopes", [])]
        focused = any(scope["focused_recovery"] for scope in scopes)
        omit = (not focused and not self.initial_complete) or self.recovery == "incomplete"
        category = self.missing_category
        if self.require_classification:
            context = {holding["ticker"]: holding for holding in plan["financial_context"]["holdings"]}
            insurer = context.get("ASX:QBE", {})
            omit = insurer.get("industry") != "Insurance - Diversified" or not insurer.get("sector_weights")
            category = "Sector"
        claims = []
        omitted_categories = (category,) if isinstance(category, str) else category or ()
        for claim in data["claims"]:
            if omit and claim["category"] in omitted_categories:
                if claim["category"] == "Macro":
                    continue
                claim["affected_tickers"] = [ticker for ticker in claim["affected_tickers"] if ticker != "ASX:QBE"]
            if claim["affected_tickers"]:
                claims.append(claim)
        data["claims"] = claims
        used = {source_id for claim in claims for source_id in claim["reference_ids"]}
        data["references"] = [source for source in data["references"] if source["id"] in used]
        return data


@pytest.fixture
def partial_review(monkeypatch, review_environment):
    memory = portfolio_service_fixtures.MemoryCache()
    monkeypatch.setattr(cache, "get", memory.get)
    monkeypatch.setattr(cache, "set", memory.set)

    async def delete(key):
        await memory.set(key, None)
        return True

    monkeypatch.setattr(cache, "delete", delete)

    def resolve(ticker):
        symbol = ticker.split(":")[1]
        industry = {"MQG": "Capital Markets", "QBE": "Insurance - Diversified"}.get(symbol, "Banks - Diversified")
        return stocks.ResolvedSymbol(
            symbol=symbol,
            normalized_symbol=ticker,
            exchange="ASX",
            country="AU",
            currency="AUD",
            quote_type="EQUITY",
            company_name=f"{symbol} offline fixture",
            market_price=100,
            _provider=types.SimpleNamespace(
                info={"country": "Australia", "sector": "Financial Services", "industry": industry},
                history=mock.Mock(side_effect=OSError("Offline history is unavailable.")),
            ),
        )

    monkeypatch.setattr(stocks, "resolve_symbol", resolve)

    def invoke(
        *,
        missing_category="Sector",
        timeout_first=False,
        recovery="complete",
        optional=False,
        require_classification=False,
        initial_complete=False,
    ):
        provider = _PartialResearchProvider(
            missing_category=missing_category,
            timeout_first=timeout_first,
            recovery=recovery,
            optional=optional,
            require_classification=require_classification,
            initial_complete=initial_complete,
        )
        monkeypatch.setattr(ai_helper, "ai_exec_task", provider)
        result = asyncio.run(
            service.ai_review_portfolio(
                [models_portfolio.PortfolioHolding(ticker=ticker, num_shares=10) for ticker in _TICKERS],
                country="AU",
                investor_theme="Long-term income resilience. Total budget AUD 500.",
            )
        )
        return result, provider

    return invoke


@pytest.mark.parametrize("category", ["Issuer", "Macro", "Sector", "Industry"])
def test_incomplete_mandatory_evidence_can_be_recovered_without_restarting_valid_research(partial_review, category):
    result, provider = partial_review(missing_category=category)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert result.error is None
    assert {holding.ticker for holding in result.holding_reviews} == set(_TICKERS)
    assert result.budget.amount == 500
    assert result.budget.currency == "AUD"
    repairs = [scopes for scopes in provider.research_requests if any(scope["focused_recovery"] for scope in scopes)]
    assert len(repairs) == 1
    assert {scope["category"] for scope in repairs[0]} == {category}
    if category != "Macro":
        assert {ticker for scope in repairs[0] for ticker in scope["affected_tickers"]} == {"ASX:QBE"}
    assert any(item.get("category") == category for item in provider.audited_evidence)
    ai_reference.validate_reference_registry(result.references, result)


def test_timeout_and_missing_insurer_transmission_share_the_bounded_recovery_allowance(partial_review):
    result, provider = partial_review(timeout_first=True)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert len(result.holding_reviews) == 5
    repairs = [scopes for scopes in provider.research_requests if any(scope["focused_recovery"] for scope in scopes)]
    assert 1 <= len(repairs) <= 2
    issuer_repair = [scope for scopes in repairs for scope in scopes if scope["category"] == "Issuer"]
    assert {ticker for scope in issuer_repair for ticker in scope["affected_tickers"]} == set(_TICKERS)
    sector_repair = [scope for scopes in repairs for scope in scopes if scope["category"] == "Sector"]
    assert len(sector_repair) == 1
    assert sector_repair[0]["affected_tickers"] == ["ASX:QBE"]
    assert len(provider.calls) <= 10
    ai_reference.validate_reference_registry(result.references, result)


def test_missing_sector_and_industry_transmission_share_one_focused_request(partial_review):
    result, provider = partial_review(missing_category=("Sector", "Industry"))

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    repairs = [scopes for scopes in provider.research_requests if any(scope["focused_recovery"] for scope in scopes)]
    assert len(repairs) == 1
    assert {scope["category"] for scope in repairs[0]} == {"Sector", "Industry"}
    assert all(scope["affected_tickers"] == ["ASX:QBE"] for scope in repairs[0])


@pytest.mark.parametrize("recovery", ["incomplete", "filtered", "timeout"])
def test_missing_or_unavailable_recovery_never_becomes_a_usable_review(partial_review, recovery):
    result, provider = partial_review(recovery=recovery)

    assert result.review_status == "Failed"
    assert result.overall_data_quality == "Insufficient"
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.references
    assert result.action_plan is None
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls
    assert sum(any(scope["focused_recovery"] for scope in scopes) for scopes in provider.research_requests) == 1


def test_unconfirmed_recovery_produces_warnings_without_repeating_the_assignment(partial_review):
    result, provider = partial_review(recovery="unconfirmed")

    assert result.review_status == "CompleteWithWarnings"
    assert result.error is None
    assert result.overall_data_quality == "Low"
    assert {holding.ticker for holding in result.holding_reviews} == set(_TICKERS)
    insurer = next(holding for holding in result.holding_reviews if holding.ticker == "ASX:QBE")
    assert insurer.confidence <= 60
    assert "provisional" in " ".join(insurer.data_gaps).lower()
    assert "provisional" in " ".join(result.validation_warnings).lower()
    assert "ASX:QBE" in " ".join(result.data_gaps)
    assert "REVIEW_PORTFOLIO_TARGET" in provider.calls
    assert "REVIEW_PORTFOLIO_DECIDE" in provider.calls
    assert sum(any(scope["focused_recovery"] for scope in scopes) for scopes in provider.research_requests) == 1
    ai_reference.validate_reference_registry(result.references, result)


def test_an_initially_filtered_request_is_not_reissued_as_coverage_recovery(partial_review):
    result, provider = partial_review(recovery="initial-filtered")

    assert result.review_status == "Failed"
    assert len(provider.research_requests) == 1
    assert not any(scope["focused_recovery"] for scopes in provider.research_requests for scope in scopes)


def test_mixed_financial_businesses_receive_sufficient_classification_without_extra_research(partial_review):
    result, provider = partial_review(missing_category=None, require_classification=True)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert len(result.holding_reviews) == 5
    assert not any(scope["focused_recovery"] for scopes in provider.research_requests for scope in scopes)


def test_missing_mandatory_transmission_is_recovered_before_optional_candidate_work(partial_review):
    result, provider = partial_review(optional=True)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    repairs = [
        index
        for index, scopes in enumerate(provider.research_requests)
        if any(scope["focused_recovery"] for scope in scopes)
    ]
    candidates = [
        index
        for index, scopes in enumerate(provider.research_requests)
        if any(scope["candidate_search"] for scope in scopes)
    ]
    assert repairs and candidates
    assert max(repairs) < min(candidates)


def test_incomplete_stage_results_do_not_prevent_a_later_supported_review(partial_review):
    failed, _ = partial_review(recovery="incomplete")
    recovered, _ = partial_review(initial_complete=True)

    assert failed.review_status == "Failed"
    assert recovered.review_status in {"Complete", "CompleteWithWarnings"}
    assert recovered.error is None
    assert len(recovered.holding_reviews) == 5

"""Public Review acceptance cases for the approved captured-evidence pipeline.

Research can remain provisional with explicit warnings when captured source
support is inconclusive or safely unavailable. Genuinely rejected evidence is
replaced within one bounded allowance without restarting supported work.
"""

import asyncio
import copy
import datetime
import json
import types
from unittest import mock

import pytest

from app.models import portfolio as models_portfolio
from app.services import ai_helper, portfolio_review_sources, stocks
from app.services import msai_review_portfolio as service
from app.utils import ai_reference, cache
from tests import portfolio_service_fixtures
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = hybrid_cases.review_environment
_TICKERS = ["ASX:BANK", "ASX:CAPITAL", "ASX:INSURER"]


class _CapturedEvidenceProvider(hybrid_cases._ReviewProvider):
    def __init__(self, *, failure=None, persistent=False, optional=False, attributed=True, verbose=False):
        super().__init__(now=datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1))
        self.failure = failure
        self.persistent = persistent
        self.optional = optional
        self.attributed = attributed
        self.verbose = verbose
        self.requests = []
        self.audit_inputs = []
        self.audited_ids = []

    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_RESEARCH":
            plan = hybrid_cases._input(prompt, "plan")
            self.requests.append([plan["scope"], *plan.get("additional_scopes", [])])
            if self.failure == "research-filtered":
                self.calls.append(task_id)
                return ai_helper.LLMResponse(is_error=True, error_msg="Offline content was filtered.")
        if task_id != "REVIEW_PORTFOLIO_VERIFY":
            response = await super().__call__(task_id, prompt, **kwargs)
            if task_id == "REVIEW_PORTFOLIO_RESEARCH" and not self.attributed:
                response.citation_urls = []
            if task_id == "REVIEW_PORTFOLIO_PLAN" and self.optional:
                data = json.loads(response.completion)
                data["candidate_addition_queries"] = ["Find one supported optional diversifier."]
                response.completion = json.dumps(data)
            return response
        self.calls.append(task_id)
        if self.failure == "audit-filtered":
            return ai_helper.LLMResponse(is_error=True, error_msg="Offline content was filtered.")
        assert kwargs["allow_web_search"] is False
        data = hybrid_cases._input(prompt, "research")
        self.audit_inputs.append(data)
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 48_000
        documents = {document["source_id"]: document for document in data["documents"]}
        assert all(document["content_id"] and document["passages"] for document in documents.values())
        checks = []
        for item in data["evidence"]:
            self.audited_ids.append(item["evidence_id"])
            references = [source_id for source_id in item["reference_ids"] if source_id in documents]
            assert references
            check = {
                "evidence_id": item["evidence_id"],
                "status": "Supported",
                "source_quality": "Primary",
                "freshness": "Current",
                "reference_ids": references,
                "passage_ids": [documents[source_id]["passages"][0]["id"] for source_id in references],
                "supporting_summary": "The captured dated source establishes the assigned financial conditions.",
                "source_locator": "Dated financial results and exposures",
                "reason": "The supplied captured passages support the assigned fact.",
            }
            if self.verbose and any(
                not any("Material business drivers" in passage["text"] for passage in documents[source_id]["passages"])
                for source_id in references
            ):
                check["status"] = "Unconfirmed"
                check["reason"] = "The available context omits the material supporting section."
            rejected_tickers = {"ASX:CAPITAL", "ASX:INSURER"} if self.failure == "sector" else {"ASX:INSURER"}
            needs_replacement = (
                item.get("category") == "Sector"
                and bool(rejected_tickers & set(item["affected_tickers"]))
                and ("Replacement" not in item["text"] or self.persistent)
            )
            if needs_replacement:
                if self.failure == "missing-check":
                    continue
                if self.failure == "unknown-passage":
                    check["passage_ids"] = ["not-an-assigned-passage"]
                elif self.failure == "wrong-source-passage":
                    other = next(
                        (document for source_id, document in documents.items() if source_id not in references), None
                    )
                    check["passage_ids"] = (
                        [other["passages"][0]["id"]] if other is not None else ["not-an-assigned-passage"]
                    )
                elif self.failure in {"sector", "unsupported"}:
                    check["status"] = "Unconfirmed"
                    check["reason"] = "The source does not establish this business model's transmission."
                if self.failure == "duplicate-check":
                    checks.append(copy.deepcopy(check))
            checks.append(check)
        return ai_helper.LLMResponse(completion=json.dumps({"checks": checks}))

    def _research(self, prompt, portfolio_id):
        data = super()._research(prompt, portfolio_id)
        plan = hybrid_cases._input(prompt, "plan")
        scopes = [plan["scope"], *plan.get("additional_scopes", [])]
        focused = any(scope["focused_recovery"] for scope in scopes)
        claims = []
        for claim in data["claims"]:
            groups = (
                [[ticker] for ticker in claim["affected_tickers"]]
                if claim["category"] == "Sector"
                else [claim["affected_tickers"]]
            )
            for tickers in groups:
                copy_claim = copy.deepcopy(claim)
                copy_claim["affected_tickers"] = tickers
                copy_claim["text"] = (
                    f"{'Replacement' if focused else 'Provisional'} {claim['category']} financial conditions "
                    f"and actual transmission for {', '.join(tickers)}."
                )
                if self.verbose:
                    copy_claim["text"] = (copy_claim["text"] + " Additional public background and context." * 100)[
                        :3800
                    ]
                    copy_claim["source_locator"] = "Material business drivers"
                claims.append(copy_claim)
        data["claims"] = claims
        return data


@pytest.fixture
def grounded_review(monkeypatch, review_environment):
    memory = portfolio_service_fixtures.MemoryCache()
    monkeypatch.setattr(cache, "get", memory.get)
    monkeypatch.setattr(cache, "set", memory.set)

    async def delete(key):
        await memory.set(key, None)
        return True

    monkeypatch.setattr(cache, "delete", delete)

    def resolve(ticker):
        symbol = ticker.split(":")[1]
        return stocks.ResolvedSymbol(
            symbol=symbol,
            normalized_symbol=ticker,
            exchange="ASX",
            country="AU",
            currency="AUD",
            quote_type="EQUITY",
            company_name=f"{symbol} offline issuer",
            market_price=100,
            _provider=types.SimpleNamespace(
                info={
                    "country": "Australia",
                    "sector": "Financial Services",
                    "industry": {
                        "BANK": "Banks - Diversified",
                        "CAPITAL": "Capital Markets",
                        "INSURER": "Insurance - Diversified",
                    }[symbol],
                },
                history=mock.Mock(side_effect=OSError("Offline histories unavailable.")),
            ),
        )

    monkeypatch.setattr(stocks, "resolve_symbol", resolve)
    reporting_date = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=1)

    def invoke(
        *,
        failure=None,
        persistent=False,
        unavailable=False,
        optional=False,
        cancel_capture=False,
        budget=500,
        document_version="v1",
        attributed=True,
        verbose=False,
    ):
        provider = _CapturedEvidenceProvider(
            failure=failure, persistent=persistent, optional=optional, attributed=attributed, verbose=verbose
        )
        provider.now = reporting_date
        captures = []

        async def capture(url):
            captures.append(url)
            if cancel_capture:
                raise asyncio.CancelledError
            if unavailable:
                return portfolio_review_sources.SourceCapture(document=None, reason="HTTPError")
            normalized = ai_reference.normalize_url(url)
            supporting_text = (
                "Bank capital and credit conditions, capital-markets earnings and insurance underwriting "
                "support different financial-services transmission mechanisms.\n"
                "Country growth, inflation and monetary-policy conditions affect each issuer differently."
            )
            if verbose:
                supporting_text = (
                    ("Unrelated archive navigation and general organizational background. " * 12 + "\n") * 15
                    + "Material business drivers: "
                    + supporting_text.replace("\n", " ")
                    + " Reported material caveats and limitations are retained." * 8
                )
            return portfolio_review_sources.SourceCapture(
                document=portfolio_review_sources.SourceDocument(
                    source_id=ai_reference.generate_source_id(url),
                    url=normalized,
                    final_url=normalized,
                    accessed_at=provider.now,
                    content_id=f"captured-{document_version}-{ai_reference.generate_source_id(url)}",
                    text=(
                        f"Financial results as of {provider.now.date().isoformat()}.\n"
                        f"{supporting_text}"
                        f"\nDocument version {document_version}."
                    ),
                )
            )

        monkeypatch.setattr(portfolio_review_sources, "capture_source", capture)
        monkeypatch.setattr(ai_helper, "ai_exec_task", provider)
        result = asyncio.run(
            service.ai_review_portfolio(
                [models_portfolio.PortfolioHolding(ticker=ticker, num_shares=10) for ticker in _TICKERS],
                country="AU",
                investor_theme=f"Long-term income resilience. Total budget AUD {budget}.",
            )
        )
        return result, provider, captures

    return invoke


def test_unconfirmed_business_transmission_is_retained_without_restarting_supported_evidence(grounded_review):
    result, provider, captures = grounded_review(failure="sector", optional=True)

    assert result.review_status == "CompleteWithWarnings"
    assert result.error is None
    assert result.overall_data_quality == "Low"
    assert {holding.ticker for holding in result.holding_reviews} == set(_TICKERS)
    assert result.budget.amount == 500
    repairs = [scopes for scopes in provider.requests if any(scope["focused_recovery"] for scope in scopes)]
    assert not repairs
    for holding in result.holding_reviews:
        if holding.ticker in {"ASX:CAPITAL", "ASX:INSURER"}:
            assert holding.confidence <= 60
            assert "provisional" in " ".join(holding.data_gaps).lower()
    assert "provisional" in " ".join(result.validation_warnings).lower()
    assert "sector" in " ".join(result.data_gaps).lower()
    assert len(captures) == len(set(captures))
    initial_issuer_ids = {
        item["evidence_id"]
        for audit in provider.audit_inputs
        for item in audit["evidence"]
        if item.get("category") == "Issuer"
    }
    assert initial_issuer_ids
    assert all(provider.audited_ids.count(evidence_id) == 1 for evidence_id in initial_issuer_ids)
    assert any(scope["candidate_search"] for scopes in provider.requests for scope in scopes)
    assert provider.calls.index("REVIEW_PORTFOLIO_VERIFY") < max(
        index for index, task_id in enumerate(provider.calls) if task_id == "REVIEW_PORTFOLIO_RESEARCH"
    )
    ai_reference.validate_reference_registry(result.references, result)


@pytest.mark.parametrize("failure", ["missing-check", "duplicate-check", "unknown-passage", "wrong-source-passage"])
def test_invalid_or_missing_audit_support_cannot_satisfy_coverage_but_can_be_replaced(grounded_review, failure):
    result, provider, _ = grounded_review(failure=failure)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    repairs = [scopes for scopes in provider.requests if any(scope["focused_recovery"] for scope in scopes)]
    assert len(repairs) == 1
    assert all(scope["category"] == "Sector" for scope in repairs[0])
    assert {ticker for scope in repairs[0] for ticker in scope["affected_tickers"]} == {"ASX:INSURER"}


def test_rejected_replacement_stops_with_no_unsupported_recommendations(grounded_review, caplog):
    result, provider, _ = grounded_review(failure="unknown-passage", persistent=True)

    assert result.review_status == "Failed"
    assert result.overall_data_quality == "Insufficient"
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.references
    assert result.action_plan is None
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls
    assert sum(any(scope["focused_recovery"] for scope in scopes) for scopes in provider.requests) == 1
    assert "UnknownPassage" in caplog.text
    assert "ASX:INSURER" in caplog.text


def test_safely_unavailable_sources_produce_a_qualified_review_without_factual_verification(grounded_review, caplog):
    result, provider, captures = grounded_review(unavailable=True)

    assert result.review_status == "CompleteWithWarnings"
    assert result.error is None
    assert result.overall_data_quality == "Low"
    assert len(result.holding_reviews) == len(_TICKERS)
    assert result.references
    assert result.validation_warnings
    assert result.data_gaps
    assert all(holding.confidence <= 60 for holding in result.holding_reviews)
    assert "REVIEW_PORTFOLIO_VERIFY" not in provider.calls
    assert "REVIEW_PORTFOLIO_TARGET" in provider.calls
    assert "REVIEW_PORTFOLIO_DECIDE" in provider.calls
    assert len(captures) == len(set(captures))
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)
    assert "SourceUnavailable" in caplog.text
    ai_reference.validate_reference_registry(result.references, result)


@pytest.mark.parametrize("failure", ["research-filtered", "audit-filtered"])
def test_filtered_evidence_requests_are_not_reissued_to_force_a_result(grounded_review, failure):
    result, provider, _ = grounded_review(failure=failure)

    assert result.review_status == "Failed"
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls


def test_capture_cancellation_propagates_instead_of_returning_financial_advice(grounded_review):
    with pytest.raises(asyncio.CancelledError):
        grounded_review(cancel_capture=True)


def test_complete_captured_coverage_proceeds_without_recovery_or_a_second_browse(grounded_review):
    result, provider, captures = grounded_review()

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)
    assert provider.audit_inputs
    assert len(captures) == len(set(captures))
    assert all(reference.accessed_at == provider.now for reference in result.references)
    assert result.action_plan is not None
    assert all(action.quantity is None or isinstance(action.quantity, int) for action in result.action_plan.actions)
    ai_reference.validate_reference_registry(result.references, result)


def test_source_checks_reuse_identical_capture_but_not_a_changed_document_version(grounded_review):
    first, first_provider, _ = grounded_review(budget=500)
    same_content, same_provider, _ = grounded_review(budget=600)
    changed_content, changed_provider, _ = grounded_review(budget=700, document_version="v2")

    assert all(result.review_status != "Failed" for result in (first, same_content, changed_content))
    assert "REVIEW_PORTFOLIO_VERIFY" in first_provider.calls
    assert "REVIEW_PORTFOLIO_VERIFY" not in same_provider.calls
    assert "REVIEW_PORTFOLIO_VERIFY" in changed_provider.calls


def test_a_malformed_source_passage_check_does_not_poison_a_later_supported_attempt(grounded_review):
    failed, _, _ = grounded_review(failure="wrong-source-passage", persistent=True)
    recovered, provider, _ = grounded_review()

    assert failed.review_status == "Failed"
    assert recovered.review_status in {"Complete", "CompleteWithWarnings"}
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)


def test_captured_factual_support_does_not_invent_missing_provider_attribution(grounded_review):
    result, _, _ = grounded_review(attributed=False)

    assert result.review_status == "CompleteWithWarnings"
    assert result.references
    assert all(reference.is_verified is False for reference in result.references)
    assert len(result.holding_reviews) == len(_TICKERS)


def test_large_proposals_do_not_squeeze_required_source_support_out_of_the_check(grounded_review):
    result, provider, _ = grounded_review(verbose=True)

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)
    assert provider.audit_inputs
    assert all(
        any("Material business drivers" in passage["text"] for passage in document["passages"])
        for request in provider.audit_inputs
        for document in request["documents"]
    )

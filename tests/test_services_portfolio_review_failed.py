"""Public-contract cases for unavailable Review results and their API payloads."""

import asyncio
import datetime
from unittest import mock

import pydantic
import pytest
from fastapi import testclient

from app import config, main
from app.models import ai as models_ai
from app.models import ai_portfolio_review as models_review
from app.routers import async_task as router_async_task
from app.services import ai_helper, portfolio_verification
from app.services import msai_review_portfolio as service
from app.utils import cache
from tests import portfolio_review_fixtures, portfolio_service_fixtures
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = hybrid_cases.review_environment


@pytest.fixture
def failed_review():
    return models_review.PortfolioReviewFailure(
        as_of=datetime.datetime.now(datetime.UTC),
        error=models_ai.AnalysisError(
            code="AnalysisUnavailable",
            message="No complete supported review is available. Please retry later.",
        ),
        rebalance_requested=True,
    )


def test_failed_review_round_trips_without_unknown_metadata_or_advice(failed_review):
    payload = failed_review.model_dump(mode="json", exclude_none=True)
    result = models_review.PortfolioReview.model_validate(payload)

    assert result.review_status == "Failed"
    assert result.overall_data_quality == "Insufficient"
    assert result.error == failed_review.error
    assert result.snapshot is None
    assert result.budget is None
    assert result.target_turnover is None
    assert result.rebalance_recommended is None
    assert not result.strengths
    assert not result.risks
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.references
    assert payload["action_plan"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"error": None},
        {"overall_data_quality": "High"},
        {"summary": "The portfolio looks healthy."},
        {"target_turnover": 0},
        {"rebalance_recommended": "NO"},
    ],
)
def test_failed_review_cannot_imply_a_usable_assessment(failed_review, change):
    payload = failed_review.model_dump()
    payload.update(change)

    with pytest.raises(pydantic.ValidationError):
        models_review.PortfolioReview.model_validate(payload)


@pytest.mark.parametrize("field", ["strengths", "references"])
def test_failed_review_cannot_return_partial_findings_or_sources(failed_review, field):
    payload = failed_review.model_dump()
    payload[field] = getattr(portfolio_review_fixtures.review(), field)

    with pytest.raises(pydantic.ValidationError):
        models_review.PortfolioReview.model_validate(payload)


@pytest.mark.parametrize("field", ["snapshot", "target_turnover", "strengths", "error"])
def test_usable_review_keeps_its_required_data_and_cannot_contain_an_error(field, failed_review):
    payload = portfolio_review_fixtures.review().model_dump()
    payload[field] = failed_review.error if field == "error" else [] if field == "strengths" else None

    with pytest.raises(pydantic.ValidationError):
        models_review.PortfolioReview.model_validate(payload)


@pytest.mark.parametrize(
    "scenario",
    [
        {"unknown_option": True},
        {"independent_refusal": True},
    ],
)
def test_unsupported_review_returns_failure_without_guessing_advice(review_environment, scenario):
    result, _ = review_environment(**scenario)

    assert isinstance(result, models_review.PortfolioReview)
    assert result.review_status == "Failed"
    assert result.error.code == "AnalysisUnavailable"
    assert result.overall_data_quality == "Insufficient"
    assert result.country == "US"
    assert result.strategy == "LongTerm"
    assert "Total budget USD 500" in result.investor_theme
    assert len(result.snapshot.holdings) == 10
    assert result.budget.amount == 500
    assert not result.strengths
    assert not result.risks
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.references
    assert result.action_plan is None
    assert result.target_turnover is None
    assert result.rebalance_recommended is None


def test_unconfirmed_review_retains_request_metadata_and_returns_warnings_not_an_error(review_environment):
    result, _ = review_environment(unsupported_ticker="NASDAQ:STOCK3")

    assert result.review_status == "CompleteWithWarnings"
    assert result.error is None
    assert result.overall_data_quality == "Low"
    assert result.country == "US"
    assert result.strategy == "LongTerm"
    assert "Total budget USD 500" in result.investor_theme
    assert len(result.snapshot.holdings) == 10
    assert len(result.holding_reviews) == 10
    assert len(result.target_portfolio) == 10
    assert result.budget.amount == 500
    assert result.references
    assert result.action_plan is not None
    assert result.validation_warnings
    affected = next(holding for holding in result.holding_reviews if holding.ticker == "NASDAQ:STOCK3")
    assert affected.confidence <= 60
    assert "provisional" in " ".join(affected.data_gaps).lower()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TimeoutError("private-timeout-detail"), "Timeout"),
        (
            portfolio_verification.PortfolioVerificationError("private-verification-detail"),
            "VerificationUnavailable",
        ),
        (RuntimeError("private-internal-detail"), "AnalysisUnavailable"),
    ],
)
def test_failure_before_verification_retains_inputs_not_fabricated_financials(monkeypatch, caplog, error, code):
    monkeypatch.setattr(portfolio_verification, "verify_portfolio", mock.AsyncMock(side_effect=error))
    result = asyncio.run(
        service.ai_review_portfolio(
            portfolio_review_fixtures.holdings(),
            country=" us ",
            investor_theme=" Long-term growth. Total budget USD 500. ",
            rebalance_plan=True,
        )
    )

    assert result.review_status == "Failed"
    assert result.error.code == code
    assert str(error) not in result.error.message
    assert str(error) in caplog.text
    assert result.country == "US"
    assert result.investor_theme == "Long-term growth. Total budget USD 500."
    assert result.rebalance_requested is True
    assert result.snapshot is None
    assert result.budget is None
    assert result.target_turnover is None
    assert result.action_plan is None


def test_exhausted_rate_limiting_returns_a_safe_failed_review(monkeypatch, review_environment):
    class RateLimitedProvider(hybrid_cases._ReviewProvider):
        async def __call__(self, task_id, prompt, **kwargs):
            raise ai_helper.LLMRateLimitError("private-provider-quota-detail")

    monkeypatch.setattr(hybrid_cases, "_ReviewProvider", RateLimitedProvider)
    result, _ = review_environment()

    assert result.review_status == "Failed"
    assert result.error.code == "RateLimited"
    assert "private-provider-quota-detail" not in result.error.message
    assert result.snapshot is not None
    assert not result.target_portfolio
    assert result.action_plan is None


def test_a_failed_analysis_does_not_prevent_a_later_success_for_the_same_request(monkeypatch, review_environment):
    class RecoveringProvider(hybrid_cases._ReviewProvider):
        unavailable = True

        async def __call__(self, task_id, prompt, **kwargs):
            if self.unavailable:
                raise OSError("offline service unavailable")
            return await super().__call__(task_id, prompt, **kwargs)

    monkeypatch.setattr(hybrid_cases, "_ReviewProvider", RecoveringProvider)
    failed, _ = review_environment()
    RecoveringProvider.unavailable = False
    recovered, _ = review_environment()

    assert failed.review_status == "Failed"
    assert recovered.review_status in {"Complete", "CompleteWithWarnings"}
    assert recovered.error is None
    assert len(recovered.holding_reviews) == 10


@pytest.mark.parametrize(
    ("country", "theme"),
    [(None, "Long-term growth."), ("US", None), ("US", "x" * 4001)],
)
def test_invalid_request_inputs_still_raise_instead_of_becoming_failed_results(country, theme):
    with pytest.raises(portfolio_verification.PortfolioInputError):
        asyncio.run(
            service.ai_review_portfolio(
                portfolio_review_fixtures.holdings(),
                country=country,
                investor_theme=theme,
            )
        )


def test_caller_cancellation_is_not_converted_to_a_failed_analysis(monkeypatch):
    monkeypatch.setattr(
        portfolio_verification,
        "verify_portfolio",
        mock.AsyncMock(side_effect=asyncio.CancelledError),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            service.ai_review_portfolio(
                portfolio_review_fixtures.holdings(),
                country="US",
                investor_theme="Long-term growth.",
            )
        )


@pytest.fixture
def failure_api(monkeypatch, failed_review):
    memory = portfolio_service_fixtures.MemoryCache()
    monkeypatch.setattr(cache, "get", memory.get)
    monkeypatch.setattr(cache, "set", memory.set)
    monkeypatch.setattr(router_async_task, "task_store", router_async_task.CacheTaskStore())
    monkeypatch.setattr(config.settings_finhub_proxy, "proxy_mode", "None")
    monkeypatch.setattr(config.settings_finhub_proxy, "url_ai_task_node", "")
    monkeypatch.setattr(service, "ai_review_portfolio", mock.AsyncMock(return_value=failed_review))
    client = testclient.TestClient(main.app)
    yield client
    client.close()


@pytest.fixture
def review_request():
    return {
        "country": "US",
        "investor_theme": "Long-term growth. Total budget USD 500.",
        "current_allocation": [holding.model_dump(mode="json") for holding in portfolio_review_fixtures.holdings()],
        "rebalance_plan": True,
    }


def test_synchronous_failed_review_preserves_the_error_http_status_and_typed_payload(failure_api, review_request):
    response = failure_api.post("/ai/analyze_portfolio", json=review_request)
    body = response.json()

    assert response.status_code == 502
    assert body["status"] == 502
    assert body["data"]["result_type"] == "PortfolioReview"
    assert body["data"]["review_status"] == "Failed"
    assert body["message"] == body["data"]["error"]["message"]
    assert body["data"]["action_plan"] is None
    assert body["data"].get("snapshot") is None
    assert body["data"].get("target_turnover") is None
    assert models_review.PortfolioReview.model_validate(body["data"]).error.code == "AnalysisUnavailable"


def test_async_failed_review_is_pollable_and_retained_as_failed_not_completed(failure_api, review_request):
    started = failure_api.post("/ai/start_analyze_portfolio_async", json=review_request)
    assert started.status_code == 202
    task_id = started.json()["extra"]["task_id"]

    first = failure_api.post("/ai/poll_analyze_portfolio_async", params={"task_id": task_id})
    repeated = failure_api.post("/ai/poll_analyze_portfolio_async", params={"task_id": task_id})
    reused = failure_api.post("/ai/start_analyze_portfolio_async", json=review_request)

    assert first.status_code == repeated.status_code == reused.status_code == 502
    body = first.json()
    assert body["status"] == 502
    assert body["extra"] == {"task_id": task_id, "state": "FAILED"}
    assert body["data"]["review_status"] == "Failed"
    assert body["data"]["error"]["code"] == "AnalysisUnavailable"
    assert body["data"]["action_plan"] is None
    assert repeated.json() == reused.json() == body

"""Public-boundary cases for temporary source failures and complete Review coverage."""

import json

import pytest

from app.services import ai_helper
from app.utils import ai_reference
from tests import portfolio_review_fixtures
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = hybrid_cases.review_environment


class _FailingResearchProvider(hybrid_cases._ReviewProvider):
    instances = []
    failure_count = 1
    failure_type = TimeoutError
    persistent = False
    blocked = False

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.research_attempts = 0
        self.instances.append(self)

    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_RESEARCH":
            self.research_attempts += 1
            if self.blocked or self.persistent or self.research_attempts <= self.failure_count:
                self.calls.append(task_id)
                if self.blocked:
                    return ai_helper.LLMResponse(is_error=True, error_msg="Offline source request was filtered.")
                raise self.failure_type("Offline source request was temporarily unavailable.")
        return await super().__call__(task_id, prompt, **kwargs)


class _BudgetLimitedResearchProvider(_FailingResearchProvider):
    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_RESEARCH" and self.research_attempts >= 4:
            self.research_attempts += 1
            self.calls.append(task_id)
            raise ai_helper.LLMRateLimitError("Offline research quota was exhausted.")
        response = await super().__call__(task_id, prompt, **kwargs)
        if task_id == "REVIEW_PORTFOLIO_PLAN":
            plan = json.loads(response.completion)
            plan["candidate_addition_queries"] = ["Investigate a supported diversifier if needed."]
            return ai_helper.LLMResponse(completion=json.dumps(plan))
        return response


@pytest.fixture
def failing_provider(monkeypatch, review_environment):
    monkeypatch.setattr(_FailingResearchProvider, "instances", [])
    monkeypatch.setattr(hybrid_cases, "_ReviewProvider", _FailingResearchProvider)
    return _FailingResearchProvider


@pytest.mark.parametrize("failure_type", [TimeoutError, ai_helper.LLMRateLimitError])
def test_temporary_issuer_failure_can_still_produce_a_complete_supported_review(
    review_environment, failing_provider, monkeypatch, failure_type
):
    monkeypatch.setattr(failing_provider, "failure_type", failure_type)

    result, provider = review_environment()

    assert len(result.holding_reviews) == 10
    assert {holding.ticker for holding in result.holding_reviews} == {
        holding.ticker for holding in result.snapshot.holdings
    }
    assert result.budget.amount == 500
    assert len(provider.calls) <= 10
    ai_reference.validate_reference_registry(result.references, result)


def test_two_temporary_failures_do_not_create_per_holding_retry_fan_out(
    review_environment, failing_provider, monkeypatch
):
    monkeypatch.setattr(failing_provider, "failure_count", 2)

    result, provider = review_environment()

    assert len(result.holding_reviews) == 10
    assert len(result.target_portfolio) == 10
    assert len(provider.calls) <= 10
    ai_reference.validate_reference_registry(result.references, result)


def test_scarce_research_quota_preserves_current_holding_coverage_before_optional_candidates(
    review_environment, failing_provider, monkeypatch
):
    monkeypatch.setattr(hybrid_cases, "_ReviewProvider", _BudgetLimitedResearchProvider)

    result, provider = review_environment()

    assert len(result.holding_reviews) == 10
    assert result.budget.amount == 500
    assert len(provider.calls) <= 10
    ai_reference.validate_reference_registry(result.references, result)


def test_persistent_temporary_source_failure_stops_with_bounded_calls(
    review_environment, failing_provider, monkeypatch
):
    monkeypatch.setattr(failing_provider, "persistent", True)

    result, provider = review_environment()

    portfolio_review_fixtures.assert_failed_review(result, code="Timeout")
    assert len(provider.calls) <= 7
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls


def test_filtered_source_requests_are_not_reissued_to_force_coverage(review_environment, failing_provider, monkeypatch):
    monkeypatch.setattr(failing_provider, "blocked", True)

    result, provider = review_environment()

    portfolio_review_fixtures.assert_failed_review(result)
    assert len(provider.calls) <= 4
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls

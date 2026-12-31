"""Black-box acceptance cases for warning-first Portfolio Review evidence.

Unconfirmed findings and safe-source access failures remain provisional, not
verified facts. Usable reviews expose those limitations, Low data quality and
confidence no higher than 60. Provisional evidence alone cannot authorize an
EXIT or introduction. Contradictions and invalid source identities stay strict.
"""

import copy
import dataclasses
import functools
import json

import pytest

from app.services import portfolio_review_sources, stocks
from app.utils import ai_reference
from tests import test_services_portfolio_review_grounded as grounded_cases
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = grounded_cases.review_environment
grounded_review = grounded_cases.grounded_review
_ADDITION = "ASX:DIVERSIFIER"
_ADDITION_URL = "https://example.com/diversifier"
_CONTRADICTED_URL = "https://example.com/contradicted"


class _WarningProvider(grounded_cases._CapturedEvidenceProvider):
    def __init__(
        self,
        *,
        monkeypatch,
        verdict,
        capture_reason,
        invalid_links,
        exit_intent,
        candidate_verdict,
        contradicted_supplement,
        supported_issuers,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.monkeypatch = monkeypatch
        self.verdict = verdict
        self.capture_reason = capture_reason
        self.invalid_links = invalid_links
        self.exit_intent = exit_intent
        self.candidate_verdict = candidate_verdict
        self.contradicted_supplement = contradicted_supplement
        self.supported_issuers = supported_issuers
        self.target_research = None

    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_PLAN":
            if self.capture_reason:

                async def unavailable(url):
                    return portfolio_review_sources.SourceCapture(document=None, reason=self.capture_reason)

                self.monkeypatch.setattr(portfolio_review_sources, "capture_source", unavailable)
            if self.candidate_verdict:
                original_resolve = stocks.resolve_symbol

                def resolve(ticker):
                    if ticker == _ADDITION:
                        return dataclasses.replace(
                            original_resolve("ASX:BANK"),
                            symbol="DIVERSIFIER",
                            normalized_symbol=_ADDITION,
                            company_name="Offline diversifier",
                        )
                    return original_resolve(ticker)

                self.monkeypatch.setattr(stocks, "resolve_symbol", resolve)
        response = await super().__call__(task_id, prompt, **kwargs)
        if task_id == "REVIEW_PORTFOLIO_VERIFY":
            data = json.loads(response.completion)
            evidence = {item["evidence_id"]: item for item in hybrid_cases._input(prompt, "research")["evidence"]}
            for check in data["checks"]:
                item = evidence[check["evidence_id"]]
                check["status"] = self.candidate_verdict if item.get("ticker") == _ADDITION else self.verdict
                if self.supported_issuers and item.get("category") == "Issuer":
                    check["status"] = "Supported"
                if item.get("text", "").startswith("Disproven supplementary proposition"):
                    check["status"] = "Contradicted"
                if check["status"] != "Supported":
                    check.update(
                        reference_ids=["not-an-assigned-source"] if self.invalid_links else [],
                        passage_ids=["not-an-assigned-passage"] if self.invalid_links else [],
                        supporting_summary=None,
                        source_locator=None,
                        reason="The available context does not independently establish the proposed finding.",
                    )
            response.completion = json.dumps(data)
        elif task_id == "REVIEW_PORTFOLIO_TARGET":
            self.target_research = hybrid_cases._input(prompt, "research")
            data = json.loads(response.completion)
            assessment = data["assessment"]
            assessment["overall_data_quality"] = "High"
            for item in [*assessment["strengths"], *assessment["risks"], *assessment["holding_reviews"]]:
                item["confidence"] = 95
            if self.exit_intent:
                review = assessment["holding_reviews"][0]
                review.update(recommendation="EXIT", exit_reason="CriticalRisk")
                if self.supported_issuers:
                    market_context = next(
                        claim for claim in self.target_research["claims"] if claim["category"] == "Macro"
                    )
                    review["reference_ids"].extend(market_context["reference_ids"])
                assessment["risks"][0]["level"] = "Critical"
                for alternative in data["alternatives"]:
                    positions = alternative["target"]["positions"]
                    remaining = [position for position in positions if position["ticker"] != review["ticker"]]
                    total = sum(position["allocation"] for position in remaining)
                    for position in remaining:
                        position["allocation"] /= total
                    alternative["target"]["positions"] = remaining
            if self.candidate_verdict:
                assessment["eligible_additions"] = [_ADDITION]
                for alternative in data["alternatives"]:
                    positions = alternative["target"]["positions"]
                    for position in positions:
                        position["allocation"] *= 0.9
                    positions.append(
                        {
                            "ticker": _ADDITION,
                            "allocation": 0.1,
                            "role_category": "Diversifier",
                            "role_description": "Researched diversifier",
                            "rationale": "Consider the independently supported candidate.",
                            "reference_ids": [ai_reference.generate_source_id(_ADDITION_URL)],
                        }
                    )
            response.completion = json.dumps(data)
        return response

    def _research(self, prompt, portfolio_id):
        data = super()._research(prompt, portfolio_id)
        plan = hybrid_cases._input(prompt, "plan")
        if self.contradicted_supplement and data["claims"]:
            supplement = copy.deepcopy(data["claims"][0])
            supplement.update(
                category="Portfolio",
                text="Disproven supplementary proposition that must not reach assessment.",
                reference_ids=[_CONTRADICTED_URL],
            )
            data["claims"].append(supplement)
            source = copy.deepcopy(data["references"][0])
            source.update(id=_CONTRADICTED_URL, url=_CONTRADICTED_URL)
            data["references"].append(source)
        if self.candidate_verdict and any(
            scope["candidate_search"] for scope in [plan["scope"], *plan.get("additional_scopes", [])]
        ):
            data["additions"] = [
                {
                    "id": None,
                    "ticker": _ADDITION,
                    "company_name": "Offline diversifier",
                    "fit": "A researched alternative with a different source of returns.",
                    "key_risks": ["The intended diversification benefit is uncertain."],
                    "reference_ids": [_ADDITION_URL],
                    "data_as_of": self.now.isoformat(),
                    "supporting_summary": "Reported candidate financial conditions.",
                    "source_locator": "Financial results",
                }
            ]
            data["references"].append(
                {
                    "id": _ADDITION_URL,
                    "title": "Candidate financial results",
                    "publisher": "Offline issuer",
                    "source_type": "Research",
                    "published_at": self.now.isoformat(),
                    "accessed_at": None,
                    "url": _ADDITION_URL,
                }
            )
        return data


@pytest.fixture
def warning_review(monkeypatch, grounded_review):
    def invoke(
        *,
        verdict="Unconfirmed",
        capture_reason=None,
        invalid_links=False,
        exit_intent=False,
        candidate_verdict=None,
        contradicted_supplement=False,
        supported_issuers=False,
    ):
        monkeypatch.setattr(
            grounded_cases,
            "_CapturedEvidenceProvider",
            functools.partial(
                _WarningProvider,
                monkeypatch=monkeypatch,
                verdict=verdict,
                capture_reason=capture_reason,
                invalid_links=invalid_links,
                exit_intent=exit_intent,
                candidate_verdict=candidate_verdict,
                contradicted_supplement=contradicted_supplement,
                supported_issuers=supported_issuers,
            ),
        )
        return grounded_review(optional=candidate_verdict is not None)

    return invoke


@pytest.mark.parametrize("capture_reason", [None, "HTTPError", "UnsupportedContent", "TransportError", "Timeout"])
def test_uncertain_evidence_produces_a_qualified_review_without_research_restarts(warning_review, capture_reason):
    result, provider, _ = warning_review(capture_reason=capture_reason)

    assert result.review_status == "CompleteWithWarnings"
    assert result.overall_data_quality == "Low"
    assert len(result.holding_reviews) == 3
    assert result.references
    assert all(reference.is_verified for reference in result.references)
    assert "REVIEW_PORTFOLIO_TARGET" in provider.calls
    assert "REVIEW_PORTFOLIO_DECIDE" in provider.calls
    assert not any(scope["focused_recovery"] for scopes in provider.requests for scope in scopes)
    assert "provisional" in " ".join(result.validation_warnings).lower()
    assert "provisional" in " ".join(result.data_gaps).lower()
    for item in [*result.strengths, *result.risks, *result.holding_reviews]:
        assert item.confidence <= 60
        assert "provisional" in " ".join(item.data_gaps).lower()
    if capture_reason:
        assert "REVIEW_PORTFOLIO_VERIFY" not in provider.calls
    assert result.budget.amount == 500
    assert result.action_plan is not None
    assert all(action.action not in {"TRIM", "EXIT", "INTRODUCE"} for action in result.action_plan.actions)
    ai_reference.validate_reference_registry(result.references, result)


@pytest.mark.parametrize("capture_reason", ["UnsafeURL", "SourceCapacity", "UnrecognizedFailure"])
def test_unsafe_or_unclassified_source_failures_do_not_become_provisional_evidence(warning_review, capture_reason):
    result, provider, _ = warning_review(capture_reason=capture_reason)

    assert result.review_status == "Failed"
    assert not result.references
    assert result.action_plan is None
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls


@pytest.mark.parametrize("verdict,invalid_links", [("Contradicted", False), ("Unconfirmed", True)])
def test_contradictions_and_invalid_negative_checks_are_still_rejected(warning_review, verdict, invalid_links):
    result, provider, _ = warning_review(verdict=verdict, invalid_links=invalid_links)

    assert result.review_status == "Failed"
    assert not result.holding_reviews
    assert "REVIEW_PORTFOLIO_TARGET" not in provider.calls


def test_a_contradicted_supplement_does_not_discard_usable_provisional_research(warning_review):
    result, provider, _ = warning_review(contradicted_supplement=True)

    assert result.review_status == "CompleteWithWarnings"
    assert all(str(reference.url) != _CONTRADICTED_URL for reference in result.references)
    assert all(
        "Disproven supplementary proposition" not in claim["text"] for claim in provider.target_research["claims"]
    )
    ai_reference.validate_reference_registry(result.references, result)


@pytest.mark.parametrize("verdict,expected", [("Unconfirmed", "Failed"), ("Supported", "CompleteWithWarnings")])
def test_exit_intent_requires_supported_evidence_not_just_a_provisional_proposal(warning_review, verdict, expected):
    result, _, _ = warning_review(verdict=verdict, exit_intent=True)

    assert result.review_status == expected
    if expected != "Failed":
        assert result.holding_reviews[0].recommendation == "EXIT"
    else:
        assert result.action_plan is None


def test_a_supported_issuer_exit_may_also_disclose_provisional_market_context(warning_review):
    result, _, _ = warning_review(exit_intent=True, supported_issuers=True)

    assert result.review_status == "CompleteWithWarnings"
    assert result.holding_reviews[0].recommendation == "EXIT"
    assert len(result.holding_reviews[0].reference_ids) == 2
    assert "provisional" in " ".join(result.holding_reviews[0].data_gaps).lower()


@pytest.mark.parametrize(
    "candidate_verdict,expected", [("Unconfirmed", "Failed"), ("Supported", "CompleteWithWarnings")]
)
def test_introductions_need_supported_candidate_research_even_when_current_holdings_are_provisional(
    warning_review, candidate_verdict, expected
):
    result, provider, _ = warning_review(candidate_verdict=candidate_verdict)

    assert any(addition["ticker"] == _ADDITION for addition in provider.target_research["additions"])
    assert result.review_status == expected
    if expected != "Failed":
        assert _ADDITION in {position.ticker for position in result.target_portfolio}
    else:
        assert not result.target_portfolio

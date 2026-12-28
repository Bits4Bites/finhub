"""Contract cases for severity-ordered candidate judgments and public validation."""

import json

import pydantic
import pytest

from app.models import ai_portfolio_spotlight as models_spotlight
from app.services import msai_spotlight_portfolio as service
from tests import portfolio_spotlight_fixtures as fixtures


def _risk(rank, level, description):
    data = fixtures.risk(rank=rank, level=level, requires_rebalance=False).model_dump(mode="json")
    data.update(
        risk=description,
        action={
            "Critical": "Review the disclosed covenant before its deadline within one week.",
            "High": "Review the funding update within two weeks.",
            "Medium": "Monitor the next scheduled earnings release.",
        }[level],
        impact="Material",
        likelihood="Plausible",
        horizon={"Critical": "Immediate", "High": "NearTerm", "Medium": "LongTerm"}[level],
        urgency_rationale="Use the response window established by the reported event.",
        claim_ids=["application-owned-claim"],
        fact_ids=[],
    )
    return data


def _assessment_data(risks):
    return {
        "portfolio_id": "ordering-contract",
        "as_of": fixtures.snapshot().as_of.isoformat(),
        "overall_data_quality": "High",
        "risks": risks,
        "scenarios": [],
        "data_gaps": [],
    }


@pytest.mark.parametrize(
    "assessment_model",
    [
        service._PortfolioCandidateAssessment,
        service._PortfolioIndependentAssessment,
        service._PortfolioAdjudicationDraft,
    ],
    ids=["initial-assessment", "independent-review", "final-adjudication"],
)
def test_candidate_outputs_normalize_severity_order_without_changing_judgments(assessment_model):
    risks = [
        _risk(1, "Medium", "First monitoring finding."),
        _risk(2, "High", "Near-term funding finding."),
        _risk(3, "Medium", "Second monitoring finding."),
        _risk(4, "Critical", "Imminent covenant finding."),
    ]
    data = _assessment_data(risks)
    if assessment_model is service._PortfolioIndependentAssessment:
        data["claim_checks"] = []

    result = assessment_model.model_validate_json(json.dumps(data))

    assert [risk.risk for risk in result.risks] == [
        "Imminent covenant finding.",
        "Near-term funding finding.",
        "First monitoring finding.",
        "Second monitoring finding.",
    ]
    assert [risk.rank for risk in result.risks] == [1, 2, 3, 4]
    original_by_description = {risk["risk"]: risk for risk in risks}
    for risk in result.risks:
        original = original_by_description[risk.risk]
        assert risk.model_dump(mode="json", exclude={"rank"}) == {
            key: value for key, value in original.items() if key != "rank"
        }


def test_candidate_order_normalization_does_not_accept_unknown_severity():
    risk = _risk(1, "Medium", "A finding with an unsupported severity.")
    risk["level"] = "Unclear"
    data = {**_assessment_data([risk]), "claim_checks": []}

    with pytest.raises(pydantic.ValidationError):
        service._PortfolioIndependentAssessment.model_validate_json(json.dumps(data))


def test_public_analysis_still_rejects_out_of_order_risks():
    data = fixtures.analysis().model_dump(mode="json")
    data["risks"] = [
        fixtures.risk(rank=1, level="Medium").model_dump(mode="json"),
        fixtures.risk(rank=2, level="High").model_dump(mode="json"),
    ]

    with pytest.raises(pydantic.ValidationError):
        models_spotlight.PortfolioSpotlightAnalysis.model_validate(data)

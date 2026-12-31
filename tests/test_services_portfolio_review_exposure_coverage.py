"""Public Review cases for dated material-exposure evidence and holding coverage."""

import pytest

from app.utils import ai_reference
from tests import test_services_portfolio_review_hybrid as hybrid_cases

review_environment = hybrid_cases.review_environment


@pytest.fixture
def exposure_provider(monkeypatch, review_environment):
    class ExposureProvider(hybrid_cases._ReviewProvider):
        category = "Sector"
        scenario = "additional-tag"

        def _research(self, prompt, portfolio_id):
            data = super()._research(prompt, portfolio_id)
            for claim in data["claims"]:
                if claim["category"] != self.category:
                    continue
                primary = "sector" if self.category == "Sector" else "industry"
                secondary = "industry" if self.category == "Sector" else "sector"
                claim[secondary] = "software" if secondary == "industry" else "technology"
                if self.scenario == "wrong-exposure":
                    claim[primary] = "unrelated exposure"
                elif self.scenario == "missing-holding":
                    claim["affected_tickers"] = claim["affected_tickers"][:-1]
            return data

    monkeypatch.setattr(hybrid_cases, "_ReviewProvider", ExposureProvider)
    return ExposureProvider


@pytest.mark.parametrize("category", ["Sector", "Industry"])
def test_additional_classification_tags_do_not_reject_supported_material_exposure(
    review_environment, exposure_provider, category
):
    exposure_provider.category = category

    result, _ = review_environment()

    assert result.review_status in {"Complete", "CompleteWithWarnings"}
    assert result.error is None
    assert len(result.holding_reviews) == len(result.snapshot.holdings)
    assert result.target_portfolio
    ai_reference.validate_reference_registry(result.references, result)


@pytest.mark.parametrize("category", ["Sector", "Industry"])
@pytest.mark.parametrize("scenario", ["wrong-exposure", "missing-holding"])
def test_material_exposure_still_requires_its_primary_label_and_every_affected_holding(
    review_environment, exposure_provider, category, scenario
):
    exposure_provider.category = category
    exposure_provider.scenario = scenario

    result, _ = review_environment()

    assert result.review_status == "Failed"
    assert result.error.code == "AnalysisUnavailable"
    assert result.overall_data_quality == "Insufficient"
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.references

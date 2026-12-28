"""Contract cases for focused research, merged evidence and unavailable coverage."""

import asyncio
import datetime
import json
from unittest import mock

import pytest

from app.services import ai_helper, portfolio_spotlight_data
from app.services import msai_spotlight_portfolio as service
from app.utils import ai_reference
from tests import portfolio_service_fixtures as boundaries
from tests import portfolio_spotlight_fixtures as fixtures

_AS_OF = datetime.datetime.now(datetime.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
_PORTFOLIO_ID = "research-contract"
_SOURCE_URL = "https://example.com/reported-results"
_MACRO_URL = "https://example.com/policy-decision"


def _snapshot():
    snapshot = fixtures.snapshot()
    first = snapshot.holdings[0].model_copy(update={"num_shares": 6, "market_value": 1200, "current_allocation": 0.6})
    second = first.model_copy(
        update={
            "ticker": "NASDAQ:MSFT",
            "company_name": "Second issuer",
            "num_shares": 4,
            "market_value": 800,
            "current_allocation": 0.4,
        }
    )
    return snapshot.model_copy(update={"holdings": [first, second]})


def _plan(*, requirements=()):
    return service._PortfolioAnalysisPlan(
        portfolio_id=_PORTFOLIO_ID,
        investor_context_summary="Growth preference; withdrawal needs are unspecified.",
        research_priorities=["Issuer", "Macro", "Sector", "Industry"],
        assessment_focus=["Assess material developments against the documented holdings."],
        investor_constraints=["Prioritize growth."],
        coverage_requirements=list(requirements),
        data_gaps=[],
    )


def _financial(snapshot):
    return portfolio_spotlight_data._portfolio_evidence(
        snapshot,
        [
            portfolio_spotlight_data._HoldingFinancialData(
                ticker=holding.ticker,
                quote_type="EQUITY" if index == 0 else "ETF",
                issuer_country="US",
                industry="Semiconductors" if index == 0 else None,
                sector_weights={"Technology": 1} if index == 0 else {"Technology": 0.5, "Utilities": 0.02},
            )
            for index, holding in enumerate(snapshot.holdings)
        ],
    )


def _payload(category="Issuer", *, tickers=None, url=_SOURCE_URL, text=None, portfolio_id=_PORTFOLIO_ID):
    return {
        "portfolio_id": portfolio_id,
        "as_of": _AS_OF.isoformat(),
        "claims": [
            {
                "id": "provider-authored-collision",
                "category": category,
                "text": text or f"Original factual finding about {category.lower()} conditions.",
                "affected_tickers": tickers or ["NASDAQ:AAPL"],
                "reference_ids": [url],
                "country_scope": "US" if category == "Macro" else None,
                "data_as_of": _AS_OF.isoformat(),
                "supporting_summary": "The reported figures establish the finding for the stated period.",
                "source_locator": "Reported figures table.",
                "transmission_to_portfolio": "The reported development affects the documented position.",
            }
        ],
        "data_gaps": [],
        "references": [
            {
                "id": url,
                "url": url,
                "title": "Reported financial facts",
                "publisher": "Official publisher",
                "source_type": "Issuer" if category == "Issuer" else "Regulatory",
                "published_at": _AS_OF.isoformat(),
                "accessed_at": None,
            }
        ],
    }


def _research(category="Issuer", *, verified=True, **kwargs):
    data = _payload(category, **kwargs)
    return service._finalize_research_references(
        service._PortfolioResearchDraft.model_validate(data),
        [source["url"] for source in data["references"]] if verified else [],
        accessed_at=_AS_OF,
    )


def _input_with(prompt, field):
    decoder = json.JSONDecoder()
    for index, character in enumerate(prompt):
        if character != "{":
            continue
        try:
            data, _ = decoder.raw_decode(prompt, index)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and field in data:
            return data
    raise AssertionError(f"Missing structured dependency input: {field}")


def test_research_scopes_cover_holdings_country_material_exposures_and_foreign_questions():
    snapshot = _snapshot()
    requirement = service._PortfolioCoverageRequirement(
        category="Macro",
        question="Establish the material Australian demand exposure from current official data.",
        affected_tickers=["NASDAQ:AAPL"],
        country_scope="AU",
    )

    scopes = service._research_scopes(snapshot, _plan(requirements=[requirement]), _financial(snapshot))

    assert {ticker for scope in scopes if scope.category == "Issuer" for ticker in scope.affected_tickers} == {
        holding.ticker for holding in snapshot.holdings
    }
    assert any(scope.category == "Macro" and scope.country_scope == "US" for scope in scopes)
    assert any(scope.category == "Macro" and scope.country_scope == "AU" for scope in scopes)
    assert any(
        scope.category == "Sector"
        and scope.sector.casefold() == "technology"
        and set(scope.affected_tickers) == {"NASDAQ:AAPL", "NASDAQ:MSFT"}
        for scope in scopes
    )
    assert any(
        scope.category == "Industry"
        and scope.industry.casefold() == "semiconductors"
        and scope.affected_tickers == ["NASDAQ:AAPL"]
        for scope in scopes
    )


def test_identical_planned_research_questions_are_not_repeated():
    requirement = service._PortfolioCoverageRequirement(
        category="Liquidity",
        question="Establish the current disclosed liquidity constraints.",
        affected_tickers=["NASDAQ:AAPL", "NASDAQ:MSFT"],
    )
    repeated = requirement.model_copy(update={"affected_tickers": list(reversed(requirement.affected_tickers))})

    scopes = service._research_scopes(_snapshot(), _plan(requirements=[requirement, repeated]))

    assert len([scope for scope in scopes if scope.question == requirement.question]) == 1


def test_research_slice_receives_only_assigned_positions_and_relevant_questions():
    snapshot = _snapshot()
    plan = _plan(
        requirements=[
            service._PortfolioCoverageRequirement(
                category="Liquidity",
                question="UNRELATED_SECOND_POSITION_QUESTION",
                affected_tickers=["NASDAQ:MSFT"],
            )
        ]
    )
    scope = next(
        scope
        for scope in service._research_scopes(snapshot, plan, _financial(snapshot))
        if scope.category == "Issuer" and scope.affected_tickers == ["NASDAQ:AAPL"]
    )

    async def respond(task_id, prompt, **kwargs):
        data = _input_with(prompt, "research_scope")
        holdings = data["snapshot"]["holdings"]
        assert [holding["ticker"] for holding in holdings] == ["NASDAQ:AAPL"]
        assert holdings[0]["current_allocation"] == 0.6
        assert "UNRELATED_SECOND_POSITION_QUESTION" not in prompt
        assert "daily_returns" not in prompt
        assert "supporting_quote" not in json.dumps(kwargs["response_json_schema"])
        return ai_helper.LLMResponse(completion=json.dumps(_payload()), citation_urls=[_SOURCE_URL])

    memory = boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=respond),
    ):
        result = asyncio.run(
            service._research_portfolio_scope(
                _PORTFOLIO_ID,
                snapshot,
                plan,
                scope,
                investor_theme="Growth.",
                financial_data=_financial(snapshot),
            )
        )

    assert result is not None
    assert {ticker for claim in result.claims for ticker in claim.affected_tickers} == {"NASDAQ:AAPL"}


def test_research_merge_deduplicates_shared_sources_and_reissues_unique_claim_identity():
    issuer = _research(verified=False)
    macro = _research("Macro", url=f"{_SOURCE_URL}/#policy", text="The policy rate was held unchanged.")

    result = service._merge_research(_PORTFOLIO_ID, fixtures.snapshot(), [issuer, macro, issuer])

    assert {claim.text for claim in result.claims} == {
        issuer.claims[0].text,
        macro.claims[0].text,
    }
    assert len({claim.id for claim in result.claims}) == len(result.claims)
    assert len(result.references) == 1
    assert result.references[0].is_verified is True
    assert {reference_id for claim in result.claims for reference_id in claim.reference_ids} == {
        result.references[0].id
    }
    ai_reference.validate_reference_registry(result.references, result)


def test_research_merge_preserves_actual_source_retrieval_times():
    issuer = _research()
    macro = _research("Macro", url=_MACRO_URL)
    later = _AS_OF + datetime.timedelta(hours=1)
    macro = macro.model_copy(
        update={
            "as_of": later,
            "references": [reference.model_copy(update={"accessed_at": later}) for reference in macro.references],
        }
    )

    result = service._merge_research(_PORTFOLIO_ID, fixtures.snapshot(), [issuer, macro])

    retrieval_times = {
        ai_reference.normalize_url(str(reference.url)): reference.accessed_at for reference in result.references
    }
    assert retrieval_times[ai_reference.normalize_url(_SOURCE_URL)] == _AS_OF
    assert retrieval_times[ai_reference.normalize_url(_MACRO_URL)] == later


def test_independent_audit_preserves_retrieval_times_from_separate_research_slices():
    issuer = _research()
    macro = _research("Macro", url=_MACRO_URL)
    later = _AS_OF + datetime.timedelta(hours=1)
    macro = macro.model_copy(
        update={
            "as_of": later,
            "references": [reference.model_copy(update={"accessed_at": later}) for reference in macro.references],
        }
    )
    research = service._merge_research(_PORTFOLIO_ID, fixtures.snapshot(), [issuer, macro])
    review = service._PortfolioIndependentAssessment(
        portfolio_id=_PORTFOLIO_ID,
        as_of=later,
        overall_data_quality="High",
        risks=[],
        data_gaps=[],
        claim_checks=[
            service._PortfolioClaimSupportCheck(
                claim_id=claim.id,
                status="Supported",
                source_quality="Primary",
                freshness="Current",
                reference_ids=claim.reference_ids,
                supporting_summary="The report confirms the dated finding and its reporting units.",
                source_locator="Reported figures table.",
                reason="The specific factual support was independently established.",
            )
            for claim in research.claims
        ],
    )

    result = service._audit_research(research, review, [_SOURCE_URL, _MACRO_URL])

    assert {str(reference.url): reference.accessed_at for reference in result.references} == {
        str(reference.url): reference.accessed_at for reference in research.references
    }


def test_coverage_repair_adds_evidence_without_resending_or_losing_previous_findings():
    snapshot = fixtures.snapshot()
    plan = _plan()
    financial = portfolio_spotlight_data._portfolio_evidence(snapshot, [])
    previous = _research(text="PREVIOUS_VALID_FINDING_NOT_TO_RESEND")
    questions = service._research_coverage(snapshot, previous, plan, financial)

    async def respond(task_id, prompt, **kwargs):
        data = _input_with(prompt, "research_scope")
        assert data["research_scope"]["category"] == "Macro"
        assert "PREVIOUS_VALID_FINDING_NOT_TO_RESEND" not in prompt
        return ai_helper.LLMResponse(
            completion=json.dumps(_payload("Macro", url=_MACRO_URL)),
            citation_urls=[_MACRO_URL],
        )

    memory = boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=respond),
    ):
        result = asyncio.run(
            service._research_portfolio(
                _PORTFOLIO_ID,
                snapshot,
                plan,
                investor_theme="Growth.",
                financial_data=financial,
                previous_research=previous,
                coverage_questions=questions,
            )
        )

    assert previous.claims[0].text in {claim.text for claim in result.claims}
    assert {claim.category for claim in result.claims} == {"Issuer", "Macro"}
    ai_reference.validate_reference_registry(result.references, result)


def test_blocked_slice_preserves_other_evidence_and_is_not_blindly_retried():
    snapshot = fixtures.snapshot()
    plan = _plan()
    financial = portfolio_spotlight_data._portfolio_evidence(snapshot, [])
    requests = []

    async def respond(task_id, prompt, **kwargs):
        requests.append((kwargs["system_prompt"], prompt))
        category = _input_with(prompt, "research_scope")["research_scope"]["category"]
        return ai_helper.LLMResponse(
            is_error=category == "Macro",
            error_msg="Filtered output" if category == "Macro" else None,
            completion=json.dumps(_payload(category, text=f"{category} finding")),
            citation_urls=[_SOURCE_URL],
        )

    async def execute():
        research = await service._research_portfolio(
            _PORTFOLIO_ID, snapshot, plan, investor_theme="Growth.", financial_data=financial
        )
        return await service._research_portfolio(
            _PORTFOLIO_ID,
            snapshot,
            plan,
            investor_theme="Growth.",
            financial_data=financial,
            previous_research=research,
            coverage_questions=service._research_coverage(snapshot, research, plan, financial),
        )

    memory = boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=respond),
    ):
        result = asyncio.run(execute())

    assert {claim.category for claim in result.claims} == {"Issuer"}
    assert any("macro" in gap.casefold() and "US" in gap for gap in result.data_gaps)
    assert len(requests) == len(set(requests))


def test_expired_research_window_preserves_prior_evidence_and_records_unresearched_coverage():
    snapshot = fixtures.snapshot()
    plan = _plan()
    financial = portfolio_spotlight_data._portfolio_evidence(snapshot, [])
    previous = _research()

    async def execute():
        return await service._research_portfolio(
            _PORTFOLIO_ID,
            snapshot,
            plan,
            investor_theme="Growth.",
            financial_data=financial,
            previous_research=previous,
            coverage_questions=service._research_coverage(snapshot, previous, plan, financial),
            deadline=asyncio.get_running_loop().time() - 1,
        )

    provider = mock.AsyncMock(side_effect=AssertionError("An expired research window must not start a request."))
    with mock.patch.object(service.ai_helper, "ai_exec_task", new=provider):
        result = asyncio.run(execute())

    assert {claim.text for claim in result.claims} == {claim.text for claim in previous.claims}
    assert any("macro" in gap.casefold() and "US" in gap for gap in result.data_gaps)


@pytest.mark.parametrize("failure", ["blocked", "invalid", "empty", "provider", "timeout"])
def test_wholly_unusable_research_preserves_service_failure(failure):
    async def respond(task_id, prompt, **kwargs):
        if failure == "provider":
            raise OSError("Unavailable provider")
        if failure == "timeout":
            raise TimeoutError("Research did not finish")
        data = _payload()
        if failure == "empty":
            data.update(claims=[], references=[], data_gaps=["Source facts could not be established."])
        return ai_helper.LLMResponse(
            is_error=failure == "blocked",
            completion="invalid structured output" if failure == "invalid" else json.dumps(data),
        )

    memory = boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=respond),
        pytest.raises(service.PortfolioSpotlightAIError),
    ):
        asyncio.run(service._research_portfolio(_PORTFOLIO_ID, fixtures.snapshot(), _plan(), investor_theme="Growth."))


def test_partial_research_cannot_become_a_high_quality_or_clean_no_risk_public_result():
    snapshot = fixtures.snapshot()
    financial = portfolio_spotlight_data._portfolio_evidence(snapshot, [])

    async def respond(task_id, prompt, **kwargs):
        portfolio_id = _input_with(prompt, "portfolio_id")["portfolio_id"]
        if task_id == "SPOTLIGHT_PORTFOLIO_PLAN":
            data = _plan().model_dump(mode="json")
            data["portfolio_id"] = portfolio_id
        elif task_id == "SPOTLIGHT_PORTFOLIO_RESEARCH":
            category = _input_with(prompt, "research_scope")["research_scope"]["category"]
            return ai_helper.LLMResponse(
                is_error=category == "Macro",
                completion=json.dumps(_payload(category, portfolio_id=portfolio_id)),
                citation_urls=[_SOURCE_URL],
            )
        else:
            data = {
                "portfolio_id": portfolio_id,
                "as_of": _AS_OF.isoformat(),
                "overall_data_quality": "High",
                "risks": [],
                "scenarios": [],
                "data_gaps": [],
            }
            if task_id == "SPOTLIGHT_PORTFOLIO_REVIEW":
                research = _input_with(prompt, "claims")
                data["claim_checks"] = [
                    {
                        "claim_id": claim["id"],
                        "status": "Supported",
                        "source_quality": "Primary",
                        "freshness": "Current",
                        "reference_ids": claim["reference_ids"],
                        "supporting_summary": "The official report confirms the dated finding and units.",
                        "source_locator": "Reported figures table.",
                        "reason": "Independently checked the specific facts against the source.",
                    }
                    for claim in research["claims"]
                ]
        return ai_helper.LLMResponse(completion=json.dumps(data), citation_urls=[_SOURCE_URL])

    memory = boundaries.MemoryCache()
    with (
        mock.patch.object(service.cache, "get", new=memory.get),
        mock.patch.object(service.cache, "set", new=memory.set),
        mock.patch.object(service.ai_helper, "ai_exec_task", new=respond),
        mock.patch.object(
            service.portfolio_verification, "verify_portfolio", new=mock.AsyncMock(return_value=snapshot)
        ),
        mock.patch.object(
            service.portfolio_spotlight_data, "enrich_portfolio", new=mock.AsyncMock(return_value=financial)
        ),
    ):
        result = asyncio.run(
            service.ai_spotlight_portfolio(
                portfolio=[fixtures.request_holding()], country="US", investor_theme="Growth."
            )
        )

    assert result.overall_data_quality == "Insufficient"
    assert result.analysis_status == "CompleteWithWarnings"
    assert result.rebalance_recommended == "NO"
    assert any("macro" in gap.casefold() and "US" in gap for gap in result.data_gaps)
    assert any("inconclusive" in warning.casefold() for warning in result.validation_warnings)

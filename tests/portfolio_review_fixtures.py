from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

from app.models import ai as models_ai
from app.models import ai_portfolio_review as models_review
from app.models import portfolio as models_portfolio
from app.services import ai_helper, portfolio_review_sources, portfolio_verification
from app.utils import ai_reference

TICKERS = ["NASDAQ:AAPL", "NASDAQ:MSFT", "NASDAQ:GOOGL"]
COMPANY_NAMES = ["Apple Inc.", "Microsoft Corporation", "Alphabet Inc."]
SOURCE_URLS = [
    "https://example.com/aapl",
    "https://example.com/msft",
    "https://example.com/googl",
]
SOURCE_IDS = [ai_reference.generate_source_id(url) for url in SOURCE_URLS]
CURRENT_ALLOCATIONS = [0.5, 0.3, 0.2]
TARGET_ALLOCATIONS = [0.52, 0.28, 0.20]
ROLES = [
    "🚀 Core growth compounder",
    "🛡️ Defensive earnings quality",
    "🧭 Digital portfolio diversifier",
]
RECOMMENDATIONS: list[models_review.PortfolioReviewHoldingRecommendation] = [
    "BUY_MORE",
    "HOLD",
    "BUY_MORE",
]


async def capture_source(
    url: str,
    *,
    as_of: datetime | None = None,
) -> portfolio_review_sources.SourceCapture:
    """Provide a stable, dated synthetic source without making a network request."""
    accessed_at = as_of or datetime.now(UTC) - timedelta(minutes=1)
    normalized = ai_reference.normalize_url(url)
    text = (
        f"Reported financial conditions table as of {accessed_at.date().isoformat()}.\n"
        f"Source: {normalized}\n"
        "Issuer results establish financial resilience, business exposure and valuation risks.\n"
        "Country growth, inflation and monetary policy affect issuer financial conditions.\n"
        "Sector and industry conditions transmit through earnings, funding and operating risks."
    )
    return portfolio_review_sources.SourceCapture(
        document=portfolio_review_sources.SourceDocument(
            source_id=ai_reference.generate_source_id(url),
            url=normalized,
            final_url=normalized,
            accessed_at=accessed_at,
            content_id=hashlib.sha256(text.encode()).hexdigest(),
            text=text,
        )
    )


def assert_failed_review(
    result: models_review.PortfolioReview,
    *,
    code: str = "AnalysisUnavailable",
) -> None:
    """Assert the public failure contract without permitting partial financial advice."""
    assert result.review_status == "Failed"
    assert result.error is not None
    assert result.error.code == code, f"Expected {code}, got {result.error.code}"
    assert result.overall_data_quality == "Insufficient"
    assert not result.strengths
    assert not result.risks
    assert not result.holding_reviews
    assert not result.target_portfolio
    assert not result.major_rebalance_reasons
    assert not result.references
    assert result.action_plan is None
    assert result.target_turnover is None
    assert result.rebalance_recommended is None


def holdings() -> list[models_portfolio.PortfolioHolding]:
    return [
        models_portfolio.PortfolioHolding(
            ticker=ticker,
            num_shares=quantity,
            avg_price=average_price,
            market_price=market_price,
        )
        for ticker, quantity, average_price, market_price in zip(
            TICKERS,
            [10, 5, 4],
            [80, 100, 90],
            [100, 120, 100],
            strict=True,
        )
    ]


def verified_portfolio() -> portfolio_verification.VerifiedPortfolio:
    values = [1000, 600, 400]
    total = sum(values)
    return portfolio_verification.VerifiedPortfolio(
        as_of=datetime(2026, 8, 23, tzinfo=UTC),
        country="US",
        currency="USD",
        total_market_value=total,
        holdings=[
            models_portfolio.PortfolioVerifiedHolding(
                ticker=ticker,
                company_name=company_name,
                exchange="NASDAQ",
                currency="USD",
                num_shares=quantity,
                avg_price=average_price,
                market_price=market_price,
                price_source="MarketData",
                market_value=market_value,
                current_allocation=market_value / total,
                target_allocation=None,
                allocation_drift=None,
                unrealized_profit_loss=(market_price - average_price) * quantity,
                tags=None,
            )
            for ticker, company_name, quantity, average_price, market_price, market_value in zip(
                TICKERS,
                COMPANY_NAMES,
                [10, 5, 4],
                [80, 100, 90],
                [100, 120, 100],
                values,
                strict=True,
            )
        ],
        data_gaps=[],
    )


def snapshot() -> models_review.PortfolioReviewSnapshot:
    return models_review.PortfolioReviewSnapshot.model_validate(verified_portfolio().model_dump())


def total_budget(amount: float = 500) -> models_portfolio.PortfolioBudget:
    return models_portfolio.PortfolioBudget(
        budget_type="Total",
        is_inferred=False,
        amount=amount,
        currency="USD",
        frequency=None,
        source_text=f"Total budget USD {amount:g}",
    )


def plan_data(
    *,
    portfolio_id: str = "portfolio-id",
    budget: models_portfolio.PortfolioBudget | None = None,
    strategy: models_review.PortfolioReviewStrategy = "LongTerm",
) -> dict[str, object]:
    return {
        "portfolio_id": portfolio_id,
        "strategy": strategy,
        "budget": (budget or total_budget()).model_dump(mode="json"),
        "objective": "Review alignment with durable long-term growth.",
        "theme_interpretation": "Favor durable compounding with controlled concentration.",
        "research_priorities": ["Issuer", "Portfolio", "Valuation"],
        "strength_questions": ["Which holdings provide durable quality?"],
        "risk_questions": ["Where is concentration material?", "Which issuer risks challenge the thesis?"],
        "holding_questions": ["Does each thesis remain intact?", "What role does each holding serve?"],
        "target_design_questions": ["Which weights improve alignment?", "Can new cash fund the target?"],
        "candidate_addition_queries": [],
        "data_gaps": [],
    }


def research_response_data(*, portfolio_id: str = "portfolio-id") -> dict[str, object]:
    return {
        "portfolio_id": portfolio_id,
        "claims": [
            {
                "category": "Issuer",
                "text": f"Current evidence supports a decision-useful review of {ticker}.",
                "affected_tickers": [ticker],
                "reference_ids": [url],
            }
            for ticker, url in zip(TICKERS, SOURCE_URLS, strict=True)
        ],
        "additions": [],
        "data_gaps": [],
        "references": [
            {
                "id": url,
                "title": f"{company_name} research",
                "publisher": "Example Research",
                "source_type": "Research",
                "published_at": "2026-08-22T00:00:00Z",
                "accessed_at": None,
                "url": url,
            }
            for company_name, url in zip(COMPANY_NAMES, SOURCE_URLS, strict=True)
        ],
    }


def assessment_data(*, portfolio_id: str = "portfolio-id") -> dict[str, object]:
    return {
        "portfolio_id": portfolio_id,
        "summary": "The portfolio has strong quality exposure with manageable concentration risk.",
        "strengths": [
            {
                "title": "Durable platforms",
                "analysis": "The current holdings provide established platform exposure.",
                "affected_tickers": ["NASDAQ:AAPL", "NASDAQ:MSFT"],
                "confidence": 85,
                "data_gaps": [],
                "reference_ids": SOURCE_IDS[:2],
            }
        ],
        "risks": [
            {
                "level": "Medium",
                "risk": "Technology concentration can amplify correlated drawdowns.",
                "impact": "A sector-wide repricing could affect all three holdings.",
                "mitigation": "Direct new cash according to the validated target and monitor concentration.",
                "affected_tickers": TICKERS,
                "confidence": 80,
                "data_gaps": [],
                "reference_ids": list(SOURCE_IDS),
            }
        ],
        "holding_reviews": [
            {
                "ticker": ticker,
                "role_category": role_category,
                "role_description": role_description,
                "thesis": f"The current evidence supports retaining {ticker}.",
                "strengths": ["Established competitive position."],
                "risks": ["Valuation and execution remain relevant."],
                "recommendation": recommendation,
                "exit_reason": None,
                "confidence": 82,
                "data_gaps": [],
                "reference_ids": [source_id],
            }
            for ticker, role_category, role_description, recommendation, source_id in zip(
                TICKERS,
                ["CoreGrowth", "DefensiveIncome", "Diversifier"],
                ["Core growth compounder", "Defensive earnings quality", "Digital portfolio diversifier"],
                ["BUY_MORE", "HOLD", "BUY_MORE"],
                SOURCE_IDS,
                strict=True,
            )
        ],
        "eligible_additions": [],
        "overall_data_quality": "High",
        "data_gaps": [],
    }


def target_data(*, portfolio_id: str = "portfolio-id") -> dict[str, object]:
    return {
        "portfolio_id": portfolio_id,
        "summary": "Use new cash to move gradually toward the target.",
        "positions": [
            {
                "ticker": ticker,
                "allocation": allocation,
                "role_category": role_category,
                "role_description": role_description,
                "rationale": f"The evidence supports the target weight for {ticker}.",
                "reference_ids": [source_id],
            }
            for ticker, allocation, role_category, role_description, source_id in zip(
                TICKERS,
                [0.52, 0.28, 0.20],
                ["CoreGrowth", "DefensiveIncome", "Diversifier"],
                ["Core growth compounder", "Defensive earnings quality", "Digital portfolio diversifier"],
                SOURCE_IDS,
                strict=True,
            )
        ],
        "data_gaps": [],
    }


def _provider_input(prompt: str, tag: str) -> dict[str, object] | list[dict[str, object]]:
    match = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", prompt, re.DOTALL)
    if match is None:
        raise AssertionError(f"Missing offline-provider input: {tag}")
    return json.loads(match.group(1))


class ReviewAI:
    """Offline provider adapter for synthetic research, judgments, and targets."""

    def __init__(
        self,
        *,
        budget: models_portfolio.PortfolioBudget,
        research: dict[str, object],
        assessment: dict[str, object],
        target: dict[str, object],
        strategy: str = "LongTerm",
        citation_urls: tuple[str, ...] = tuple(SOURCE_URLS),
    ):
        self.budget = budget
        self.strategy = strategy
        self.research = copy.deepcopy(research)
        self.assessment = copy.deepcopy(assessment)
        self.target = copy.deepcopy(target)
        self.citation_urls = citation_urls
        self.now = datetime.now(UTC) - timedelta(minutes=1)

    async def __call__(self, task_id, prompt, **kwargs):
        if task_id == "REVIEW_PORTFOLIO_RESEARCH":
            data = self._research_response(prompt)
        elif task_id == "REVIEW_PORTFOLIO_VERIFY":
            research = _provider_input(prompt, "research")
            documents = {document["source_id"]: document for document in research["documents"]}
            data = {
                "checks": [
                    {
                        "evidence_id": item["evidence_id"],
                        "status": "Supported",
                        "source_quality": "Primary",
                        "freshness": "Current",
                        "reference_ids": item["reference_ids"],
                        "passage_ids": [
                            documents[source_id]["passages"][0]["id"] for source_id in item["reference_ids"]
                        ],
                        "supporting_summary": "The synthetic source supports the reported fact and reporting period.",
                        "source_locator": "Reported financial conditions table",
                        "reason": "The source supports the finding.",
                    }
                    for item in research["evidence"]
                ]
            }
        elif task_id == "REVIEW_PORTFOLIO_ACTION_PLAN":
            actions = _provider_input(prompt, "calculated_actions")["actions"]
            data = {
                "summary": "Implement the supported whole-share actions within the available budget.",
                "actions": [
                    {
                        "action_id": action["action_id"],
                        "priority": index,
                        "reasoning": "This action advances the researched target within the available cash.",
                    }
                    for index, action in enumerate(actions, 1)
                ],
            }
        else:
            context = _provider_input(prompt, "review_input")
            portfolio_id = context["portfolio_id"]
            if task_id == "REVIEW_PORTFOLIO_PLAN":
                data = plan_data(portfolio_id=portfolio_id, budget=self.budget, strategy=self.strategy)
                if self.research["additions"]:
                    data["candidate_addition_queries"] = ["Research a complementary growth security."]
            elif task_id in {"REVIEW_PORTFOLIO_ASSESS", "REVIEW_PORTFOLIO_INDEPENDENT"}:
                data = {**copy.deepcopy(self.assessment), "portfolio_id": portfolio_id}
            elif task_id == "REVIEW_PORTFOLIO_TARGET":
                data = {
                    "portfolio_id": portfolio_id,
                    "assessment": {**copy.deepcopy(self.assessment), "portfolio_id": portfolio_id},
                    "alternatives": [
                        {
                            "name": "Research-supported target",
                            "target": {**copy.deepcopy(self.target), "portfolio_id": portfolio_id},
                        }
                    ],
                }
            elif task_id in {"REVIEW_PORTFOLIO_CRITIQUE", "REVIEW_PORTFOLIO_DECIDE"}:
                option_id = _provider_input(prompt, "options")[0]["option_id"]
                if task_id == "REVIEW_PORTFOLIO_CRITIQUE":
                    data = {
                        "portfolio_id": portfolio_id,
                        "analysis": "The supported target balances suitability and feasible next steps.",
                        "preferred_option_id": option_id,
                        "concerns": ["Trading costs and taxes are not estimated."],
                    }
                else:
                    data = {
                        "portfolio_id": portfolio_id,
                        "selected_option_id": option_id,
                        "summary": "The selected target reflects the supported investment judgment.",
                        "data_gaps": [],
                    }
            else:
                raise AssertionError(f"Unsupported offline-provider request: {task_id}")
        return ai_helper.LLMResponse(completion=json.dumps(data), citation_urls=list(self.citation_urls))

    def _research_response(self, prompt):
        context = _provider_input(prompt, "review_input")
        scope = _provider_input(prompt, "plan")["scope"]
        now = self.now.isoformat()
        claims = []
        additions = []
        if scope["candidate_search"]:
            additions = [
                {
                    **copy.deepcopy(item),
                    "id": None,
                    "data_as_of": now,
                    "supporting_summary": "Issuer information establishes the candidate's business exposure.",
                    "source_locator": "Business and risk factors",
                }
                for item in self.research["additions"]
            ]
        else:
            if scope["category"] == "Issuer":
                selected = [
                    item
                    for item in self.research["claims"]
                    if set(item["affected_tickers"]) & set(scope["affected_tickers"])
                ]
            else:
                selected = [
                    {
                        "text": "Dated reported financial conditions inform the identified exposure.",
                        "reference_ids": [self.research["references"][0]["id"]],
                    }
                ]
            claims = [
                {
                    **copy.deepcopy(item),
                    "id": None,
                    "category": scope["category"],
                    "affected_tickers": [
                        ticker
                        for ticker in item.get("affected_tickers", scope["affected_tickers"])
                        if ticker in scope["affected_tickers"]
                    ],
                    "country_scope": scope["country_scope"],
                    "sector": scope["sector"],
                    "industry": scope["industry"],
                    "data_as_of": now,
                    "supporting_summary": "The reported conditions establish the factual baseline.",
                    "source_locator": "Reported financial conditions table",
                }
                for item in selected
            ]
        return {
            "portfolio_id": context["portfolio_id"],
            "claims": claims,
            "additions": additions,
            "data_gaps": copy.deepcopy(self.research["data_gaps"]),
            "references": [
                {**copy.deepcopy(source), "published_at": now, "accessed_at": None}
                for source in self.research["references"]
            ],
        }


def target_positions() -> list[models_review.PortfolioReviewTargetPosition]:
    return [
        models_review.PortfolioReviewTargetPosition(
            ticker=ticker,
            company_name=company_name,
            current_allocation=current_allocation,
            target_allocation=target_allocation,
            role=role,
            rationale=f"The evidence supports the target weight for {ticker}.",
            reference_ids=[source_id],
        )
        for ticker, company_name, current_allocation, target_allocation, role, source_id in zip(
            TICKERS,
            COMPANY_NAMES,
            CURRENT_ALLOCATIONS,
            TARGET_ALLOCATIONS,
            ROLES,
            SOURCE_IDS,
            strict=True,
        )
    ]


def holding_reviews() -> list[models_review.PortfolioHoldingReview]:
    return [
        models_review.PortfolioHoldingReview(
            ticker=ticker,
            company_name=company_name,
            role=role,
            current_allocation=current_allocation,
            target_allocation=target_allocation,
            thesis=f"The current evidence supports retaining {ticker}.",
            strengths=["Established competitive position."],
            risks=["Valuation and execution remain relevant."],
            recommendation=recommendation,
            exit_reason=None,
            confidence=82,
            data_gaps=[],
            reference_ids=[source_id],
        )
        for (
            ticker,
            company_name,
            role,
            current_allocation,
            target_allocation,
            recommendation,
            source_id,
        ) in zip(
            TICKERS,
            COMPANY_NAMES,
            ROLES,
            CURRENT_ALLOCATIONS,
            TARGET_ALLOCATIONS,
            RECOMMENDATIONS,
            SOURCE_IDS,
            strict=True,
        )
    ]


def reference(index: int) -> models_ai.ReferenceSource:
    return _references()[index]


def _references() -> list[models_ai.ReferenceSource]:
    return [
        models_ai.ReferenceSource(
            id=source_id,
            title=f"{company_name} research",
            publisher="Example Research",
            source_type="Research",
            published_at=datetime(2026, 8, 22, tzinfo=UTC),
            accessed_at=datetime(2026, 8, 23, tzinfo=UTC),
            url=source_url,
            is_verified=True,
        )
        for source_id, company_name, source_url in zip(
            SOURCE_IDS,
            COMPANY_NAMES,
            SOURCE_URLS,
            strict=True,
        )
    ]


def review(*, action_plan: bool = True) -> models_review.PortfolioReview:
    target_items = target_positions()
    holding_items = holding_reviews()
    actions = [
        models_review.PortfolioReviewAction(
            priority=priority,
            action=action,
            ticker=ticker,
            company_name=company_name,
            current_allocation=current_allocation,
            target_allocation=target_allocation,
            quantity=quantity,
            market_price=market_price,
            estimated_amount=estimated_amount,
            instruction=instruction,
            reasoning=f"{action} advances the validated target.",
            reference_ids=[source_id],
        )
        for (
            priority,
            action,
            ticker,
            company_name,
            current_allocation,
            target_allocation,
            quantity,
            market_price,
            estimated_amount,
            instruction,
            source_id,
        ) in [
            (
                1,
                "BUY_MORE",
                TICKERS[0],
                COMPANY_NAMES[0],
                0.5,
                0.52,
                3,
                100,
                300,
                "BUY 3 additional whole shares.",
                SOURCE_IDS[0],
            ),
            (
                2,
                "BUY_MORE",
                TICKERS[2],
                COMPANY_NAMES[2],
                0.2,
                0.2,
                1,
                100,
                100,
                "BUY 1 additional whole share.",
                SOURCE_IDS[2],
            ),
            (
                3,
                "HOLD",
                TICKERS[1],
                COMPANY_NAMES[1],
                0.3,
                0.28,
                None,
                120,
                None,
                "HOLD the current 5 whole shares.",
                SOURCE_IDS[1],
            ),
        ]
    ]
    plan = (
        models_review.PortfolioReviewActionPlan(
            plan_type="Growth",
            budget=total_budget(),
            cash_ledger=models_review.PortfolioReviewCashLedger(
                new_money_budget=500,
                estimated_sale_proceeds=0,
                purchase_spend=400,
                unallocated_cash=100,
            ),
            summary="Buy the underweight positions and retain unallocated cash.",
            actions=actions,
        )
        if action_plan
        else None
    )
    return models_review.PortfolioReview(
        as_of=datetime(2026, 8, 23, tzinfo=UTC),
        review_status="Complete",
        strategy="LongTerm",
        country="US",
        investor_theme="Long-term growth. Total budget USD 500.",
        snapshot=snapshot(),
        budget=total_budget(),
        summary="The portfolio has strong quality exposure with manageable concentration risk.",
        strengths=[
            models_review.PortfolioReviewStrength(
                title="Durable platforms",
                analysis="The current holdings provide established platform exposure.",
                affected_tickers=["NASDAQ:AAPL", "NASDAQ:MSFT"],
                confidence=85,
                data_gaps=[],
                reference_ids=SOURCE_IDS[:2],
            )
        ],
        risks=[
            models_review.PortfolioReviewRisk(
                level="Medium",
                risk="Technology concentration can amplify correlated drawdowns.",
                impact="A sector-wide repricing could affect all three holdings.",
                mitigation="Direct new cash according to the validated target and monitor concentration.",
                affected_tickers=TICKERS,
                confidence=80,
                data_gaps=[],
                reference_ids=list(SOURCE_IDS),
            )
        ],
        holding_reviews=holding_items,
        target_portfolio=target_items,
        target_turnover=0.02,
        rebalance_requested=False,
        rebalance_recommended="NO",
        major_rebalance_reasons=[],
        action_plan=plan,
        overall_data_quality="High",
        data_gaps=[],
        validation_warnings=[],
        references=_references(),
    )

# Run with the following command from the parent company:
# $ python -m qnd.qnd_portfolio_plan

import asyncio

from rich import console as rich_console
from rich import panel as rich_panel
from rich import table as rich_table
from rich import text as rich_text

from app.models import ai as models_ai
from app.models import ai_portfolio_review as models_review
from app.models import ai_portfolio_spotlight as models_spotlight
from app.models import portfolio as models_portfolio
from app.services import msai_review_portfolio as review_portfolio_service
from app.services import msai_spotlight_portfolio as spotlight_portfolio_service


def _print_details(
    title: str,
    rows: list[tuple[str, str]],
    *,
    console: rich_console.Console,
    border_style: str = "cyan",
) -> None:
    details = rich_table.Table.grid(padding=(0, 2))
    details.add_column(style="bold", no_wrap=True)
    details.add_column()
    for label, value in rows:
        details.add_row(label, rich_text.Text(value, overflow="fold"))
    console.print(rich_panel.Panel(details, title=rich_text.Text(title), border_style=border_style))


def _print_holdings(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot | models_review.PortfolioReviewSnapshot,
    *,
    console: rich_console.Console,
) -> None:
    holdings = rich_table.Table(title=f"Holdings ({snapshot.currency})", header_style="bold cyan")
    holdings.add_column("Ticker")
    for heading in ("Units", "Price", "Value", "Weight"):
        holdings.add_column(heading, justify="right")
    holdings.add_column("Price source")
    for holding in snapshot.holdings:
        holdings.add_row(
            rich_text.Text(holding.ticker, overflow="fold"),
            f"{holding.num_shares:,}",
            f"{holding.market_price:,.2f}",
            f"{holding.market_value:,.2f}",
            f"{holding.current_allocation:.1%}",
            holding.price_source,
        )
    console.print(holdings)


def _print_sources(
    references: list[models_ai.ReferenceSource],
    *,
    console: rich_console.Console,
) -> None:
    console.rule("Sources", style="cyan")
    if not references:
        console.print("No cited sources.", style="dim")
        return

    sources = rich_table.Table(header_style="bold cyan", show_lines=True)
    sources.add_column("ID")
    sources.add_column("Source")
    sources.add_column("Attribution")
    for reference in references:
        published = (
            reference.published_at.isoformat(sep=" ", timespec="seconds") if reference.published_at else "Unknown"
        )
        source = rich_text.Text(
            "\n".join(
                (
                    reference.title,
                    f"{reference.publisher} ({reference.source_type})",
                    str(reference.url),
                    f"Published: {published}",
                    f"Accessed: {reference.accessed_at.isoformat(sep=' ', timespec='seconds')}",
                )
            ),
            overflow="fold",
        )
        sources.add_row(
            rich_text.Text(reference.id, overflow="fold"),
            source,
            rich_text.Text(
                "Verified" if reference.is_verified else "Unverified",
                style="green" if reference.is_verified else "yellow",
            ),
        )
    console.print(sources)


def print_analysis(
    analysis: models_spotlight.PortfolioSpotlightAnalysis,
    *,
    console: rich_console.Console | None = None,
) -> None:
    """Display a portfolio spotlight as a human-readable terminal report.

    Args:
        analysis: Validated spotlight with portfolio valuations, ranked risks,
            actions, data gaps, warnings, and cited sources.
        console: Output console; defaults to the current terminal.

    Returns:
        None.

    Notes:
        Empty portfolios and results without material risks are stated
        explicitly. Source attribution status is retained, and result text is
        displayed literally rather than interpreted as formatting markup.
    """
    if console is None:
        console = rich_console.Console()

    summary = rich_table.Table.grid(padding=(0, 2))
    summary.add_column(style="bold")
    summary.add_column()
    summary.add_row("As of", analysis.as_of.isoformat(sep=" ", timespec="seconds"))
    summary.add_row(
        "Status",
        "Complete with warnings" if analysis.analysis_status == "CompleteWithWarnings" else "Complete",
    )
    summary.add_row("Data quality", analysis.overall_data_quality)
    summary.add_row(
        "Rebalance recommended",
        rich_text.Text(
            analysis.rebalance_recommended, style="yellow" if analysis.rebalance_recommended == "YES" else "green"
        ),
    )
    snapshot = analysis.snapshot
    if snapshot is not None:
        summary.add_row("Country", snapshot.country)
        summary.add_row("Snapshot as of", snapshot.as_of.isoformat(sep=" ", timespec="seconds"))
        summary.add_row("Portfolio value", f"{snapshot.currency} {snapshot.total_market_value:,.2f}")
    console.print(rich_panel.Panel(summary, title="Portfolio Spotlight", border_style="cyan"))

    if snapshot is not None:
        _print_holdings(snapshot, console=console)
    else:
        console.print("No active holdings to analyze.", style="yellow")

    console.rule("Portfolio risks", style="cyan")
    timing_labels = {
        "AsSoonAsPossibleWithinOneWeek": "As soon as possible, within one week",
        "WithinOneToTwoWeeks": "Within one to two weeks",
        "Monitor": "Monitor",
    }
    risk_colors = {"Critical": "red", "High": "yellow", "Medium": "cyan"}
    for risk in analysis.risks:
        details = rich_table.Table.grid(padding=(0, 2))
        details.add_column(style="bold", no_wrap=True)
        details.add_column()
        for label, value in (
            ("Risk", risk.risk),
            ("Action", risk.action),
            ("Timing", timing_labels[risk.action_timing]),
            ("Affected", ", ".join(risk.affected_tickers)),
            ("Confidence", f"{risk.confidence}%"),
            ("Rebalance", "YES" if risk.requires_rebalance else "NO"),
            ("References", ", ".join(risk.reference_ids) or "None"),
        ):
            details.add_row(label, rich_text.Text(value, overflow="fold"))
        if risk.data_gaps:
            details.add_row("Data gaps", rich_text.Text("\n".join(f"- {gap}" for gap in risk.data_gaps)))
        console.print(
            rich_panel.Panel(
                details,
                title=f"{risk.rank}. {risk.level} risk",
                border_style=risk_colors[risk.level],
            )
        )
    if not analysis.risks:
        console.print(
            "No risks assessed." if analysis.portfolio_empty else "No material risks reported.",
            style="yellow" if analysis.portfolio_empty else "green",
        )

    for heading, entries in (
        ("Snapshot data gaps", snapshot.data_gaps if snapshot is not None else []),
        ("Data gaps", analysis.data_gaps),
        ("Validation warnings", analysis.validation_warnings),
    ):
        if entries:
            console.rule(heading, style="yellow")
            for entry in entries:
                console.print(rich_text.Text(f"- {entry}"))

    _print_sources(analysis.references, console=console)


def print_review_analysis(
    analysis: models_review.PortfolioReview,
    *,
    console: rich_console.Console | None = None,
) -> None:
    """Display a portfolio review as a human-readable terminal report.

    Args:
        analysis: Validated review with holdings, strengths, risks, targets,
            budget, optional actions, evidence limitations, and cited sources.
        console: Output console; defaults to the current terminal.

    Returns:
        None.

    Notes:
        Failed reviews display the safe error details without a financial
        report. For usable reviews, an omitted action plan is explained
        explicitly. Financial values retain their currency, allocations are
        percentages, and text is shown literally rather than as formatting markup.
    """
    if console is None:
        console = rich_console.Console()

    if analysis.review_status == "Failed":
        _print_details(
            "Portfolio Review - Failed",
            [
                ("As of", analysis.as_of.isoformat(sep=" ", timespec="seconds")),
                ("Error", analysis.error.code),
                ("Message", analysis.error.message),
            ],
            console=console,
            border_style="red",
        )
        return

    snapshot = analysis.snapshot
    currency = snapshot.currency
    _print_details(
        "Portfolio Review",
        [
            ("As of", analysis.as_of.isoformat(sep=" ", timespec="seconds")),
            ("Status", "Complete with warnings" if analysis.review_status == "CompleteWithWarnings" else "Complete"),
            ("Strategy", analysis.strategy),
            ("Country", analysis.country),
            ("Investor theme", analysis.investor_theme),
            ("Data quality", analysis.overall_data_quality),
            ("Snapshot as of", snapshot.as_of.isoformat(sep=" ", timespec="seconds")),
            ("Portfolio value", f"{currency} {snapshot.total_market_value:,.2f}"),
            ("Target turnover", f"{analysis.target_turnover:.1%}"),
            ("Rebalance requested", "YES" if analysis.rebalance_requested else "NO"),
            ("Rebalance recommended", analysis.rebalance_recommended),
            ("Summary", analysis.summary),
        ],
        console=console,
    )
    if analysis.major_rebalance_reasons:
        console.rule("Major rebalance reasons", style="yellow")
        for reason in analysis.major_rebalance_reasons:
            console.print(rich_text.Text(f"- {reason}"))

    budget = analysis.budget
    _print_details(
        "New-money budget",
        [
            ("Type", budget.budget_type),
            ("Amount", f"{budget.currency} {budget.amount:,.2f}" if budget.amount is not None else "Not provided"),
            ("Frequency", budget.frequency or "Unspecified"),
            ("Inferred", "YES" if budget.is_inferred else "NO"),
            ("Basis", budget.source_text or "Not provided"),
        ],
        console=console,
    )
    _print_holdings(snapshot, console=console)

    console.rule("Portfolio strengths", style="cyan")
    for index, strength in enumerate(analysis.strengths, start=1):
        _print_details(
            f"{index}. {strength.title}",
            [
                ("Analysis", strength.analysis),
                ("Affected", ", ".join(strength.affected_tickers)),
                ("Confidence", f"{strength.confidence}%"),
                ("References", ", ".join(strength.reference_ids)),
                ("Data gaps", "\n".join(f"- {gap}" for gap in strength.data_gaps) or "None"),
            ],
            console=console,
            border_style="green",
        )

    console.rule("Portfolio risks", style="cyan")
    risk_colors = {"Critical": "red", "High": "yellow", "Medium": "cyan", "Low": "dim"}
    for index, risk in enumerate(analysis.risks, start=1):
        _print_details(
            f"{index}. {risk.level} risk",
            [
                ("Risk", risk.risk),
                ("Impact", risk.impact),
                ("Mitigation", risk.mitigation),
                ("Affected", ", ".join(risk.affected_tickers)),
                ("Confidence", f"{risk.confidence}%"),
                ("References", ", ".join(risk.reference_ids)),
                ("Data gaps", "\n".join(f"- {gap}" for gap in risk.data_gaps) or "None"),
            ],
            console=console,
            border_style=risk_colors[risk.level],
        )

    console.rule("Holding reviews", style="cyan")
    for holding in analysis.holding_reviews:
        _print_details(
            f"{holding.ticker} - {holding.recommendation}",
            [
                ("Company", holding.company_name or "Unknown"),
                ("Role", holding.role),
                ("Current weight", f"{holding.current_allocation:.1%}"),
                ("Target weight", f"{holding.target_allocation:.1%}"),
                ("Exit reason", holding.exit_reason or "Not applicable"),
                ("Thesis", holding.thesis),
                ("Strengths", "\n".join(f"- {strength}" for strength in holding.strengths)),
                ("Risks", "\n".join(f"- {risk}" for risk in holding.risks)),
                ("Confidence", f"{holding.confidence}%"),
                ("References", ", ".join(holding.reference_ids)),
                ("Data gaps", "\n".join(f"- {gap}" for gap in holding.data_gaps) or "None"),
            ],
            console=console,
        )

    targets = rich_table.Table(title="Target portfolio", header_style="bold cyan", show_lines=True)
    targets.add_column("Ticker")
    targets.add_column("Current", justify="right")
    targets.add_column("Target", justify="right")
    targets.add_column("Role")
    for position in analysis.target_portfolio:
        targets.add_row(
            rich_text.Text(position.ticker, overflow="fold"),
            f"{position.current_allocation:.1%}",
            f"{position.target_allocation:.1%}",
            rich_text.Text(position.role, overflow="fold"),
        )
    console.print(targets)
    for position in analysis.target_portfolio:
        _print_details(
            f"Target: {position.ticker}",
            [
                ("Company", position.company_name or "Unknown"),
                ("Rationale", position.rationale),
                ("References", ", ".join(position.reference_ids)),
            ],
            console=console,
        )

    console.rule("Action plan", style="cyan")
    plan = analysis.action_plan
    if plan is None:
        console.print(
            "A major rebalance is recommended, but an executable plan was not requested (rebalance_plan=False).",
            style="yellow",
        )
    else:
        ledger = plan.cash_ledger
        _print_details(
            f"{plan.plan_type} plan",
            [
                ("Summary", plan.summary),
                ("New money", f"{currency} {ledger.new_money_budget:,.2f}"),
                ("Sale proceeds", f"{currency} {ledger.estimated_sale_proceeds:,.2f}"),
                ("Purchase spend", f"{currency} {ledger.purchase_spend:,.2f}"),
                ("Unallocated cash", f"{currency} {ledger.unallocated_cash:,.2f}"),
            ],
            console=console,
        )
        for action in plan.actions:
            _print_details(
                f"{action.priority}. {action.action} - {action.ticker}",
                [
                    ("Instruction", action.instruction),
                    ("Reasoning", action.reasoning),
                    ("Current weight", f"{action.current_allocation:.1%}"),
                    ("Target weight", f"{action.target_allocation:.1%}"),
                    ("Quantity", f"{action.quantity:,}" if action.quantity is not None else "Not applicable"),
                    (
                        "Verified price",
                        f"{currency} {action.market_price:,.2f}"
                        if action.market_price is not None
                        else "Not applicable",
                    ),
                    (
                        "Estimated amount",
                        f"{currency} {action.estimated_amount:,.2f}"
                        if action.estimated_amount is not None
                        else "Not applicable",
                    ),
                    ("References", ", ".join(action.reference_ids)),
                ],
                console=console,
            )

    for heading, entries in (
        ("Snapshot data gaps", snapshot.data_gaps),
        ("Data gaps", analysis.data_gaps),
        ("Validation warnings", analysis.validation_warnings),
    ):
        if entries:
            console.rule(heading, style="yellow")
            for entry in entries:
                console.print(rich_text.Text(f"- {entry}"))

    _print_sources(analysis.references, console=console)


async def spotlight_portfolio() -> None:
    """Print a risk spotlight for an illustrative Australian retirement portfolio."""
    country = "AU"

    portfolio = [
        models_portfolio.PortfolioHolding(ticker="ASX:VAS", num_shares=100, avg_price=100.0),
        models_portfolio.PortfolioHolding(ticker="ASX:VGS", num_shares=100, avg_price=120.0),
        models_portfolio.PortfolioHolding(ticker="ASX:VHY", num_shares=200, avg_price=70.0),
        models_portfolio.PortfolioHolding(ticker="ASX:IAF", num_shares=200, avg_price=100.0),
        models_portfolio.PortfolioHolding(ticker="ASX:AAA", num_shares=200, avg_price=50.0),
    ]

    portfolio_goals = "Retirement, hold long-term - 80% focus on income generation, 20% focus on growth."

    analysis = await spotlight_portfolio_service.ai_spotlight_portfolio(
        country=country,
        portfolio=portfolio,
        investor_theme=portfolio_goals,
    )
    print_analysis(analysis)


async def review_portfolio() -> None:
    """Print a full review of an illustrative bank-heavy Australian retirement portfolio."""
    country = "AU"

    portfolio = [
        models_portfolio.PortfolioHolding(ticker="ASX:CBA", num_shares=100, avg_price=120.0),
        models_portfolio.PortfolioHolding(ticker="ASX:NAB", num_shares=200, avg_price=30.0),
        models_portfolio.PortfolioHolding(ticker="ASX:WBC", num_shares=200, avg_price=25.0),
        models_portfolio.PortfolioHolding(ticker="ASX:ANZ", num_shares=200, avg_price=25.0),
        models_portfolio.PortfolioHolding(ticker="ASX:MQG", num_shares=50, avg_price=180.0),
        models_portfolio.PortfolioHolding(ticker="ASX:QBE", num_shares=300, avg_price=15.0),
    ]

    portfolio_goals = "Retirement, hold long-term - 50% focus on income generation, 50% focus on growth."

    analysis = await review_portfolio_service.ai_review_portfolio(
        country=country,
        portfolio=portfolio,
        investor_theme=portfolio_goals,
    )
    print_review_analysis(analysis)


async def main() -> None:
    # await spotlight_portfolio()
    await review_portfolio()


if __name__ == "__main__":
    asyncio.run(main())

"""Shared private financial evidence for focused Spotlight and thorough Review."""

from __future__ import annotations

import asyncio
import collections.abc
import concurrent.futures
import datetime
import logging
import math
import numbers
import typing

import pandas
import pydantic

from ..models import ai as models_ai
from ..models import ai_portfolio_review as models_review
from ..models import ai_portfolio_spotlight as models_spotlight
from ..models import portfolio as models_portfolio
from ..utils import cache, conv
from . import stocks

_Weight = typing.Annotated[float, pydantic.Field(ge=0, le=1, allow_inf_nan=False)]
_CACHE_VERSION = "financial-evidence-v2"
_CACHE_TTL = 60 * 60


class _HistoryMetrics(models_ai.StrictAIModel):
    """Statistics from daily split/distribution-adjusted closing prices."""

    annualized_volatility: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    maximum_drawdown: float | None = pydantic.Field(default=None, ge=-1, le=0, allow_inf_nan=False)
    trailing_distributions_per_unit: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    observations: int = 0
    history_start: str | None = None
    history_end: str | None = None
    daily_returns: dict[str, float] = pydantic.Field(default_factory=dict, exclude=True)
    data_gaps: list[str] = pydantic.Field(default_factory=list)


class _HoldingFinancialData(_HistoryMetrics):
    """Provider facts; expenses retain raw units and missing exposures stay unknown."""

    ticker: str
    provider_symbol: str | None = None
    quote_type: str | None = None
    issuer_country: str | None = None
    sector: str | None = None
    industry: str | None = None
    annual_expense_ratio: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    bond_duration_years: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    asset_classes: dict[str, _Weight] = pydantic.Field(default_factory=dict)
    sector_weights: dict[str, _Weight] = pydantic.Field(default_factory=dict)
    top_holdings: dict[str, _Weight] = pydantic.Field(default_factory=dict)
    bond_ratings: dict[str, _Weight] = pydantic.Field(default_factory=dict)


class _FinancialFact(models_ai.StrictAIModel):
    """Application-owned evidence usable without an AI-generated source citation."""

    id: str
    description: str
    value: float | None = pydantic.Field(default=None, allow_inf_nan=False)
    unit: str
    affected_tickers: list[str]


class _PortfolioScenario(models_ai.StrictAIModel):
    """An illustrative assumption, not a forecast or a probability estimate."""

    id: str
    assumption: str
    affected_tickers: list[str]
    evaluated_allocation: _Weight
    portfolio_value_change: float | None = pydantic.Field(default=None, allow_inf_nan=False)
    annual_income_change: float | None = pydantic.Field(default=None, allow_inf_nan=False)
    data_gaps: list[str] = pydantic.Field(default_factory=list)


class _Correlation(models_ai.StrictAIModel):
    left_ticker: str
    right_ticker: str
    coefficient: float = pydantic.Field(ge=-1, le=1, allow_inf_nan=False)
    observations: int = pydantic.Field(ge=60)


class _PortfolioFinancialEvidence(models_ai.StrictAIModel):
    """Private, bounded financial context; no raw histories reach the AI prompts."""

    as_of: datetime.datetime
    holdings: list[_HoldingFinancialData]
    allocation_hhi: float = pydantic.Field(gt=0, le=1, allow_inf_nan=False)
    effective_holdings: float = pydantic.Field(ge=1, allow_inf_nan=False)
    annualized_volatility: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    maximum_drawdown: float | None = pydantic.Field(default=None, ge=-1, le=0, allow_inf_nan=False)
    historical_distribution_income: float | None = pydantic.Field(default=None, ge=0, allow_inf_nan=False)
    distribution_coverage: _Weight
    asset_class_exposures: dict[str, _Weight]
    sector_exposures: dict[str, _Weight]
    known_underlying_exposures: dict[str, _Weight]
    correlations: list[_Correlation]
    facts: list[_FinancialFact]
    scenarios: list[_PortfolioScenario]
    data_gaps: list[str]
    daily_returns_by_ticker: dict[str, dict[str, float]] = pydantic.Field(default_factory=dict, exclude=True)


def _nonnegative_number(value: object) -> float | None:
    """Return a finite non-negative numeric value, or None for missing/invalid data.

    Args:
        value: Provider data; booleans and numeric strings are not numbers.

    Returns:
        A float, including a genuine zero, or None without inventing a value.
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _weights(value: object) -> dict[str, float]:
    """Read fractional provider weights without normalizing incomplete coverage.

    Args:
        value: A mapping of names to weights between zero and one.

    Returns:
        Valid named weights. Invalid entries are ignored; a valid-entry total
        above one (apart from 1e-6 rounding tolerance) rejects the entire mapping.
        Unknown residual exposure is not filled or redistributed.
    """
    if not isinstance(value, collections.abc.Mapping):
        return {}
    result = {}
    for name, weight in value.items():
        number = _nonnegative_number(weight)
        if isinstance(name, str) and name.strip() and number is not None and number <= 1:
            result[name.strip()[:200]] = number
    return result if sum(result.values()) <= 1 + 1e-6 else {}


def _history_metrics(
    history: pandas.DataFrame,
    *,
    as_of: datetime.datetime,
) -> _HistoryMetrics:
    """Summarize daily total-return history and reported trailing distributions.

    Args:
        history: Daily bars with a date index and an already split/distribution-
            adjusted Close column, as returned by auto_adjust=True. Dividends and
            Stock Splits are optional provider action columns.
        as_of: Cutoff date; later observations are ignored.

    Returns:
        Sample daily volatility annualized with 252 trading days when at least
        60 returns exist, peak-to-trough drawdown when two valid prices exist,
        and trailing-365-day distributions only with a full year's coverage.
        Distributions are unavailable when a trailing-year split makes per-unit
        comparability uncertain or observations end more than seven calendar
        days before the cutoff. Invalid prices/distributions, including booleans,
        and missing columns produce gaps, never invented zero metrics.
        Trading-date labels are preserved.
    """
    gaps = []
    if history.empty or "Close" not in history:
        return _HistoryMetrics(data_gaps=["Adjusted total-return history is unavailable."])
    frame = history.copy()
    try:
        frame.index = pandas.DatetimeIndex(pandas.to_datetime(frame.index))
    except TypeError, ValueError:
        return _HistoryMetrics(data_gaps=["Daily history has invalid trading dates."])
    frame = frame.loc[~frame.index.isna()].sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    frame = frame.loc[frame.index.date <= as_of.date()]
    if frame.empty:
        return _HistoryMetrics(data_gaps=["No adjusted historical observations are available at the cutoff."])
    prices = pandas.to_numeric(frame["Close"], errors="coerce")
    prices = prices.where(
        (prices > 0) & (prices < math.inf) & ~frame["Close"].map(lambda value: isinstance(value, bool))
    )
    if prices.isna().any():
        gaps.append("Missing or invalid adjusted prices limit historical risk estimates.")
    valid_prices = prices.dropna()
    returns = prices.pct_change(fill_method=None).replace([math.inf, -math.inf], math.nan).dropna()
    volatility = float(returns.std(ddof=1) * math.sqrt(252)) if len(returns) >= 60 else None
    if volatility is None:
        gaps.append("At least 60 daily returns are required for annualized volatility.")
    drawdown = float((valid_prices / valid_prices.cummax() - 1).min()) if len(valid_prices) >= 2 else None
    if drawdown is None:
        gaps.append("At least two valid adjusted prices are required for historical drawdown.")

    trailing_distributions = None
    cutoff = as_of.date() - datetime.timedelta(days=365)
    stale = frame.empty or (as_of.date() - frame.index[-1].date()).days > 7
    if stale and not frame.empty:
        gaps.append("Historical observations end more than seven calendar days before the cutoff.")
    if frame.empty or frame.index[0].date() > cutoff or "Dividends" not in frame or stale:
        gaps.append("A complete year of reported distributions is unavailable.")
    else:
        trailing = frame.loc[frame.index.date > cutoff]
        dividends = pandas.to_numeric(trailing["Dividends"], errors="coerce")
        dividends = dividends.where(~trailing["Dividends"].map(lambda value: isinstance(value, bool)))
        splits = (
            pandas.to_numeric(trailing["Stock Splits"], errors="coerce").fillna(0)
            if "Stock Splits" in trailing
            else pandas.Series(0, index=trailing.index)
        )
        if (splits != 0).any():
            gaps.append("A trailing-year stock split makes distribution-per-unit comparability uncertain.")
        elif dividends.isna().any() or not ((dividends >= 0) & (dividends < math.inf)).all():
            gaps.append("Reported distribution amounts are incomplete or invalid.")
        else:
            trailing_distributions = float(dividends.sum())
    return _HistoryMetrics(
        annualized_volatility=volatility,
        maximum_drawdown=drawdown,
        trailing_distributions_per_unit=trailing_distributions,
        observations=len(returns),
        history_start=valid_prices.index[0].date().isoformat() if not valid_prices.empty else None,
        history_end=valid_prices.index[-1].date().isoformat() if not valid_prices.empty else None,
        daily_returns={index.date().isoformat(): float(value) for index, value in returns.items()},
        data_gaps=gaps,
    )


def _load_holding_data(
    holding: models_portfolio.PortfolioVerifiedHolding,
    *,
    include_history: bool = True,
) -> _HoldingFinancialData:
    """Obtain available financial details for one already verified holding.

    Args:
        holding: Canonical position and its verified trading currency.
        include_history: Include adjusted history and distributions; false
            requests metadata only.

    Returns:
        Daily adjusted-history metrics, reported fund look-through, sector,
        industry, fees, and bond details where available. Metadata-only providers
        remain supported without extra network requests. Provider failures,
        incomplete fund holdings, and unknown underlying geography/FX are gaps;
        fund domicile and trading currency are not underlying exposures. Missing
        or non-string underlying identifiers are ignored, never invented.
        Expense ratios retain provider-reported units pending issuer confirmation.
    """
    data = _HoldingFinancialData(ticker=holding.ticker)
    try:
        resolved = stocks.resolve_symbol(holding.ticker)
    except Exception as exc:
        logging.warning("Portfolio financial enrichment unavailable for %r (%s).", holding.ticker, type(exc).__name__)
        data.data_gaps.append(f"Financial market data is unavailable for {holding.ticker}.")
        return data
    if resolved.normalized_symbol != holding.ticker or resolved.currency != holding.currency:
        data.data_gaps.append(
            f"Market identity or currency changed for {holding.ticker}; financial enrichment was skipped."
        )
        return data
    data.provider_symbol = resolved.symbol
    data.quote_type = resolved.quote_type
    if resolved.quote_type == "EQUITY":
        data.asset_classes = {"stockPosition": 1}
        data.top_holdings = {resolved.symbol: 1}
    provider = resolved._provider
    if provider is None:
        data.data_gaps.append(f"Detailed financial data is unavailable for {holding.ticker}.")
        if resolved.quote_type in {"ETF", "MUTUALFUND"}:
            data.data_gaps.append(
                f"Underlying asset, geographic, FX, and duration exposure is unknown for {holding.ticker}."
            )
        return data

    try:
        info = dict(provider.info or {})
        data.issuer_country = conv.country_to_iso2(str(info.get("country") or "")) or None
        data.sector = str(info.get("sector") or "").strip()[:200] or None
        data.industry = str(info.get("industry") or "").strip()[:200] or None
        data.annual_expense_ratio = _nonnegative_number(info.get("annualReportExpenseRatio"))
        if resolved.quote_type == "EQUITY" and data.sector:
            data.sector_weights = {data.sector.casefold().replace("_", " "): 1}
    except Exception as exc:
        logging.warning("Portfolio issuer metadata unavailable for %r (%s).", holding.ticker, type(exc).__name__)
        data.data_gaps.append(f"Issuer and sector metadata is unavailable for {holding.ticker}.")
    if include_history:
        try:
            metrics = _history_metrics(
                provider.history(period="3y", interval="1d", auto_adjust=True, actions=True, timeout=20),
                as_of=datetime.datetime.now(datetime.UTC),
            )
            data = _HoldingFinancialData.model_validate(
                {
                    **data.model_dump(),
                    **metrics.model_dump(),
                    "daily_returns": metrics.daily_returns,
                    "data_gaps": [*data.data_gaps, *metrics.data_gaps],
                }
            )
        except Exception as exc:
            logging.warning("Portfolio adjusted history unavailable for %r (%s).", holding.ticker, type(exc).__name__)
            data.data_gaps.append(
                f"Adjusted historical returns and distributions are unavailable for {holding.ticker}."
            )

    if resolved.quote_type in {"ETF", "MUTUALFUND"}:
        data.data_gaps.append(
            f"Underlying geographic and FX exposure for {holding.ticker} needs issuer evidence; "
            "fund domicile and trading currency do not establish it."
        )
        try:
            fund = provider.funds_data
            data.asset_classes = _weights(fund.asset_classes)
            data.sector_weights = _weights(
                {
                    name.casefold().replace("_", " "): weight
                    for name, weight in fund.sector_weightings.items()
                    if isinstance(name, str)
                }
            )
            top = fund.top_holdings
            if "Holding Percent" in top:
                data.top_holdings = _weights(
                    {
                        symbol.strip().upper(): weight
                        for symbol, weight in top["Holding Percent"].items()
                        if isinstance(symbol, str) and symbol.strip()
                    }
                )
            data.bond_ratings = _weights(fund.bond_ratings)
            bond = fund.bond_holdings
            if "Duration" in bond.index and resolved.symbol in bond.columns:
                data.bond_duration_years = _nonnegative_number(bond.loc["Duration", resolved.symbol])
            if sum(data.top_holdings.values()) < 1 - 1e-6:
                data.data_gaps.append(
                    f"Fund look-through for {holding.ticker} is partial; known overlap is only a lower bound."
                )
            if sum(data.asset_classes.values()) < 1 - 1e-6:
                data.data_gaps.append(f"Asset-class coverage is incomplete for {holding.ticker}.")
        except Exception as exc:
            logging.warning("Portfolio fund look-through unavailable for %r (%s).", holding.ticker, type(exc).__name__)
            data.data_gaps.append(
                f"Fund holdings, asset classes, fees, or bond details are incomplete for {holding.ticker}."
            )
    return data


def _load_portfolio_data(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot | models_review.PortfolioReviewSnapshot,
    *,
    include_history: bool = True,
) -> list[_HoldingFinancialData]:
    """Fetch holding details with at most four workers, preserving snapshot order.

    Args:
        snapshot: Verified portfolio.
        include_history: Include historical evidence, or restrict collection to
            metadata for lightweight screening.

    Returns:
        One financial record per holding, including explicit unavailable-data
        records when a provider cannot supply enrichment.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(_load_holding_data, holding, include_history=include_history)
            for holding in snapshot.holdings
        ]
        return [future.result() for future in futures]


def _stress_scenarios(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot | models_review.PortfolioReviewSnapshot,
    holdings: list[_HoldingFinancialData],
) -> list[_PortfolioScenario]:
    """Calculate bounded illustrative stresses using only known asset exposures.

    Args:
        snapshot: Verified position values and weights.
        holdings: Available asset-class weights and reported bond durations.

    Returns:
        Equity-price -20%, bond-yield +100bp, and cash-yield -100bp scenarios.
        Bond price changes use the first-order duration approximation; cash
        income assumes full rate pass-through and unchanged balances. Missing
        asset weights or duration remain explicitly unknown. Other assets are
        held unchanged; these assumptions are not predictions or action signals.
    """
    by_ticker = {holding.ticker: holding for holding in holdings}
    equity_value = 0.0
    cash_value = 0.0
    bond_effect = 0.0
    equity_weight = 0.0
    cash_weight = 0.0
    duration_weight = 0.0
    missing_asset_weight = 0.0
    missing_duration_weight = 0.0
    equity_tickers, bond_tickers, cash_tickers = [], [], []
    for position in snapshot.holdings:
        data = by_ticker.get(position.ticker)
        assets = data.asset_classes if data else {}
        missing_asset_weight += position.current_allocation * max(0, 1 - sum(assets.values()))
        equity = assets.get("stockPosition", 0)
        cash = assets.get("cashPosition", 0)
        bond = assets.get("bondPosition", 0)
        if equity:
            equity_tickers.append(position.ticker)
            equity_value += position.market_value * equity
            equity_weight += position.current_allocation * equity
        if cash:
            cash_tickers.append(position.ticker)
            cash_value += position.market_value * cash
            cash_weight += position.current_allocation * cash
        if bond:
            bond_tickers.append(position.ticker)
            if data.bond_duration_years is None:
                missing_duration_weight += position.current_allocation * bond
            else:
                bond_effect -= position.market_value * bond * data.bond_duration_years * 0.01
                duration_weight += position.current_allocation * bond
    missing_assets = missing_asset_weight > 1e-6
    asset_gaps = ["Unknown asset exposure is not included in this partial stress."] if missing_assets else []
    bond_gaps = [*asset_gaps, "Duration stress excludes convexity, coupon income, and credit-spread changes."]
    if missing_duration_weight > 1e-6:
        bond_gaps.append("Missing bond duration prevents assessment of part or all of the rate exposure.")
    return [
        _PortfolioScenario(
            id="equity-price-down",
            assumption="Illustrative equity prices -20%; other assets unchanged; not a forecast.",
            affected_tickers=equity_tickers,
            evaluated_allocation=min(1, equity_weight),
            portfolio_value_change=-0.2 * equity_value if equity_weight or not missing_assets else None,
            data_gaps=asset_gaps,
        ),
        _PortfolioScenario(
            id="bond-yield-up",
            assumption="Illustrative bond yields +100bp, with first-order reported duration; not a forecast.",
            affected_tickers=bond_tickers,
            evaluated_allocation=min(1, duration_weight),
            portfolio_value_change=(
                bond_effect if duration_weight or (not missing_assets and missing_duration_weight <= 1e-6) else None
            ),
            data_gaps=bond_gaps,
        ),
        _PortfolioScenario(
            id="cash-yield-down",
            assumption="Illustrative cash yield -100bp with full pass-through and unchanged balances; not a forecast.",
            affected_tickers=cash_tickers,
            evaluated_allocation=min(1, cash_weight),
            annual_income_change=-0.01 * cash_value if cash_weight or not missing_assets else None,
            data_gaps=[*asset_gaps, "Actual cash-yield pass-through, fees, and future balances are unknown."],
        ),
    ]


def _portfolio_evidence(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot | models_review.PortfolioReviewSnapshot,
    holdings: list[_HoldingFinancialData],
) -> _PortfolioFinancialEvidence:
    """Combine available financial facts without treating unknown exposure as zero.

    Args:
        snapshot: Verified portfolio values and allocations.
        holdings: Financial records with unique tickers from the snapshot.

    Returns:
        Allocation concentration, known weighted look-through, historical
        distribution income only with complete coverage, illustrative stresses,
        and application-owned facts. Portfolio return statistics require at
        least 60 common daily returns across every holding and use constant
        current weights, not the investor's realized trading history.
        At most 20 strongest absolute correlations are retained. Partial fund
        holdings are lower-bound exposure, not proof of full diversification.
        Expense values retain provider-reported units, with explicit issuer-
        confirmation gaps rather than assumed percentage or fractional units.

    Raises:
        ValueError: If financial records have unknown or duplicate tickers.
    """
    known_tickers = {holding.ticker for holding in snapshot.holdings}
    supplied_tickers = [holding.ticker for holding in holdings]
    if len(supplied_tickers) != len(set(supplied_tickers)) or set(supplied_tickers) - known_tickers:
        raise ValueError("Financial records must have unique verified-portfolio tickers.")
    by_ticker = {holding.ticker: holding for holding in holdings}
    hhi = min(1, sum(holding.current_allocation**2 for holding in snapshot.holdings))
    asset_exposures, sector_exposures, underlying_exposures = {}, {}, {}
    facts = [
        _FinancialFact(
            id="portfolio:allocation-hhi",
            description="Holding-level allocation concentration; ETF look-through may reveal additional overlap.",
            value=hhi,
            unit="fraction",
            affected_tickers=sorted(known_tickers),
        )
    ]
    data_gaps = []
    distribution_income = 0.0
    distribution_coverage = 0.0
    for position in snapshot.holdings:
        data = by_ticker.get(position.ticker, _HoldingFinancialData(ticker=position.ticker))
        data_gaps.extend(f"{position.ticker}: {gap}" for gap in data.data_gaps)
        for name, value, unit in (
            ("allocation", position.current_allocation, "fraction"),
            ("market-value", position.market_value, snapshot.currency),
            ("allocation-drift", position.allocation_drift, "fraction"),
            ("annualized-volatility", data.annualized_volatility, "fraction"),
            ("historical-drawdown", data.maximum_drawdown, "fraction"),
            ("trailing-distributions-per-unit", data.trailing_distributions_per_unit, snapshot.currency),
            ("annual-expense-ratio", data.annual_expense_ratio, "provider-reported"),
            ("bond-duration", data.bond_duration_years, "years"),
        ):
            if value is not None:
                facts.append(
                    _FinancialFact(
                        id=f"{position.ticker}:{name}",
                        description=f"{position.ticker} {name}; market data or a deterministic portfolio calculation.",
                        value=value,
                        unit=unit,
                        affected_tickers=[position.ticker],
                    )
                )
        if data.annual_expense_ratio is not None:
            data_gaps.append(
                f"Expense-ratio units for {position.ticker} need issuer confirmation before percentage interpretation."
            )
        for name, value in (("sector", data.sector), ("industry", data.industry)):
            if value:
                facts.append(
                    _FinancialFact(
                        id=f"{position.ticker}:{name}",
                        description=f"{position.ticker} issuer {name}: {value}.",
                        unit="provider-metadata",
                        affected_tickers=[position.ticker],
                    )
                )
        for exposures, weights in (
            (asset_exposures, data.asset_classes),
            (sector_exposures, data.sector_weights),
            (underlying_exposures, data.top_holdings),
        ):
            for name, weight in weights.items():
                exposures[name] = min(1, exposures.get(name, 0) + position.current_allocation * weight)
        if data.trailing_distributions_per_unit is not None:
            distribution_income += position.num_shares * data.trailing_distributions_per_unit
            distribution_coverage += position.current_allocation
    for kind, exposures, field in (
        ("asset-class", asset_exposures, "asset_classes"),
        ("sector", sector_exposures, "sector_weights"),
        ("underlying", underlying_exposures, "top_holdings"),
    ):
        for name, weight in exposures.items():
            if weight > 0:
                facts.append(
                    _FinancialFact(
                        id=f"portfolio:{kind}:{name}",
                        description=f"Known weighted portfolio {kind} exposure to {name}; partial data is a lower bound.",
                        value=weight,
                        unit="fraction",
                        affected_tickers=[
                            position.ticker
                            for position in snapshot.holdings
                            if position.ticker in by_ticker
                            and getattr(by_ticker[position.ticker], field).get(name, 0) > 0
                        ],
                    )
                )
        if sum(exposures.values()) < 1 - 1e-6:
            data_gaps.append(f"Known {kind} exposure is incomplete; missing exposure is not treated as zero.")
    if distribution_coverage < 1 - 1e-6:
        data_gaps.append("Incomplete distribution history prevents a whole-portfolio historical income estimate.")
    data_gaps.append(
        "Historical distributions do not establish future income or withdrawal coverage; spending needs are not inferred."
    )

    returns = pandas.DataFrame(
        {
            position.ticker: by_ticker[position.ticker].daily_returns if position.ticker in by_ticker else {}
            for position in snapshot.holdings
        },
        dtype=float,
    ).replace([math.inf, -math.inf], math.nan)
    aligned = returns.dropna().sort_index()
    portfolio_volatility = None
    portfolio_drawdown = None
    if len(aligned) >= 60:
        weights = pandas.Series({position.ticker: position.current_allocation for position in snapshot.holdings})
        portfolio_returns = aligned.mul(weights).sum(axis=1)
        portfolio_volatility = float(portfolio_returns.std(ddof=1) * math.sqrt(252))
        wealth = pandas.concat([pandas.Series([1.0]), (1 + portfolio_returns).cumprod()], ignore_index=True)
        portfolio_drawdown = float((wealth / wealth.cummax() - 1).min())
        facts.extend(
            [
                _FinancialFact(
                    id="portfolio:annualized-volatility",
                    description="Historical annualized volatility using constant current portfolio weights.",
                    value=portfolio_volatility,
                    unit="fraction",
                    affected_tickers=sorted(known_tickers),
                ),
                _FinancialFact(
                    id="portfolio:historical-drawdown",
                    description="Historical drawdown using constant current portfolio weights.",
                    value=portfolio_drawdown,
                    unit="fraction",
                    affected_tickers=sorted(known_tickers),
                ),
            ]
        )
    else:
        data_gaps.append(
            "At least 60 common daily returns across all holdings are needed for portfolio risk statistics."
        )
    correlations = []
    for index, left in enumerate(returns.columns):
        for right in returns.columns[index + 1 :]:
            pair = returns[[left, right]].dropna()
            if len(pair) >= 60 and (pair.std(ddof=1) > 0).all():
                coefficient = float(pair[left].corr(pair[right]))
                if math.isfinite(coefficient):
                    correlations.append(
                        _Correlation(
                            left_ticker=left,
                            right_ticker=right,
                            coefficient=max(-1, min(1, coefficient)),
                            observations=len(pair),
                        )
                    )
    correlations.sort(key=lambda pair: (-abs(pair.coefficient), pair.left_ticker, pair.right_ticker))
    data_gaps.append(
        "Historical risk statistics use constant current weights and local trading-date alignment, "
        "not realized investor returns or synchronized international closing times."
    )
    scenarios = _stress_scenarios(snapshot, holdings)
    for scenario in scenarios:
        value = (
            scenario.portfolio_value_change
            if scenario.portfolio_value_change is not None
            else scenario.annual_income_change
        )
        if value is not None and scenario.affected_tickers:
            facts.append(
                _FinancialFact(
                    id=f"scenario:{scenario.id}",
                    description=scenario.assumption,
                    value=value,
                    unit=snapshot.currency,
                    affected_tickers=scenario.affected_tickers,
                )
            )
    return _PortfolioFinancialEvidence(
        as_of=datetime.datetime.now(datetime.UTC).replace(minute=0, second=0, microsecond=0),
        holdings=[
            by_ticker.get(position.ticker, _HoldingFinancialData(ticker=position.ticker)).model_copy(
                update={"daily_returns": {}}
            )
            for position in snapshot.holdings
        ],
        allocation_hhi=hhi,
        effective_holdings=1 / hhi,
        annualized_volatility=portfolio_volatility,
        maximum_drawdown=portfolio_drawdown,
        historical_distribution_income=distribution_income if distribution_coverage >= 1 - 1e-6 else None,
        distribution_coverage=min(1, distribution_coverage),
        asset_class_exposures=asset_exposures,
        sector_exposures=sector_exposures,
        known_underlying_exposures=underlying_exposures,
        correlations=correlations[:20],
        facts=facts,
        scenarios=scenarios,
        data_gaps=list(dict.fromkeys(data_gaps)),
        daily_returns_by_ticker={holding.ticker: holding.daily_returns for holding in holdings},
    )


async def enrich_portfolio(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot | models_review.PortfolioReviewSnapshot,
) -> _PortfolioFinancialEvidence:
    """Return best-effort private financial evidence for a verified portfolio.

    Args:
        snapshot: Verified holdings and market country.

    Returns:
        Financial facts, known exposures, historical statistics, illustrative
        stresses, and explicit data gaps. Blocking market work is offloaded;
        validated results use timestamp-hour cache identities and a one-hour TTL.

    Raises:
        RuntimeError: If a cached evidence record is invalid.
    """
    cache_key = cache.generate_hourly_key(
        _CACHE_VERSION,
        snapshot.model_copy(
            update={
                "as_of": snapshot.as_of.astimezone(datetime.UTC).replace(minute=0, second=0, microsecond=0),
            }
        ).model_dump_json(),
    )
    cached = await cache.get(cache_key)
    if cached is not None:
        try:
            return _PortfolioFinancialEvidence.model_validate(cached)
        except (TypeError, pydantic.ValidationError) as exc:
            raise RuntimeError("Portfolio financial evidence cache contains an invalid value.") from exc
    holdings = await asyncio.to_thread(_load_portfolio_data, snapshot)
    evidence = _portfolio_evidence(snapshot, holdings)
    await cache.set(
        cache_key,
        {**evidence.model_dump(mode="json"), "daily_returns_by_ticker": evidence.daily_returns_by_ticker},
        ttl=_CACHE_TTL,
    )
    return evidence


async def screen_portfolio(
    snapshot: models_spotlight.PortfolioSpotlightSnapshot,
) -> _PortfolioFinancialEvidence:
    """Screen verified positions using current metadata, without fetching histories.

    Args:
        snapshot: Verified holdings and market country.

    Returns:
        Concentration, available issuer/fund exposures and explicitly limited
        financial context. No historical-return or distribution-history requests
        are made. Results are cached for one hour independently of deep evidence.
    """
    cache_key = cache.generate_hourly_key(
        f"{_CACHE_VERSION}:screen",
        snapshot.model_copy(
            update={
                "as_of": snapshot.as_of.astimezone(datetime.UTC).replace(minute=0, second=0, microsecond=0),
            }
        ).model_dump_json(),
    )
    cached = await cache.get(cache_key)
    if cached is not None:
        try:
            return _PortfolioFinancialEvidence.model_validate(cached)
        except (TypeError, pydantic.ValidationError) as exc:
            raise RuntimeError("Portfolio screening cache contains an invalid value.") from exc
    holdings = await asyncio.to_thread(_load_portfolio_data, snapshot, include_history=False)
    evidence = _portfolio_evidence(snapshot, holdings)
    evidence.data_gaps.insert(
        0,
        "Lightweight screening does not assess complete holding theses, historical risk or income sustainability.",
    )
    await cache.set(cache_key, evidence.model_dump(mode="json"), ttl=_CACHE_TTL)
    return evidence


async def evaluate_target(
    snapshot: models_review.PortfolioReviewSnapshot,
    current_evidence: _PortfolioFinancialEvidence,
) -> _PortfolioFinancialEvidence:
    """Evaluate an aspirational target using verified prices and available histories.

    Args:
        snapshot: Hypothetical fully allocated target, not executed trades.
        current_evidence: Current-position evidence and internally retained returns.

    Returns:
        Comparable concentration, historical risk, distributions and illustrative
        stresses at target weights. Existing holding data is reused; only new
        securities need enrichment. Unknown evidence remains unknown. Historical
        metrics use constant target weights and are not forecasts or trade outcomes.
        Raw return series are never serialized into AI input.
    """
    key = cache.generate_hourly_key(
        f"{_CACHE_VERSION}:target",
        snapshot.model_copy(
            update={
                "as_of": snapshot.as_of.astimezone(datetime.UTC).replace(minute=0, second=0, microsecond=0),
            }
        ).model_dump_json(),
        current_evidence.model_dump_json(),
    )
    cached = await cache.get(key)
    if cached is not None:
        try:
            return _PortfolioFinancialEvidence.model_validate(cached)
        except (TypeError, pydantic.ValidationError) as exc:
            raise RuntimeError("Portfolio target evidence cache contains an invalid value.") from exc
    records = {
        holding.ticker: holding.model_copy(
            update={"daily_returns": current_evidence.daily_returns_by_ticker.get(holding.ticker, {})}
        )
        for holding in current_evidence.holdings
    }
    missing = [holding for holding in snapshot.holdings if holding.ticker not in records]
    if missing:
        additional = await asyncio.to_thread(_load_portfolio_data, snapshot.model_copy(update={"holdings": missing}))
        records.update((holding.ticker, holding) for holding in additional)
    evidence = _portfolio_evidence(snapshot, [records[holding.ticker] for holding in snapshot.holdings])
    await cache.set(
        key,
        {**evidence.model_dump(mode="json"), "daily_returns_by_ticker": evidence.daily_returns_by_ticker},
        ttl=_CACHE_TTL,
    )
    return evidence

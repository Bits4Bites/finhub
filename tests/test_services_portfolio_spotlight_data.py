"""Black-box cases derived from the private financial-evidence contracts."""

import datetime
import types
from unittest import mock

import pandas
import pytest

from app.models import ai_portfolio_spotlight as models_spotlight
from app.models import portfolio as models_portfolio
from app.services import portfolio_spotlight_data as service
from app.services import stocks

_AS_OF = datetime.datetime(2026, 12, 26, tzinfo=datetime.UTC)


def _snapshot(weights=(0.6, 0.4)):
    tickers = ("NASDAQ:AAPL", "NASDAQ:MSFT")[: len(weights)]
    return models_spotlight.PortfolioSpotlightSnapshot(
        as_of=_AS_OF,
        country="US",
        currency="USD",
        total_market_value=100,
        holdings=[
            models_portfolio.PortfolioVerifiedHolding(
                ticker=ticker,
                company_name=ticker,
                exchange="NASDAQ",
                currency="USD",
                num_shares=100 * weight,
                avg_price=0,
                market_price=1,
                price_source="MarketData",
                market_value=100 * weight,
                current_allocation=weight,
                target_allocation=None,
                allocation_drift=None,
                unrealized_profit_loss=None,
                tags=None,
            )
            for ticker, weight in zip(tickers, weights, strict=True)
        ],
        data_gaps=[],
    )


def _resolved(ticker="NASDAQ:AAPL", *, provider=None, quote_type="EQUITY"):
    exchange, symbol = ticker.split(":")
    return stocks.ResolvedSymbol(
        symbol=symbol,
        normalized_symbol=ticker,
        exchange=exchange,
        country="US",
        currency="USD",
        quote_type=quote_type,
        company_name=symbol,
        market_price=1,
        _provider=provider,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (True, None),
        ("2", None),
        (-1, None),
        (float("nan"), None),
        (float("inf"), None),
        (0, 0),
        (2.5, 2.5),
    ],
)
def test_numeric_evidence_distinguishes_unknown_from_reported_zero(value, expected):
    assert service._nonnegative_number(value) == expected


def test_weights_preserve_partial_coverage_and_reject_overallocated_data():
    assert service._weights({"Technology": 0.3, "unknown": None, "bad": 30}) == {"Technology": 0.3}
    assert service._weights({"Technology": 0.7, "Financials": 0.6}) == {}
    assert service._weights(None) == {}


def test_history_uses_adjusted_prices_for_drawdown_and_requires_sufficient_returns():
    dates = pandas.date_range("2026-10-01", periods=61, freq="D")
    result = service._history_metrics(
        pandas.DataFrame({"Close": [100.0] * 60 + [80.0]}, index=dates),
        as_of=_AS_OF,
    )

    assert result.maximum_drawdown == pytest.approx(-0.2)
    assert result.annualized_volatility is not None and result.annualized_volatility > 0
    assert result.trailing_distributions_per_unit is None

    sparse = service._history_metrics(pandas.DataFrame({"Close": [100, 90]}, index=dates[:2]), as_of=_AS_OF)
    assert sparse.maximum_drawdown == pytest.approx(-0.1)
    assert sparse.annualized_volatility is None
    assert sparse.data_gaps


def test_history_excludes_future_data_and_preserves_local_trading_dates():
    dates = pandas.DatetimeIndex(["2026-12-25", "2026-12-26", "2026-12-27"], tz="Australia/Sydney")
    result = service._history_metrics(pandas.DataFrame({"Close": [100, 100, 10]}, index=dates), as_of=_AS_OF)

    assert result.maximum_drawdown == 0
    assert result.history_end == "2026-12-26"


def test_reported_distributions_need_a_full_year_and_no_unresolved_split():
    dates = pandas.date_range(_AS_OF.date() - datetime.timedelta(days=400), periods=401)
    history = pandas.DataFrame({"Close": 100.0, "Dividends": 0.0, "Stock Splits": 0.0}, index=dates)
    history.loc[dates[20], "Dividends"] = 10
    history.loc[dates[-20], "Dividends"] = 2

    result = service._history_metrics(history, as_of=_AS_OF)
    assert result.trailing_distributions_per_unit == 2

    history.loc[dates[-10], "Stock Splits"] = 2
    split_result = service._history_metrics(history, as_of=_AS_OF)
    assert split_result.trailing_distributions_per_unit is None
    assert any("split" in gap.lower() for gap in split_result.data_gaps)


def test_missing_history_is_not_a_zero_risk_estimate():
    result = service._history_metrics(pandas.DataFrame(), as_of=_AS_OF)

    assert result.maximum_drawdown is None
    assert result.annualized_volatility is None
    assert result.trailing_distributions_per_unit is None
    assert result.data_gaps


def test_holding_enrichment_uses_provider_fund_lookthrough_without_assuming_full_coverage():
    fund = types.SimpleNamespace(
        asset_classes={"stockPosition": 1.0},
        sector_weightings={"technology": 1.0},
        top_holdings=pandas.DataFrame({"Holding Percent": [0.2]}, index=["MSFT"]),
        bond_holdings=pandas.DataFrame(),
        bond_ratings={},
    )
    provider = types.SimpleNamespace(
        info={"country": "United States", "annualReportExpenseRatio": 0.003},
        history=mock.Mock(return_value=pandas.DataFrame()),
        funds_data=fund,
    )
    with mock.patch.object(stocks, "resolve_symbol", return_value=_resolved(provider=provider, quote_type="ETF")):
        result = service._load_holding_data(_snapshot((1.0,)).holdings[0])

    assert result.top_holdings == {"MSFT": 0.2}
    assert result.sector_weights == {"technology": 1}
    assert result.annual_expense_ratio == 0.003
    assert any("partial" in gap.lower() for gap in result.data_gaps)
    assert any("underlying" in gap.lower() for gap in result.data_gaps)


def test_portfolio_loading_preserves_positions_when_one_provider_fails():
    def resolve(ticker):
        if ticker.endswith("AAPL"):
            raise OSError("market unavailable")
        return _resolved(ticker)

    with mock.patch.object(stocks, "resolve_symbol", side_effect=resolve):
        result = service._load_portfolio_data(_snapshot())

    assert [holding.ticker for holding in result] == ["NASDAQ:AAPL", "NASDAQ:MSFT"]
    assert result[0].data_gaps


def test_stresses_use_known_exposure_and_duration_not_invented_assumptions():
    snapshot = _snapshot()
    holdings = [
        service._HoldingFinancialData(ticker="NASDAQ:AAPL", asset_classes={"stockPosition": 1}),
        service._HoldingFinancialData(ticker="NASDAQ:MSFT", asset_classes={"bondPosition": 1}, bond_duration_years=5),
    ]
    scenarios = service._stress_scenarios(snapshot, holdings)

    changes = sorted(scenario.portfolio_value_change for scenario in scenarios if scenario.portfolio_value_change)
    assert changes == pytest.approx([-12, -2])

    holdings[1].bond_duration_years = None
    unresolved = service._stress_scenarios(snapshot, holdings)
    assert any(scenario.portfolio_value_change is None and scenario.data_gaps for scenario in unresolved)


def test_cash_income_stress_is_an_explicit_scenario_not_a_forecast():
    result = service._stress_scenarios(
        _snapshot((1.0,)),
        [service._HoldingFinancialData(ticker="NASDAQ:AAPL", asset_classes={"cashPosition": 1})],
    )

    cash = next(scenario for scenario in result if scenario.annual_income_change is not None)
    assert cash.annual_income_change == pytest.approx(-1)
    assert cash.assumption


@pytest.mark.parametrize("tickers", [("NASDAQ:AAPL", "NASDAQ:AAPL"), ("NASDAQ:OTHER",)])
def test_financial_evidence_rejects_unknown_or_duplicate_position_records(tickers):
    with pytest.raises(ValueError):
        service._portfolio_evidence(_snapshot(), [service._HoldingFinancialData(ticker=ticker) for ticker in tickers])


def test_fund_lookthrough_ignores_missing_and_non_string_underlying_identifiers():
    fund = types.SimpleNamespace(
        asset_classes={"stockPosition": 1.0},
        sector_weightings={None: 0.1, "technology": 0.9},
        top_holdings=pandas.DataFrame(
            {"Holding Percent": [0.2, 0.1, 0.1, 0.1, 0.1]},
            index=["MSFT", None, float("nan"), 42, " "],
        ),
        bond_holdings=pandas.DataFrame(),
        bond_ratings={},
    )
    provider = types.SimpleNamespace(
        info={},
        history=mock.Mock(return_value=pandas.DataFrame()),
        funds_data=fund,
    )
    with mock.patch.object(stocks, "resolve_symbol", return_value=_resolved(provider=provider, quote_type="ETF")):
        result = service._load_holding_data(_snapshot((1.0,)).holdings[0])

    assert result.top_holdings == {"MSFT": 0.2}
    assert result.sector_weights == {"technology": 0.9}
    assert result.data_gaps


def test_boolean_history_prices_do_not_establish_zero_risk_metrics():
    dates = pandas.date_range(_AS_OF.date() - datetime.timedelta(days=60), periods=61)
    result = service._history_metrics(pandas.DataFrame({"Close": True}, index=dates), as_of=_AS_OF)

    assert result.annualized_volatility is None
    assert result.maximum_drawdown is None
    assert result.data_gaps


def test_stale_history_does_not_establish_complete_trailing_income():
    dates = pandas.date_range(_AS_OF.date() - datetime.timedelta(days=400), periods=371)
    result = service._history_metrics(
        pandas.DataFrame({"Close": 100.0, "Dividends": 1.0, "Stock Splits": 0.0}, index=dates),
        as_of=_AS_OF,
    )

    assert result.trailing_distributions_per_unit is None
    assert result.annualized_volatility is not None
    assert result.data_gaps


def test_history_with_only_future_observations_returns_unavailable_metrics():
    result = service._history_metrics(
        pandas.DataFrame({"Close": [100, 120]}, index=pandas.date_range("2027-01-01", periods=2)),
        as_of=_AS_OF,
    )

    assert result.annualized_volatility is None
    assert result.maximum_drawdown is None
    assert result.trailing_distributions_per_unit is None
    assert result.data_gaps


def test_boolean_distributions_are_unknown_amounts_not_historical_income():
    dates = pandas.date_range(_AS_OF.date() - datetime.timedelta(days=400), periods=401)
    result = service._history_metrics(
        pandas.DataFrame({"Close": 100.0, "Dividends": True, "Stock Splits": 0.0}, index=dates),
        as_of=_AS_OF,
    )

    assert result.trailing_distributions_per_unit is None
    assert result.data_gaps

"""Business-contract cases for lightweight metadata and hypothetical target evidence."""

import asyncio
import datetime
import types
from unittest import mock

import pandas
import pytest

from app.models import ai_portfolio_spotlight as models_spotlight
from app.services import portfolio_spotlight_data as service
from app.services import stocks
from tests import portfolio_review_fixtures as fixtures
from tests import portfolio_service_fixtures as boundaries


@pytest.fixture
def market(monkeypatch):
    memory = boundaries.MemoryCache()
    monkeypatch.setattr(service.cache, "get", memory.get)
    monkeypatch.setattr(service.cache, "set", memory.set)
    now = datetime.datetime.now(datetime.UTC)
    dates = pandas.date_range(now.date() - datetime.timedelta(days=400), periods=401)
    providers = {
        ticker: types.SimpleNamespace(
            info={"country": "United States", "sector": "Technology", "industry": "Software"},
            history=mock.Mock(
                return_value=pandas.DataFrame(
                    {
                        "Close": [100 * (1.001 + index * 0.0001) ** day for day in range(401)],
                        "Dividends": [0.0] * 400 + [2.0],
                        "Stock Splits": 0.0,
                    },
                    index=dates,
                )
            ),
        )
        for index, ticker in enumerate([*fixtures.TICKERS, "NASDAQ:NVDA"])
    }

    def resolve(ticker):
        exchange, symbol = ticker.split(":")
        return stocks.ResolvedSymbol(
            symbol=symbol,
            normalized_symbol=ticker,
            exchange=exchange,
            country="US",
            currency="USD",
            quote_type="EQUITY",
            company_name=symbol,
            market_price=100,
            _provider=providers[ticker],
        )

    monkeypatch.setattr(stocks, "resolve_symbol", resolve)
    return providers


def _snapshot():
    return fixtures.snapshot().model_copy(update={"as_of": datetime.datetime.now(datetime.UTC)})


def test_screen_collects_metadata_and_concentration_without_requesting_histories(market):
    snapshot = models_spotlight.PortfolioSpotlightSnapshot.model_validate(_snapshot().model_dump())
    result = asyncio.run(service.screen_portfolio(snapshot))

    assert result.allocation_hhi == pytest.approx(sum(holding.current_allocation**2 for holding in snapshot.holdings))
    assert result.sector_exposures == {"technology": 1}
    assert result.annualized_volatility is None
    assert result.historical_distribution_income is None
    assert result.data_gaps
    assert all(provider.history.call_count == 0 for provider in market.values())


def test_enrichment_returns_historical_evidence_and_equal_cached_results(market):
    snapshot = _snapshot()
    first = asyncio.run(service.enrich_portfolio(snapshot))
    cached = asyncio.run(service.enrich_portfolio(snapshot))

    assert first.annualized_volatility is not None
    assert first.historical_distribution_income is not None
    assert cached == first


def test_target_reuses_existing_histories_and_preserves_metrics_after_cached_enrichment(market):
    snapshot = _snapshot()
    asyncio.run(service.enrich_portfolio(snapshot))
    current = asyncio.run(service.enrich_portfolio(snapshot))
    for provider in market.values():
        provider.history.reset_mock()
    positions = []
    for holding in snapshot.holdings:
        value = snapshot.total_market_value / len(snapshot.holdings)
        positions.append(
            holding.model_copy(
                update={
                    "current_allocation": 1 / len(snapshot.holdings),
                    "market_value": value,
                    "num_shares": value / holding.market_price,
                }
            )
        )
    target = snapshot.model_copy(update={"holdings": positions})

    result = asyncio.run(service.evaluate_target(target, current))
    cached = asyncio.run(service.evaluate_target(target, current))

    assert result.allocation_hhi < current.allocation_hhi
    assert result.annualized_volatility is not None
    assert cached == result
    assert all(not market[ticker].history.called for ticker in fixtures.TICKERS)


def test_target_fetches_only_missing_security_evidence(market):
    snapshot = _snapshot()
    current = asyncio.run(service.enrich_portfolio(snapshot))
    for provider in market.values():
        provider.history.reset_mock()
    addition = snapshot.holdings[0].model_copy(
        update={
            "ticker": "NASDAQ:NVDA",
            "company_name": "NVIDIA Corporation",
        }
    )
    target = snapshot.model_copy(update={"holdings": [addition, *snapshot.holdings[1:]]})

    result = asyncio.run(service.evaluate_target(target, current))

    assert {holding.ticker for holding in result.holdings} == {"NASDAQ:NVDA", *fixtures.TICKERS[1:]}
    assert market["NASDAQ:NVDA"].history.called
    assert all(not market[ticker].history.called for ticker in fixtures.TICKERS)
    assert result.annualized_volatility is not None


def test_unknown_target_history_remains_unknown_instead_of_a_zero_risk_estimate(market):
    snapshot = _snapshot()
    current = asyncio.run(service.enrich_portfolio(snapshot))
    market["NASDAQ:NVDA"].history.side_effect = OSError("history unavailable")
    addition = snapshot.holdings[0].model_copy(update={"ticker": "NASDAQ:NVDA"})
    target = snapshot.model_copy(update={"holdings": [addition, *snapshot.holdings[1:]]})

    result = asyncio.run(service.evaluate_target(target, current))

    assert result.annualized_volatility is None
    assert result.maximum_drawdown is None
    assert result.data_gaps


def test_enrichment_preserves_positions_and_reports_unavailable_history(market):
    market["NASDAQ:AAPL"].history.side_effect = OSError("history unavailable")
    snapshot = _snapshot()

    result = asyncio.run(service.enrich_portfolio(snapshot))

    assert {holding.ticker for holding in result.holdings} == set(fixtures.TICKERS)
    unavailable = next(holding for holding in result.holdings if holding.ticker == "NASDAQ:AAPL")
    assert unavailable.data_gaps
    assert result.annualized_volatility is None
    assert result.maximum_drawdown is None
    assert result.data_gaps

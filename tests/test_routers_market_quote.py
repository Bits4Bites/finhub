"""Black-box coverage for the documented draft index-quote endpoint."""

import datetime
from unittest import mock

import pytest
from fastapi import testclient
from vfinance import indices as vf_indices
from vfinance import models as vf_models

from app import main

client = testclient.TestClient(main.app)


@pytest.fixture
def provider_quote():
    return vf_models.StockQuote(
        timestamp=datetime.datetime(2026, 1, 2, 15, tzinfo=datetime.timezone(datetime.timedelta(hours=7))),
        exchange="HOSE",
        symbol="VN30",
        market_price=1310.5,
        open=1300.0,
        high=1320.0,
        low=1290.0,
        volume=100_000,
    )


@pytest.mark.parametrize(
    ("country", "index", "expected_index", "exchange"),
    [
        ("VN", " vn30 ", "VN30", "HOSE"),
        ("AU", "hnx30", "HNX30", "HNX"),
        ("VN", "upcom", "UPCOM", "UPCOM"),
    ],
)
def test_index_quote_returns_normalized_point_quote(
    monkeypatch, provider_quote, country, index, expected_index, exchange
):
    quote = provider_quote.model_copy(update={"symbol": expected_index, "exchange": exchange})
    monkeypatch.setattr(vf_indices, "get_index_quote", mock.AsyncMock(return_value=quote))

    response = client.get(f"/market/index/{country}-{index}/quote")

    assert response.status_code == 200
    assert response.json() == {
        "status": 200,
        "message": "ok",
        "data": {
            "market_price": 1310.5,
            "market_open": 1300.0,
            "market_day_high": 1320.0,
            "market_day_low": 1290.0,
            "market_volume": 100_000,
        },
    }


@pytest.mark.parametrize("index", ["VN30", "ASX200", "UNKNOWN"])
def test_index_quote_returns_application_not_found_for_unavailable_or_unsupported_index(monkeypatch, index):
    monkeypatch.setattr(vf_indices, "get_index_quote", mock.AsyncMock(return_value=None))

    response = client.get(f"/market/index/VN-{index}/quote")

    assert response.status_code == 200
    assert response.json() == {"status": 404, "message": "Index not supported or unavailable."}


def test_index_quote_lookup_failure_is_not_reported_as_missing(monkeypatch):
    monkeypatch.setattr(vf_indices, "get_index_quote", mock.AsyncMock(side_effect=RuntimeError("feed unavailable")))

    response = client.get("/market/index/VN-VN30/quote")

    assert response.status_code == 500
    assert response.json()["status"] == 500
    assert "data" not in response.json()

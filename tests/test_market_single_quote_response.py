"""Black-box coverage for the single index-quote response contract."""

import datetime
from unittest import mock

from fastapi import testclient
from vfinance import indices as vf_indices
from vfinance import models as vf_models

from app import main

client = testclient.TestClient(main.app)


def test_index_quote_returns_one_quote_directly_in_data(monkeypatch):
    quote = vf_models.StockQuote(
        timestamp=datetime.datetime(2026, 1, 2, 15, tzinfo=datetime.UTC),
        exchange="HOSE",
        symbol="VN30",
        market_price=1310.5,
        open=1300.0,
        high=1320.0,
        low=1290.0,
        volume=100_000,
    )
    monkeypatch.setattr(vf_indices, "get_index_quote", mock.AsyncMock(return_value=quote))

    response = client.get("/market/index/VN- vn30 /quote")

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


def test_index_quote_omits_data_when_unavailable(monkeypatch):
    monkeypatch.setattr(vf_indices, "get_index_quote", mock.AsyncMock(return_value=None))

    response = client.get("/market/index/VN-VN30/quote")

    assert response.status_code == 200
    assert response.json() == {"status": 404, "message": "Index not supported or unavailable."}

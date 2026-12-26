import datetime
import json
import types
import zoneinfo
from unittest import mock

import pytest
from vfinance import models as vf_models
from vfinance import utils as vf_utils

from app.models import stocks as models_stocks
from app.services import stocks_vn


@pytest.fixture
def vn_provider(monkeypatch):
    timezone = zoneinfo.ZoneInfo("Asia/Ho_Chi_Minh")
    start = datetime.datetime(2026, 1, 1, tzinfo=timezone)
    history = []
    for index in range(220):
        timestamp = start + datetime.timedelta(days=index)
        close = 100_000.0 + index * 100
        actions = ()
        if index in (60, 200):
            actions = (
                vf_models.CorpAction(
                    exchange="HOSE",
                    symbol="FPT",
                    action_type=vf_utils.DIVIDEND,
                    ex_rights_date=timestamp,
                    record_date=timestamp + datetime.timedelta(days=1),
                    action_date=None,
                    url="https://example.com/dividend",
                    title="Cash dividend",
                    amount=1_000.0 if index == 60 else 1_500.0,
                    ratio=None,
                ),
            )
        history.append(
            vf_models.StockQuote(
                timestamp=timestamp,
                exchange="HOSE",
                symbol="FPT",
                market_price=close,
                open=close - 100,
                high=close + 200,
                low=close - 200,
                close=close,
                volume=1_000 + index,
                corp_actions=actions,
            )
        )

    provider = types.SimpleNamespace(
        get_info=mock.AsyncMock(
            return_value=vf_models.SymbolInfo(
                exchange="HOSE",
                symbol="FPT",
                name="FPT Corporation",
                english_name="FPT Corp",
                short_name="FPT",
                overview="Technology and consulting services.",
                website="https://example.com/fpt",
                symbol_type="STOCK",
                sector="Information Technology",
                industry="IT Services",
                index_code="VN30",
            )
        ),
        get_quote=mock.AsyncMock(
            return_value=vf_models.StockQuote(
                timestamp=start + datetime.timedelta(days=220, hours=10),
                exchange="HOSE",
                symbol="FPT",
                market_price=122_500.0,
                open=122_000.0,
                high=123_000.0,
                low=121_500.0,
                volume=12_000,
            )
        ),
        get_history=mock.AsyncMock(return_value=history),
    )
    provider.get_info_multi = mock.AsyncMock(return_value={"FPT": provider.get_info.return_value})
    for name in ("get_info", "get_info_multi", "get_quote", "get_history"):
        monkeypatch.setattr(stocks_vn.vf_stocks, name, getattr(provider, name))
    return provider


@pytest.fixture
def market_clock(monkeypatch):
    clock = mock.Mock(wraps=datetime)
    clock.datetime.now.return_value = datetime.datetime(2026, 8, 9, 10, tzinfo=zoneinfo.ZoneInfo("Asia/Ho_Chi_Minh"))
    monkeypatch.setattr(stocks_vn, "datetime", clock)


@pytest.mark.parametrize("symbol", ["fpt", " HOSE:FPT ", "FPT.VN"])
def test_get_symbol_info_builds_full_vn_profile(symbol, vn_provider):
    result = stocks_vn.get_symbol_info(symbol)

    assert isinstance(result, models_stocks.SymbolInfo)
    assert (result.symbol, result.normalized_symbol, result.exchange) == ("FPT", "HOSE:FPT", "HOSE")
    assert (result.country, result.currency, result.quote_type) == ("VN", "VND", "EQUITY")
    assert result.asset_type == "STANDARD"
    assert result.short_name == "FPT"
    assert result.long_name == "FPT Corp"
    assert result.description == "Technology and consulting services."
    assert result.sector == "Information Technology"
    assert result.industry == "IT Services"
    assert result.market_index == "VN30"
    assert result.market_cap is None
    assert result.total_revenue is None

    quote = result.stock_quote
    assert quote.currency == "VND"
    assert quote.market_price == 122_500.0
    assert quote.market_price_change == 600.0
    assert quote.market_price_change_percent == pytest.approx(600 / 121_900 * 100)
    assert quote.market_open == 122_000.0
    assert quote.market_volume == 12_000
    assert quote.fifty_two_week_high == 123_000.0
    assert quote.fifty_two_week_low == 99_800.0
    assert quote.trailing_eps is None

    dividend = result.dividend
    latest_dividend = vn_provider.get_history.return_value[200]
    assert dividend.payout_frequency == 2
    assert dividend.trailing_annual_dividend_rate == 2_500.0
    assert dividend.trailing_annual_dividend_yield == pytest.approx(2_500 / 122_500)
    assert dividend.last_dividend_value == 1_500.0
    assert dividend.last_dividend_date == int(latest_dividend.timestamp.timestamp())
    assert dividend.last_dividend_date_str == "2026-07-20 00:00:00+07:00"
    assert dividend.ex_dividend_date == dividend.last_dividend_date
    assert dividend.dividend_rate == 0.0

    history = result.stock_history
    assert history.current_volume == 1_219
    assert history.yesterday_volume == 1_218
    assert history.recent_high_price == 121_900.0
    assert history.ma200 == pytest.approx(111_950.0)
    assert history.rsi14 == pytest.approx(100.0)
    assert len(history.history_90d) == 90
    assert history.history_90d[-1].currency == "VND"
    assert history.history_90d[-1].timestamp_str.endswith("+07:00")
    assert history.history_90d[-1].dvt == pytest.approx(121_875.0 * 1_219)
    json.dumps(result.model_dump(mode="json"), allow_nan=False)
    vn_provider.get_info.assert_awaited_once_with(symbol, raise_on_error=True)
    vn_provider.get_quote.assert_awaited_once_with("FPT", raise_on_error=True)
    vn_provider.get_history.assert_awaited_once_with("FPT", num_days=365, raise_on_error=True)


@pytest.mark.parametrize("quote_type", [None, "CW"])
def test_get_symbol_info_omits_unsupported_instruments(quote_type, vn_provider):
    vn_provider.get_info.return_value = vn_provider.get_info.return_value.model_copy(update={"symbol_type": quote_type})

    assert stocks_vn.get_symbol_info("FPT") is None
    vn_provider.get_quote.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


def test_get_symbol_info_supports_vn_etfs(vn_provider):
    vn_provider.get_info.return_value = vn_provider.get_info.return_value.model_copy(update={"symbol_type": "ETF"})

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.quote_type == "ETF"
    assert result.asset_type == "ETF"


def test_get_symbol_info_preserves_dots_in_provider_native_codes(vn_provider):
    vn_provider.get_info.return_value = vn_provider.get_info.return_value.model_copy(update={"symbol": "ABC.Z"})
    vn_provider.get_quote.return_value = vn_provider.get_quote.return_value.model_copy(update={"symbol": "ABC.Z"})
    vn_provider.get_history.return_value = [
        point.model_copy(update={"symbol": "ABC.Z"}) for point in vn_provider.get_history.return_value
    ]

    result = stocks_vn.get_symbol_info("HOSE:ABC.Z")

    assert result is not None
    assert result.symbol == "ABC.Z"
    assert result.normalized_symbol == "HOSE:ABC.Z"
    vn_provider.get_quote.assert_awaited_once_with("ABC.Z", raise_on_error=True)


def test_get_symbol_info_returns_none_for_unknown_symbols(vn_provider):
    vn_provider.get_info.return_value = None

    assert stocks_vn.get_symbol_info("UNKNOWN") is None
    vn_provider.get_quote.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


@pytest.mark.parametrize("lookup", ["get_info", "get_quote", "get_history"])
def test_get_symbol_info_propagates_provider_failures(lookup, vn_provider):
    getattr(vn_provider, lookup).side_effect = RuntimeError("provider unavailable")

    with pytest.raises(RuntimeError, match="provider unavailable"):
        stocks_vn.get_symbol_info("FPT")


@pytest.mark.parametrize("lookup", ["get_quote", "get_history"])
def test_get_symbol_info_reports_unavailable_market_data(lookup, vn_provider, caplog):
    getattr(vn_provider, lookup).return_value = None

    assert stocks_vn.get_symbol_info("FPT") is None
    assert "Incomplete VN symbol data" in caplog.text


def test_get_symbol_info_handles_empty_history_without_inventing_prices(vn_provider, caplog):
    vn_provider.get_history.return_value = []

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.stock_quote.market_price == 122_500.0
    assert result.stock_quote.market_price_change is None
    assert result.stock_quote.fifty_two_week_high is None
    assert result.stock_history.history_90d == []
    assert result.stock_history.current_volume == 0
    assert result.dividend.payout_frequency == 0
    assert "No daily history observations" in caplog.text


def test_get_symbol_info_handles_a_single_completed_observation(vn_provider):
    vn_provider.get_history.return_value = vn_provider.get_history.return_value[-1:]

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.stock_history.current_volume == 1_219
    assert result.stock_history.yesterday_volume == 0
    assert result.stock_history.ma10 == 0.0
    assert result.stock_history.rsi14 == 0.0
    assert result.stock_quote.market_price_change == 600.0


def test_get_symbol_info_compares_a_closed_quote_with_the_preceding_session(vn_provider):
    latest = vn_provider.get_history.return_value[-1]
    vn_provider.get_quote.return_value = latest

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.stock_quote.market_price_change == 100.0
    assert result.stock_quote.market_price_change_percent == pytest.approx(100 / 121_800 * 100)


@pytest.mark.parametrize("reference_source", ["quote", "history"])
def test_get_symbol_info_uses_the_corporate_action_reference_price(reference_source, vn_provider):
    if reference_source == "quote":
        vn_provider.get_quote.return_value = vn_provider.get_quote.return_value.model_copy(
            update={"price_adjustment": 120_000.0}
        )
    else:
        history = vn_provider.get_history.return_value
        vn_provider.get_quote.return_value = history[-1]
        history[-1] = history[-1].model_copy(update={"price_adjustment": 120_000.0})

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    expected_change = vn_provider.get_quote.return_value.market_price - 120_000.0
    assert result.stock_quote.market_price_change == expected_change
    assert result.stock_quote.market_price_change_percent == pytest.approx(expected_change / 120_000 * 100)


def test_get_symbol_info_leaves_percentage_unknown_for_a_zero_previous_close(vn_provider):
    previous = vn_provider.get_history.return_value[-1].model_copy(update={"close": 0.0})
    vn_provider.get_history.return_value = [previous]

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.stock_quote.market_price_change == 122_500.0
    assert result.stock_quote.market_price_change_percent is None


def test_get_symbol_info_preserves_dividends_when_a_close_is_unfinalized(vn_provider, caplog):
    history = vn_provider.get_history.return_value
    history[200] = history[200].model_copy(update={"close": None})

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.dividend.trailing_annual_dividend_rate == 2_500.0
    assert result.dividend.payout_frequency == 2
    assert all(point.timestamp != int(history[200].timestamp.timestamp()) for point in result.stock_history.history_90d)
    assert "Excluding 1 unfinalized daily closes" in caplog.text


def test_get_symbol_info_keeps_flat_and_short_history_json_finite(vn_provider):
    vn_provider.get_history.return_value = [
        point.model_copy(update={"close": 100_000.0}) for point in vn_provider.get_history.return_value[:30]
    ]

    result = stocks_vn.get_symbol_info("FPT")

    assert result is not None
    assert result.stock_history.rsi14 == 50.0
    assert result.stock_history.ma200 == 0.0
    assert result.stock_history.history_90d[0].rsi14 is None
    json.dumps(result.model_dump(mode="json"), allow_nan=False)


@pytest.mark.parametrize("amount", [None, -1.0])
def test_get_symbol_info_rejects_invalid_cash_dividend_data(amount, vn_provider):
    history = vn_provider.get_history.return_value
    action = history[200].corp_actions[0].model_copy(update={"amount": amount})
    history[200] = history[200].model_copy(update={"corp_actions": (action,)})

    with pytest.raises(ValueError, match="Invalid cash dividend amount"):
        stocks_vn.get_symbol_info("FPT")


def test_get_symbol_overview_uses_company_profile_without_market_lookups(vn_provider):
    result = stocks_vn.get_symbol_overview("HOSE:FPT")

    assert type(result) is models_stocks.SymbolOverview
    assert result.normalized_symbol == "HOSE:FPT"
    assert (result.country, result.currency, result.quote_type) == ("VN", "VND", "EQUITY")
    assert result.long_name == "FPT Corp"
    assert result.industry == "IT Services"
    assert result.asset_type == "STANDARD"
    assert result.market_index == "VN30"
    assert result.total_revenue is None
    vn_provider.get_info.assert_awaited_once_with("HOSE:FPT", raise_on_error=True)
    vn_provider.get_quote.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


@pytest.mark.parametrize(
    "service_call",
    [
        lambda: stocks_vn.get_symbol_overview("FPT"),
        lambda: stocks_vn.get_symbol_history("FPT"),
        lambda: stocks_vn.get_stock_quote_at_date("FPT", "2026-08-06"),
    ],
    ids=["overview", "history", "quote-at-date"],
)
@pytest.mark.parametrize("profile_state", ["missing", "unsupported"])
def test_profile_services_omit_unavailable_or_unsupported_securities(
    service_call, profile_state, vn_provider, market_clock
):
    vn_provider.get_info.return_value = (
        None
        if profile_state == "missing"
        else vn_provider.get_info.return_value.model_copy(update={"symbol_type": "CW"})
    )

    assert service_call() is None
    vn_provider.get_quote.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


def test_get_stock_quotes_preserves_original_keys_and_deduplicates_lookups(vn_provider):
    profile = vn_provider.get_info.return_value
    vn_provider.get_info_multi.return_value = {
        "FPT": profile,
        "BOND": profile.model_copy(update={"symbol": "BOND", "symbol_type": "BOND"}),
    }
    vn_provider.get_quote.return_value = vn_provider.get_quote.return_value.model_copy(
        update={"price_adjustment": 120_000.0}
    )

    result = stocks_vn.get_stock_quotes([" hose:fpt ", "FPT.VN", "fpt", "fpt", "UNKNOWN", "BOND"])

    assert list(result) == [" hose:fpt ", "FPT.VN", "fpt"]
    assert all(quote.currency == "VND" for quote in result.values())
    assert all(quote.market_price == 122_500.0 for quote in result.values())
    assert all(quote.market_price_change == 2_500.0 for quote in result.values())
    assert all(quote.fifty_two_week_high == 123_000.0 for quote in result.values())
    vn_provider.get_info_multi.assert_awaited_once_with(["FPT", "UNKNOWN", "BOND"], raise_on_error=True)
    vn_provider.get_info.assert_not_awaited()
    vn_provider.get_quote.assert_awaited_once_with("FPT", raise_on_error=True)
    vn_provider.get_history.assert_awaited_once_with("FPT", num_days=365, raise_on_error=True)


def test_get_stock_quotes_returns_empty_without_provider_calls(vn_provider):
    assert stocks_vn.get_stock_quotes([]) == {}
    vn_provider.get_info_multi.assert_not_awaited()
    vn_provider.get_quote.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


def test_get_stock_quotes_rejects_invalid_identifiers_before_batch_lookup(vn_provider):
    with pytest.raises(ValueError):
        stocks_vn.get_stock_quotes(["FPT", "HOSE:FPT.VN"])

    vn_provider.get_info_multi.assert_not_awaited()


@pytest.mark.parametrize("lookup", ["get_quote", "get_history"])
def test_get_stock_quotes_omits_only_the_security_with_unavailable_market_data(lookup, vn_provider, caplog):
    vn_provider.get_info_multi.return_value["ACB"] = vn_provider.get_info.return_value.model_copy(
        update={"symbol": "ACB", "exchange": "HNX"}
    )
    provider_lookup = getattr(vn_provider, lookup)
    available = provider_lookup.return_value
    provider_lookup.side_effect = lambda symbol, **_kwargs: None if symbol == "ACB" else available

    result = stocks_vn.get_stock_quotes(["FPT.VN", "HNX:ACB"])

    assert list(result) == ["FPT.VN"]
    assert result["FPT.VN"].market_price == 122_500.0
    assert "Incomplete VN symbol data for ACB" in caplog.text


@pytest.mark.parametrize("lookup", ["get_info_multi", "get_quote", "get_history"])
def test_get_stock_quotes_propagates_provider_failures(lookup, vn_provider):
    getattr(vn_provider, lookup).side_effect = RuntimeError("batch provider unavailable")

    with pytest.raises(RuntimeError, match="batch provider unavailable"):
        stocks_vn.get_stock_quotes(["FPT"])


def test_get_symbol_history_orders_completed_vnd_points_and_retains_cash_dividends(vn_provider, caplog):
    history = vn_provider.get_history.return_value[-40:]
    history[-1] = history[-1].model_copy(update={"close": None})
    vn_provider.get_history.return_value = list(reversed(history))

    result = stocks_vn.get_symbol_history(" FPT.VN ", days=50)

    assert result is not None
    assert len(result) == 39
    assert result[0].close == 118_000.0
    assert result[-1].close == 121_800.0
    assert result[-1].volume == 1_218
    assert result[20].dividends == 1_500.0
    assert result[0].dividends == 0.0
    assert all(point.currency == "VND" and point.timestamp_str.endswith("+07:00") for point in result)
    assert [point.timestamp for point in result] == sorted(point.timestamp for point in result)
    assert "Excluding 1 unfinalized daily closes" in caplog.text
    vn_provider.get_history.assert_awaited_once_with("FPT", num_days=50, raise_on_error=True)
    vn_provider.get_quote.assert_not_awaited()


@pytest.mark.parametrize(("days", "expected_days"), [(0, 100), (-5, 100), (13, 13)])
def test_get_symbol_history_applies_requested_or_default_calendar_window(days, expected_days, vn_provider):
    vn_provider.get_history.return_value = []

    assert stocks_vn.get_symbol_history("FPT", days=days) == []
    vn_provider.get_history.assert_awaited_once_with("FPT", num_days=expected_days, raise_on_error=True)


@pytest.mark.parametrize(
    "service_call",
    [
        lambda: stocks_vn.get_symbol_history("FPT"),
        lambda: stocks_vn.get_stock_quote_at_date("FPT", "2026-08-06"),
    ],
    ids=["history", "quote-at-date"],
)
def test_history_services_return_none_for_unavailable_history(service_call, vn_provider, market_clock, caplog):
    vn_provider.get_history.return_value = None

    assert service_call() is None
    assert "No VN history available" in caplog.text


def test_get_stock_quote_at_date_selects_the_latest_completed_observation_in_its_window(
    vn_provider, market_clock, caplog
):
    history = vn_provider.get_history.return_value
    vn_provider.get_history.return_value = [
        history[218],
        history[217].model_copy(update={"close": None}),
        history[210],
        history[216],
    ]

    result = stocks_vn.get_stock_quote_at_date("HOSE:FPT", "2026-08-06")

    assert result is not None
    assert result.close == 121_600.0
    assert result.timestamp_str == "2026-08-05 00:00:00+07:00"
    assert result.currency == "VND"
    assert "Excluding 1 unfinalized daily closes" in caplog.text
    vn_provider.get_history.assert_awaited_once_with("FPT", num_days=17, raise_on_error=True)
    vn_provider.get_quote.assert_not_awaited()


@pytest.mark.parametrize(("age_days", "available"), [(14, True), (15, False)])
def test_get_stock_quote_at_date_keeps_the_exact_fourteen_day_boundary(age_days, available, vn_provider, market_clock):
    requested = datetime.datetime(2026, 8, 6, tzinfo=zoneinfo.ZoneInfo("Asia/Ho_Chi_Minh"))
    point = vn_provider.get_history.return_value[-1].model_copy(
        update={"timestamp": requested - datetime.timedelta(days=age_days)}
    )
    vn_provider.get_history.return_value = [point]

    result = stocks_vn.get_stock_quote_at_date("FPT", "2026-08-06")

    if available:
        assert result is not None
        assert result.close == point.close
    else:
        assert result is None


@pytest.mark.parametrize("date_str", ["2026-8-06", "2026-02-30", "not-a-date"])
def test_get_stock_quote_at_date_reports_invalid_or_non_padded_dates(date_str, vn_provider, caplog):
    assert stocks_vn.get_stock_quote_at_date("FPT", date_str) is None
    assert "Invalid VN quote date" in caplog.text
    vn_provider.get_info.assert_not_awaited()
    vn_provider.get_history.assert_not_awaited()


@pytest.mark.parametrize(
    ("service_call", "lookup"),
    [
        (lambda: stocks_vn.get_symbol_overview("FPT"), "get_info"),
        (lambda: stocks_vn.get_symbol_history("FPT"), "get_history"),
        (lambda: stocks_vn.get_stock_quote_at_date("FPT", "2026-08-06"), "get_history"),
    ],
    ids=["overview", "history", "quote-at-date"],
)
def test_new_profile_services_propagate_provider_failures(service_call, lookup, vn_provider, market_clock):
    getattr(vn_provider, lookup).side_effect = RuntimeError("provider unavailable")

    with pytest.raises(RuntimeError, match="provider unavailable"):
        service_call()


@pytest.mark.parametrize(
    ("history_state", "warning", "expected_length"),
    [
        ("unavailable", "No VN history available", None),
        ("empty", "No daily history observations available", 0),
        ("unfinalized", "Excluding 1 unfinalized daily closes", 1),
    ],
)
def test_get_symbol_history_escapes_control_characters_in_warning_logs(
    history_state, warning, expected_length, vn_provider, caplog
):
    symbol = "\r\n\u2028HOSE:FPT\u2029\r\n"
    if history_state == "unavailable":
        vn_provider.get_history.return_value = None
    elif history_state == "empty":
        vn_provider.get_history.return_value = []
    else:
        history = vn_provider.get_history.return_value[-2:]
        history[-1] = history[-1].model_copy(update={"close": None})
        vn_provider.get_history.return_value = history

    result = stocks_vn.get_symbol_history(symbol)

    if expected_length is None:
        assert result is None
    else:
        assert result is not None
        assert len(result) == expected_length
    messages = [record.getMessage() for record in caplog.records if warning in record.getMessage()]
    assert len(messages) == 1
    assert messages[0].endswith(repr(symbol))
    assert messages[0].splitlines() == [messages[0]]

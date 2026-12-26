"""Stocks/Tickers service for VN market

This module uses vfinance to fetch VN stock market data.
"""

import asyncio
import datetime
import logging
import zoneinfo

import pandas as pd
from vfinance import models as vf_models
from vfinance import stocks as vf_stocks
from vfinance import utils as vf_utils

from .. import config
from ..models import market_data as models_market_data
from ..models import stocks as models_stocks
from ..utils import asset as asset_utils
from ..utils import conv

logger = logging.getLogger(__name__)

_MARKET_TIMEZONE = "Asia/Ho_Chi_Minh"


def get_symbol_info(symbol: str) -> models_stocks.SymbolInfo | None:
    """Build a comprehensive profile for a supported Vietnamese security.

    Args:
        symbol: A bare VN ticker, ``EXCHANGE:CODE``, or ``CODE.VN`` identifier.
            Case and surrounding whitespace are ignored by the provider.

    Returns:
        Company information, the latest VND quote, trailing cash dividends, and
        recent technical history. Returns ``None`` for an unavailable profile,
        unsupported instrument type, or unavailable quote/history lookup.

    Notes:
        Fundamental and forward-looking fields unavailable from the provider
        retain model defaults. Dividend metrics cover recorded ex-rights dates
        in the trailing year, not confirmed payments. Unfinalized daily closes
        are excluded from technical indicators. Empty history retains default
        indicators. Provider and validation errors propagate. Async callers
        must run this synchronous function in a worker thread.
    """
    return asyncio.run(_get_symbol_info(symbol))


def get_symbol_overview(symbol: str) -> models_stocks.SymbolOverview | None:
    """Build company and classification information for a Vietnamese security.

    Args:
        symbol: A bare VN ticker, ``EXCHANGE:CODE``, or ``CODE.VN`` identifier.

    Returns:
        A VN/VND overview for an equity, ETF, or mutual fund, or ``None`` for an
        unavailable profile or unsupported instrument type. Fundamentals not
        supplied by the provider retain model defaults.

    Notes:
        Quote and history lookups are not required. Provider and validation
        errors propagate. Async callers must use a worker thread.
    """
    info = asyncio.run(_get_supported_info(symbol))
    return _build_symbol_overview(info) if info is not None else None


def get_stock_quotes(symbols: list[str]) -> dict[str, models_market_data.StockQuote]:
    """Fetch current VND quotes for supported Vietnamese securities.

    Args:
        symbols: Bare VN tickers, ``EXCHANGE:CODE``, or ``CODE.VN`` identifiers.

    Returns:
        Quotes keyed by the exact original strings in ``symbols``. Keys retain
        case, whitespace, exchange prefixes, and ``.VN`` suffixes; they are not
        normalized to bare codes or ``EXCHANGE:CODE``. For example,
        ``" hose:fpt "`` remains ``" hose:fpt "``. Different spellings of one
        security remain separate keys, while exact duplicates share one entry.
        First request order is preserved. Missing profiles, unsupported types,
        and unavailable quote/history lookups are omitted. Empty input returns
        an empty dictionary.

    Notes:
        Equivalent identifiers share provider lookups. Invalid identifiers,
        provider failures, and model-validation errors propagate rather than
        returning partial results. Async callers must use a worker thread.
    """
    if not symbols:
        return {}
    return asyncio.run(_get_stock_quotes(symbols))


def get_stock_quote_at_date(symbol: str, date_str: str) -> models_market_data.HistoryPoint | None:
    """Fetch the latest completed VN daily quote on or before a date.

    Args:
        symbol: A bare VN ticker, ``EXCHANGE:CODE``, or ``CODE.VN`` identifier.
        date_str: Requested date in strict, zero-padded ``YYYY-MM-DD`` format.

    Returns:
        The latest VND observation within the inclusive window from 14 calendar
        days before the requested date through that date. Returns ``None`` for
        an invalid date, unavailable or unsupported security, or no completed
        observation in that window.

    Notes:
        Dates use the Vietnamese market timezone. The provider excludes today's
        unfinished session and retains at most five years of daily history.
        Invalid dates are logged. Provider and validation errors propagate.
        Async callers must use a worker thread.
    """
    try:
        requested_date = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        logger.warning("Invalid VN quote date %r; expected zero-padded YYYY-MM-DD", date_str)
        return None
    if requested_date.strftime("%Y-%m-%d") != date_str:
        logger.warning("Invalid VN quote date %r; expected zero-padded YYYY-MM-DD", date_str)
        return None

    start_date = datetime.date.fromordinal(max(1, requested_date.toordinal() - 14))
    today = datetime.datetime.now(tz=zoneinfo.ZoneInfo(_MARKET_TIMEZONE)).date()
    days = (today - start_date).days
    if days <= 0:
        return None
    history = asyncio.run(_get_symbol_history_frame(symbol, days))
    if history is None:
        return None
    eligible = history[(history.index.date >= start_date) & (history.index.date <= requested_date)]
    return _history_points(eligible.iloc[-1:])[0] if not eligible.empty else None


def get_symbol_history(symbol: str, days: int = 100) -> list[models_market_data.HistoryPoint] | None:
    """Fetch completed daily price history for a Vietnamese security.

    Args:
        symbol: A bare VN ticker, ``EXCHANGE:CODE``, or ``CODE.VN`` identifier.
        days: Number of trailing calendar days. Non-positive values use 100.

    Returns:
        VND observations ordered oldest to newest with market-local timestamps,
        unadjusted OHLC prices, volume, and recorded cash dividends. Returns an
        empty list when no completed observations exist, or ``None`` for an
        unavailable profile/history lookup or unsupported instrument type.

    Notes:
        The provider excludes today's unfinished session and retains at most
        five years. Unfinalized daily closes are omitted and logged. Provider
        and validation errors propagate. Async callers must use a worker thread.
    """
    history = asyncio.run(_get_symbol_history_frame(symbol, 100 if days <= 0 else days))
    return _history_points(history) if history is not None else None


async def _get_supported_info(symbol: str) -> vf_models.SymbolInfo | None:
    info = await vf_stocks.get_info(symbol, raise_on_error=True)
    return info if info is not None and _quote_type(info) in config.ALLOWED_QUOTE_TYPES else None


def _quote_type(info: vf_models.SymbolInfo) -> str:
    quote_type = (info.symbol_type or "").strip().upper()
    return "EQUITY" if quote_type == "STOCK" else quote_type


async def _get_symbol_info(symbol: str) -> models_stocks.SymbolInfo | None:
    info = await _get_supported_info(symbol)
    if info is None:
        return None

    market_data = await _get_market_data(info.symbol)
    if market_data is None:
        return None
    quote, frame, completed_history = market_data

    dividend_history = frame[frame["Dividends"] > 0]
    dividend_rate = float(dividend_history["Dividends"].sum())
    last_dividend_at = dividend_history.index[-1] if not dividend_history.empty else None
    last_dividend_timestamp = int(last_dividend_at.timestamp()) if last_dividend_at is not None else 0
    last_dividend_date_str = (
        last_dividend_at.isoformat(sep=" ", timespec="seconds") if last_dividend_at is not None else None
    )
    dividend = models_stocks.SymbolDividend(
        payout_frequency=len(dividend_history),
        ex_dividend_date=last_dividend_timestamp,
        ex_dividend_date_str=last_dividend_date_str,
        trailing_annual_dividend_rate=dividend_rate,
        trailing_annual_dividend_yield=dividend_rate / quote.market_price if quote.market_price > 0 else 0.0,
        last_dividend_value=float(dividend_history["Dividends"].iloc[-1]) if not dividend_history.empty else 0.0,
        last_dividend_date=last_dividend_timestamp,
        last_dividend_date_str=last_dividend_date_str,
    )

    overview = _build_symbol_overview(info)
    return models_stocks.SymbolInfo(
        **overview.model_dump(),
        stock_quote=_build_stock_quote(quote, frame, completed_history),
        dividend=dividend,
        stock_history=models_stocks.StockHistory(history=completed_history, currency="VND"),
    )


async def _get_stock_quotes(symbols: list[str]) -> dict[str, models_market_data.StockQuote]:
    """Return quotes keyed by exact original input strings, without normalizing keys."""
    normalized_symbols = [vf_utils.normalize_ticker(symbol) for symbol in symbols]
    unique_symbols = list(dict.fromkeys(normalized_symbols))
    profiles = await vf_stocks.get_info_multi(unique_symbols, raise_on_error=True)
    supported_symbols = [
        symbol
        for symbol in unique_symbols
        if symbol in profiles and _quote_type(profiles[symbol]) in config.ALLOWED_QUOTE_TYPES
    ]
    market_data = await asyncio.gather(*(_get_market_data(profiles[symbol].symbol) for symbol in supported_symbols))
    quotes = {
        symbol: _build_stock_quote(*data)
        for symbol, data in zip(supported_symbols, market_data, strict=True)
        if data is not None
    }
    return {
        original: quotes[normalized]
        for original, normalized in zip(symbols, normalized_symbols, strict=True)
        if normalized in quotes
    }


async def _get_symbol_history_frame(symbol: str, days: int) -> pd.DataFrame | None:
    info = await _get_supported_info(symbol)
    if info is None:
        return None
    history = await vf_stocks.get_history(info.symbol, num_days=days, raise_on_error=True)
    if history is None:
        logger.warning("No VN history available for %s", symbol)
        return None
    return _completed_history(symbol, _history_frame(history))


async def _get_market_data(symbol: str) -> tuple[vf_models.StockQuote, pd.DataFrame, pd.DataFrame] | None:
    quote, history = await asyncio.gather(
        vf_stocks.get_quote(symbol, raise_on_error=True),
        vf_stocks.get_history(symbol, num_days=365, raise_on_error=True),
    )
    if quote is None or history is None:
        logger.warning(
            "Incomplete VN symbol data for %s: quote=%s, history=%s", symbol, quote is not None, history is not None
        )
        return None
    frame = _history_frame(history)
    return quote, frame, _completed_history(symbol, frame)


def _build_symbol_overview(info: vf_models.SymbolInfo) -> models_stocks.SymbolOverview:
    exchange = conv.normalize_exchange_code(info.exchange)
    provider_symbol = info.symbol.strip().upper()
    long_name = info.english_name or info.name
    quote_type = _quote_type(info)
    return models_stocks.SymbolOverview(
        symbol=provider_symbol,
        normalized_symbol=f"{exchange}:{provider_symbol}",
        currency="VND",
        exchange=exchange,
        country="VN",
        short_name=info.short_name or info.name,
        long_name=long_name,
        sector=info.sector,
        industry=info.industry,
        website=info.website,
        description=info.overview,
        quote_type=quote_type,
        asset_type=asset_utils.detect_asset_type(
            quote_type=quote_type, sector=info.sector, industry=info.industry, corp_name=long_name
        ),
        market_index=info.index_code or None,
    )


def _build_stock_quote(
    quote: vf_models.StockQuote, frame: pd.DataFrame, completed_history: pd.DataFrame
) -> models_market_data.StockQuote:
    quote_date = pd.DatetimeIndex([quote.timestamp], tz=_MARKET_TIMEZONE)[0].date()
    reference_price = quote.price_adjustment
    quote_history = frame[frame.index.date == quote_date]
    if reference_price is None and not quote_history.empty:
        historical_reference = quote_history["PriceAdjustment"].iloc[-1]
        if pd.notna(historical_reference):
            reference_price = float(historical_reference)
    if reference_price is None:
        previous_history = completed_history[completed_history.index.date < quote_date]
        reference_price = float(previous_history["Close"].iloc[-1]) if not previous_history.empty else None
    return models_market_data.StockQuote(
        currency="VND",
        market_price=quote.market_price,
        market_price_change=quote.market_price - reference_price if reference_price is not None else None,
        market_price_change_percent=(quote.market_price - reference_price) * 100 / reference_price
        if reference_price is not None and reference_price > 0
        else None,
        market_open=quote.open,
        market_day_high=quote.high,
        market_day_low=quote.low,
        market_volume=quote.volume,
        fifty_two_week_high=max(quote.high, float(frame["High"].max())) if not frame.empty else None,
        fifty_two_week_low=min(quote.low, float(frame["Low"].min())) if not frame.empty else None,
    )


def _completed_history(symbol: str, frame: pd.DataFrame) -> pd.DataFrame:
    completed = frame.dropna(subset=["Close"])
    if frame.empty:
        logger.warning("No daily history observations available for VN symbol %s", symbol)
    elif len(completed) != len(frame):
        logger.warning("Excluding %s unfinalized daily closes for VN symbol %s", len(frame) - len(completed), symbol)
    return completed


def _history_points(frame: pd.DataFrame) -> list[models_market_data.HistoryPoint]:
    return [
        models_market_data.HistoryPoint(
            timestamp=int(frame.index[index].timestamp()),
            timestamp_str=frame.index[index].isoformat(sep=" ", timespec="seconds"),
            currency="VND",
            open=frame.iloc[index]["Open"],
            high=frame.iloc[index]["High"],
            low=frame.iloc[index]["Low"],
            close=frame.iloc[index]["Close"],
            volume=int(frame.iloc[index]["Volume"]),
            dividends=frame.iloc[index]["Dividends"],
        )
        for index in range(len(frame))
    ]


def _history_frame(history: list[vf_models.StockQuote]) -> pd.DataFrame:
    rows = []
    for quote in history:
        dividend = 0.0
        for action in quote.corp_actions:
            if action.action_type == vf_utils.DIVIDEND:
                if action.amount is None or action.amount < 0:
                    raise ValueError(f"Invalid cash dividend amount for {quote.symbol} on {quote.timestamp_str}")
                dividend += action.amount
        rows.append(
            {
                "Open": quote.open,
                "High": quote.high,
                "Low": quote.low,
                "Close": quote.close,
                "Volume": quote.volume,
                "Dividends": dividend,
                "PriceAdjustment": quote.price_adjustment,
            }
        )
    return pd.DataFrame(
        rows,
        columns=["Open", "High", "Low", "Close", "Volume", "Dividends", "PriceAdjustment"],
        index=pd.DatetimeIndex([quote.timestamp for quote in history], tz=_MARKET_TIMEZONE),
    ).sort_index()

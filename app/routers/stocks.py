import datetime

from fastapi import APIRouter, HTTPException, Path, Query, status

from ..schemas import stocks as schemas
from ..services import market as market_service
from ..services import stocks as stocks_service
from ..services import stocks_vn as stocks_vn_service
from ..utils import vfutils

router = APIRouter(prefix="/stocks", tags=["stocks"])


@router.get("/quotes", response_model=schemas.StockQuotesResponse, response_model_exclude_none=True)
def get_stock_quotes(
    symbols: str = Query(
        description=(
            "Comma-separated stock symbols in Yahoo Finance format (e.g. CBA.AX) or EXCHANGE:CODE "
            "format (e.g. NASDAQ:AAPL). A bare CODE (e.g. AAPL) defaults to a US stock symbol."
        )
    ),
) -> schemas.StockQuotesResponse:
    """Return current quotes for a caller-supplied symbol list.

    Args:
        symbols: Comma-separated Yahoo Finance (``CBA.AX``) or
            ``EXCHANGE:CODE`` (``NASDAQ:AAPL``) symbols. Bare codes such as
            ``AAPL`` default to US stocks. Entries are trimmed, uppercased,
            and deduplicated in first-seen order. Empty entries are not accepted.

    Returns:
        Quotes in ``data``, keyed by input symbols preserved as-is except for
        trimming and uppercasing. Keys are not converted to a single format:
        bare ``CODE`` stays bare (``aapl`` becomes ``AAPL``), ``EXCHANGE:CODE``
        retains its prefix (``nasdaq:aapl`` becomes ``NASDAQ:AAPL``), and Yahoo
        Finance symbols retain their suffixes (``cba.ax`` becomes ``CBA.AX``;
        ``vcb.vn`` becomes ``VCB.VN``). All returned ticker keys are uppercase.
        Unavailable symbols are omitted; no matches produce an empty object.
    """
    symbol_list = []
    symbol_vn_list = []
    seen_symbols = set()
    for symbol in symbols.split(","):
        normalized_symbol = symbol.strip().upper()
        if not normalized_symbol:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="symbols must be a comma-separated list of non-empty stock symbols",
            )
        if normalized_symbol not in seen_symbols:
            seen_symbols.add(normalized_symbol)
            if vfutils.is_vn_symbol(normalized_symbol):
                symbol_vn_list.append(normalized_symbol)
            else:
                symbol_list.append(normalized_symbol)

    quotes = stocks_service.get_stock_quotes(symbol_list)
    quotes_vn = stocks_vn_service.get_stock_quotes(symbol_vn_list)
    quotes.update(quotes_vn)
    return schemas.StockQuotesResponse(status=200, message="ok", data=quotes)


@router.get("/{symbol}/overview", response_model=schemas.SymbolOverviewResponse, response_model_exclude_none=True)
def get_symbol_overview(
    symbol: str = Path(
        description=(
            "Stock symbol in Yahoo Finance format (e.g. CBA.AX) or EXCHANGE:CODE format "
            "(e.g. NASDAQ:AAPL). A bare CODE (e.g. AAPL) defaults to a US stock symbol."
        )
    ),
) -> schemas.SymbolOverviewResponse:
    """Return a summary of a supported financial security.

    Args:
        symbol: Yahoo Finance (``CBA.AX``) or ``EXCHANGE:CODE``
            (``NASDAQ:AAPL``) symbol. A bare code such as ``AAPL`` defaults
            to a US stock.

    Returns:
        The security overview in ``data`` when found; otherwise status 404
        with no ``data`` for an unsupported or missing security.

    """
    # symbol = symbol.strip().upper()
    overview = (
        stocks_vn_service.get_symbol_overview(symbol)
        if vfutils.is_vn_symbol(symbol)
        else stocks_service.get_symbol_overview(symbol)
    )
    if overview is None:
        return schemas.SymbolOverviewResponse(status=404, message="Symbol not found")
    return schemas.SymbolOverviewResponse(status=200, message="ok", data=overview)


@router.get("/{symbol}/info", response_model=schemas.SymbolInfoResponse, response_model_exclude_none=True)
def get_symbol_info(
    symbol: str = Path(
        description=(
            "Stock symbol in Yahoo Finance format (e.g. CBA.AX) or EXCHANGE:CODE format "
            "(e.g. NASDAQ:AAPL). A bare CODE (e.g. AAPL) defaults to a US stock symbol."
        )
    ),
) -> schemas.SymbolInfoResponse:
    """Return detailed information for a supported financial security.

    Args:
        symbol: Yahoo Finance (``CBA.AX``) or ``EXCHANGE:CODE``
            (``NASDAQ:AAPL``) symbol. Bare codes such as ``AAPL`` default to
            US stocks. Input is trimmed and uppercased before lookup.

    Returns:
        Detailed security information in ``data`` when found; otherwise
        status 404 with no ``data`` for an unsupported or missing security.

    """
    # symbol = symbol.strip().upper()
    info = (
        stocks_vn_service.get_symbol_info(symbol)
        if vfutils.is_vn_symbol(symbol)
        else stocks_service.get_symbol_info(symbol)
    )
    if info is None:
        return schemas.SymbolInfoResponse(status=404, message="Symbol not found")
    return schemas.SymbolInfoResponse(status=200, message="ok", data=info)


@router.get("/{symbol}/history", response_model=schemas.StockHistoryResponse, response_model_exclude_none=True)
def get_symbol_history(
    symbol: str = Path(
        description=(
            "Stock symbol in Yahoo Finance format (e.g. CBA.AX) or EXCHANGE:CODE format "
            "(e.g. NASDAQ:AAPL). A bare CODE (e.g. AAPL) defaults to a US stock symbol."
        )
    ),
    days: int = Query(100, description="The number of days of historical data to retrieve."),
) -> schemas.StockHistoryResponse:
    """Return recent daily price history for a financial security.

    Args:
        symbol: Yahoo Finance (``CBA.AX``) or ``EXCHANGE:CODE``
            (``NASDAQ:AAPL``) symbol. Bare codes such as ``AAPL`` default to
            US stocks. Input is trimmed and uppercased before lookup.
        days: Requested history length. The default is 100; zero and negative
            values also use 100.

    Returns:
        Daily observations in ``data``. Available but empty history is an
        empty list; an unsupported symbol omits
        ``data``.
    """
    normalized_days = 100 if days <= 0 else days
    # symbol = symbol.strip().upper()
    hist = (
        stocks_vn_service.get_symbol_history(symbol, normalized_days)
        if vfutils.is_vn_symbol(symbol)
        else stocks_service.get_symbol_history(symbol, normalized_days)
    )
    return schemas.StockHistoryResponse(status=200, message="ok", data=hist)


@router.get(
    "/{symbol}/quote_at/{date_str}", response_model=schemas.StockQuoteAtDateResponse, response_model_exclude_none=True
)
def get_symbol_quote_at_date(
    symbol: str = Path(
        description=(
            "Stock symbol in Yahoo Finance format (e.g. CBA.AX) or EXCHANGE:CODE format "
            "(e.g. NASDAQ:AAPL). A bare CODE (e.g. AAPL) defaults to a US stock symbol."
        )
    ),
    date_str: str = Path(description="The date to fetch the quote for (format: YYYY-MM-DD)."),
) -> schemas.StockQuoteAtDateResponse:
    """Return the latest daily quote on or before a requested date.

    Args:
        symbol: Yahoo Finance (``CBA.AX``) or ``EXCHANGE:CODE``
            (``NASDAQ:AAPL``) symbol. Bare codes such as ``AAPL`` default to
            US stocks. Input is trimmed and uppercased before lookup.
        date_str: Valid calendar date in fixed-width ``YYYY-MM-DD`` form.

    Returns:
        The quote in ``data`` when found; otherwise status 404 with no
        ``data`` for an unsupported symbol or no eligible quote.

    Notes:
        A non-trading date may return the most recent quote within the
        preceding 14 calendar days.
    """
    try:
        if datetime.date.fromisoformat(date_str).isoformat() != date_str:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date must be a valid date in YYYY-MM-DD format",
        ) from exc

    quote = stocks_service.get_stock_quote_at_date(symbol.strip().upper(), date_str)
    if quote is None:
        return schemas.StockQuoteAtDateResponse(status=404, message="Symbol or quote not found")
    return schemas.StockQuoteAtDateResponse(status=200, message="ok", data=quote)


@router.get("/{symbol}/info_debug", response_model=schemas.BaseResponse, response_model_exclude_none=True)
def get_symbol_info_debug(
    symbol: str = Path(description="The stock symbol to inspect, accepting YF format or EXCHANGE:CODE format."),
) -> schemas.BaseResponse:
    """Return raw provider metadata for debugging a symbol lookup.

    Args:
        symbol: Yahoo or ``EXCHANGE:CODE`` symbol. It is trimmed and
            uppercased before lookup.

    Returns:
        An HTTP 200 response envelope with application status 200 and the raw
        metadata object. An empty object is preserved; a null result omits
        ``data``.

    Notes:
        Provider and response-serialization failures surface as HTTP 500 error
        responses.
    """
    info = stocks_service.get_symbol_info_raw(symbol.strip().upper())
    return schemas.BaseResponse(status=200, message="ok", data=info)


@router.get("/index/{index}/companies", response_model=schemas.IndexCompaniesResponse, response_model_exclude_none=True)
def get_index_companies(
    index: str = Path(description="The index to fetch companies for."),
) -> schemas.IndexCompaniesResponse:
    """Return available constituents for a market index.

    Args:
        index: Case-insensitive index identifier; surrounding whitespace is
            ignored. Supported values include
            ASX20, ASX50, ASX100, ASX200, ASX300, HNX30, NASDAQ100, SP400,
            SP500, SP600, VN30, and VN100.

    Returns:
        Companies in ``data``, retaining their published order. A supported
        index with no constituents and an unknown index both return an empty list.

    """
    normalized_index = index.strip().upper()
    companies = []
    if normalized_index in market_service.market_indices.indices:
        companies = list(market_service.market_indices.indices[normalized_index].values())
    return schemas.IndexCompaniesResponse(status=200, message="ok", data=companies)

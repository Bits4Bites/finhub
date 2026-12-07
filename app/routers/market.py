from fastapi import APIRouter, HTTPException, Path, Response

from ..schemas import stocks as schemas_stocks
from ..schemas.base_req_resp import BaseResponse
from ..services import market as services_market

router = APIRouter(prefix="/market", tags=["market"])

SUPPORTED_INDEX_IDS = frozenset(
    {
        "ASX20",
        "ASX50",
        "ASX100",
        "ASX200",
        "ASX300",
        "HNX30",
        "NASDAQ100",
        "SP400",
        "SP500",
        "SP600",
        "VN30",
        "VN100",
    }
)


@router.get(
    "/index/{index_id}",
    deprecated=True,
    response_class=Response,
    responses={
        404: {
            "model": BaseResponse,
            "description": "The requested index is unsupported or unavailable.",
        }
    },
)
def get_market_index(
    index_id: str = Path(
        description=(
            "The market index ID to retrieve. Allowed values: ASX20, ASX50, ASX100, ASX200, ASX300, "
            "HNX30, NASDAQ100, SP400, SP500, SP600, VN30, VN100."
        )
    ),
) -> Response:
    """Return the constituent companies/securities in a market-index snapshot.

    Deprecated:
        Clients should migrate to ``GET /market/index/{country}-{index}/members``,
        for example ``GET /market/index/AU-ASX20/members``. This endpoint remains
        available for existing clients. The replacement uses the standard response
        envelope, names companies with ``name`` instead of ``company``, and does
        not include the snapshot ``date``. Empty or unavailable membership uses
        application status 404 with ``data=[]``.

    Args:
        index_id: Supported market index identifier, matched case-insensitively.

    Returns:
        An ``application/json`` object shaped as ``{"date": "YYYY-MM-DD", "data": [...]}``,
        returned directly without a FinHub response envelope or ``status``/``message``
        fields.

        ``date`` is the snapshot date, not a live quote timestamp. ``data`` is a
        list of constituent objects in published order, not a symbol-keyed mapping.
        An available snapshot with no constituents has an empty ``data`` list.

        Constituent fields are:
        - ``symbol``: Published uppercase ``EXCHANGE:CODE`` identifier, for example
          ``ASX:CBA``, ``NASDAQ:AAPL``, or ``HOSE:VIC``.
        - ``company``: Company or issuer name.
        - ``sector``: Sector or industry label, when provided by the snapshot.
        - ``market_cap``: Integer market capitalization in the reported market
          currency, when provided. No currency code is included.

        Optional fields vary by index and snapshot. A record may include
        ``sector``, ``market_cap``, or both. Unavailable optional fields are
        omitted, not filled with default values. Capitalization values are not
        converted to a common currency.

    Notes:
        This is constituent membership data, not index prices or performance.
        Constituents may not reflect real-time changes. Unsupported or unavailable
        index IDs return HTTP 404.
    """
    normalized_index_id = index_id.upper()
    if normalized_index_id not in SUPPORTED_INDEX_IDS:
        raise HTTPException(status_code=404, detail="Market index not found")

    raw_json = services_market.market_indices.raw_json.get(normalized_index_id)
    if raw_json is None:
        raise HTTPException(status_code=404, detail="Market index not found")

    return Response(content=raw_json, media_type="application/json")


@router.get(
    "/index/{country}-{index}/members",
    response_model=schemas_stocks.IndexCompaniesResponse,
    response_model_exclude_none=True,
)
def get_index_members(
    country: str = Path(
        description=(
            "Country label for the index, such as AU, US, or VN. "
            "The index identifier selects the members; this label does not filter results."
        )
    ),
    index: str = Path(
        description=(
            "Case-insensitive market index identifier; surrounding whitespace is ignored. "
            "Supported values include ASX20, ASX50, ASX100, ASX200, ASX300, HNX30, "
            "NASDAQ100, SP400, SP500, SP600, VN30, and VN100."
        )
    ),
) -> schemas_stocks.IndexCompaniesResponse:
    """Return member company profiles for a market index.

    Args:
        country: Country label, such as ``AU``, ``US``, or ``VN``. The index
            identifier determines membership; this label does not filter results.
        index: Case-insensitive index identifier; surrounding whitespace is
            ignored. Supported values include
            ASX20, ASX50, ASX100, ASX200, ASX300, NASDAQ100, SP400,
            SP500, SP600, VN30, VN100, and HNX30.

    Returns:
        Member profiles in ``data`` as a list in published order, not a
        symbol-keyed mapping. Each profile contains:
        - ``symbol``: Uppercase ``EXCHANGE:CODE`` identifier, for example
          ``ASX:CBA``, ``NASDAQ:AAPL``, or ``HOSE:VCB``.
        - ``name``: Company or issuer name; defaults to the member symbol.
        - ``sector``: Sector or industry label; defaults to the member symbol.
        - ``market_cap``: Integer market capitalization in the reported market
          currency, or 0 when unavailable. No currency code is included.
        - ``country``: The member's country code, such as ``AU``, ``US``, or ``VN``;
          it is not copied from the requested country label.

        Unsupported or unavailable indexes produce application status
        404 and ``data=[]``. No snapshot date is included.

    Notes:
        Use country labels such as ``AU-ASX20``, ``US-NASDAQ100``, or ``VN-VN30``
        in the URL. This is constituent membership data, not live index prices;
        membership and capitalization may not reflect real-time changes.
        Capitalization values are not converted to a common currency.
    """
    normalized_index = index.strip().upper()
    members = []
    if normalized_index in services_market.market_indices.indices:
        members = list(services_market.market_indices.indices[normalized_index].values())

    msg_404 = "Index not supported or unavailable. Supported indexes: ASX20, ASX50, ASX100, ASX200, ASX300, NASDAQ100, SP400, SP500, SP600, VN30, VN100, HNX30."
    return (
        schemas_stocks.IndexCompaniesResponse(status=200, message="ok", data=members)
        if len(members) > 0
        else schemas_stocks.IndexCompaniesResponse(status=404, message=msg_404, data=members)
    )

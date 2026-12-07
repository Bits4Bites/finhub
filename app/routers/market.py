from fastapi import APIRouter, HTTPException, Path, Response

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

    Deprecated: This endpoint remains available for existing clients.

    Args:
        index_id: Supported market index identifier, matched case-insensitively.

    Returns:
        An ``application/json`` object shaped as ``{"date": "YYYY-MM-DD", "data": [...]}``,
        returned directly without a FinHub response envelope or ``status``/``message``
        fields.

        ``date`` is the snapshot date, not a live quote timestamp. ``data`` is a
        list of constituent objects in published order, not a symbol-keyed mapping.
        An available snapshot with no constituents has an empty ``data`` list.

        Each constituent has these fields:
        - ``symbol``: Published uppercase ``EXCHANGE:CODE`` identifier, for example
          ``ASX:CBA``, ``NASDAQ:AAPL``, or ``HOSE:VIC``.
        - ``company``: Company or issuer name.
        - ``sector``: Sector or industry label, when provided by the snapshot.
        - ``market_cap``: Integer market capitalization, when provided. Values for
          ``HNX30``, ``VN30``, and ``VN100`` are in Vietnamese dong (VND).

        ASX/US snapshots provide ``sector``; Vietnamese snapshots provide
        ``market_cap`` instead. Unavailable optional fields are omitted, not
        filled with default values.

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

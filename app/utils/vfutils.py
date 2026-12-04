import vfinance as vf


def is_vn_symbol(symbol: str) -> bool:
    """Check if a symbol is a Vietnamese stock symbol.

    Args:
        symbol: ``EXCHANGE:CODE``, or ``CODE.VN`` identifier.
            Case and surrounding whitespace are ignored by the provider.

    Returns:
        ``True`` if the symbol is a Vietnamese stock symbol; otherwise ``False``.
    """
    normalized_symbol = symbol.strip().upper()
    # a VN symbol is either in the form of "HOSE:CODE", "HNX:CODE" or "UPCOM:CODE" or "CODE.VN"
    return normalized_symbol.startswith(("HOSE:", "HNX:", "UPCOM:")) or normalized_symbol.endswith(".VN")

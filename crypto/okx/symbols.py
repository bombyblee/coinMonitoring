def to_okx_swap(symbol: str) -> str:
    """
    바이낸스식 심볼 -> OKX USDT 무기한 instId.
    BTCUSDT -> BTC-USDT-SWAP  (이미 OKX 형식이면 그대로)
    """
    s = symbol.upper().strip()
    if "-" in s:
        return s
    for quote in ("USDT", "USDC", "USD"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[:-len(quote)]}-{quote}-SWAP"
    raise ValueError(f"Unsupported symbol format: {symbol}")


def to_okx_index(symbol: str) -> str:
    """BTCUSDT / BTC-USDT-SWAP -> BTC-USDT (지수 가격 조회용)"""
    inst = to_okx_swap(symbol)
    return inst.removesuffix("-SWAP")


def from_okx_inst(inst_id: str) -> str:
    """BTC-USDT-SWAP -> BTCUSDT"""
    parts = inst_id.upper().split("-")
    return f"{parts[0]}{parts[1]}" if len(parts) >= 2 else inst_id

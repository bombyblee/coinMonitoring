import asyncio

from .http_client import OkxHttpClient
from .symbols import from_okx_inst, to_okx_swap


class OkxFuturesTrader:
    """
    OKX 계정/포지션 조회 (개인 API, 서명 필요).
    BinanceFuturesTrader처럼 async 메서드 + 내부 동기 호출을 to_thread로 감싼다.
    """

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        passphrase: str,
        base_url: str = "https://www.okx.com",
        simulated: bool = False,
    ):
        self.client = OkxHttpClient(
            base_url=base_url,
            api_key=api_key,
            api_secret=api_secret,
            passphrase=passphrase,
            simulated=simulated,
        )
        self._ct_cache: dict[str, tuple[float, str]] = {}

    # ---------- market ----------
    async def get_last_price(self, symbol: str) -> float:
        def _call():
            d = self.client.get("/api/v5/market/ticker", params={"instId": to_okx_swap(symbol)})
            return float(d[0]["last"])
        return await asyncio.to_thread(_call)

    # ---------- account ----------
    async def get_account_config(self) -> dict:
        """/api/v5/account/config — uid, acctLv(계정 모드), posMode(long_short_mode/net_mode) 등"""
        def _call():
            return self.client.get("/api/v5/account/config", signed=True)[0]
        return await asyncio.to_thread(_call)

    async def get_balance(self, ccy: str | None = None) -> dict:
        """
        /api/v5/account/balance (트레이딩 계정)
        반환: totalEq(USD 환산 총자산), details[ {ccy, eq, cashBal, availBal, frozenBal, upl, ...} ]
        """
        def _call():
            return self.client.get("/api/v5/account/balance", params={"ccy": ccy}, signed=True)[0]
        return await asyncio.to_thread(_call)

    async def get_usdt_balance(self) -> dict:
        """USDT 상세만 추출. 잔고가 없으면 빈 dict."""
        bal = await self.get_balance("USDT")
        return next((d for d in bal.get("details", []) if d.get("ccy") == "USDT"), {})

    def _contract_spec(self, inst_id: str, inst_type: str = "SWAP") -> tuple[float, str]:
        """(ctVal, ctValCcy) 조회 + 캐시. 예: BTC-USDT-SWAP -> (0.01, 'BTC')"""
        if inst_id not in self._ct_cache:
            d = self.client.get(
                "/api/v5/public/instruments",
                params={"instType": inst_type, "instId": inst_id},
            )[0]
            self._ct_cache[inst_id] = (float(d.get("ctVal") or 1), d.get("ctValCcy", ""))
        return self._ct_cache[inst_id]

    def _normalize_position(self, p: dict, inst_type: str) -> dict:
        """
        OKX 포지션에 USDT 기준 공통 필드를 추가 (원본 필드는 그대로 유지).
          symbol       : BTCUSDT
          side         : LONG / SHORT
          size_usdt    : 포지션 규모(USDT, 항상 양수) = |계약수| × ctVal × markPx
          position_amt : 코인 수량, 숏이면 음수 (바이낸스 positionAmt와 동일 의미)
          entry_price, mark_price, unrealized_pnl, leverage, liq_price
        """
        contracts = float(p.get("pos") or 0)
        mark = float(p.get("markPx") or p.get("last") or 0)
        ct_val, ct_ccy = self._contract_spec(p["instId"], inst_type)

        pos_side = (p.get("posSide") or "net").lower()
        if pos_side == "long":
            sign = 1
        elif pos_side == "short":
            sign = -1
        else:  # net 모드: pos 부호가 방향
            sign = 1 if contracts >= 0 else -1

        if ct_ccy.upper() in ("USD", "USDT", "USDC"):
            # 코인 마진(인버스) 계약: 계약 가치가 이미 USD 단위
            size_usdt = abs(contracts) * ct_val
            coin_qty = size_usdt / mark if mark else 0.0
        else:
            coin_qty = abs(contracts) * ct_val
            size_usdt = coin_qty * mark

        def _f(key):
            v = p.get(key)
            return float(v) if v not in (None, "") else None

        return {
            **p,
            "symbol": from_okx_inst(p["instId"]),
            "side": "LONG" if sign > 0 else "SHORT",
            "size_usdt": size_usdt,
            "position_amt": sign * coin_qty,
            "entry_price": _f("avgPx"),
            "mark_price": mark or None,
            "unrealized_pnl": _f("upl"),
            "leverage": _f("lever"),
            "liq_price": _f("liqPx"),
        }

    async def get_positions(self, symbol: str | None = None, inst_type: str = "SWAP") -> list:
        """
        /api/v5/account/positions — 보유 포지션 (pos != 0 인 것만 반환됨)
        OKX의 pos는 '계약 수'라서, USDT 기준 공통 필드(size_usdt 등)를 붙여서 반환한다.
        → _normalize_position 참고
        """
        def _call():
            params = {"instType": inst_type}
            if symbol:
                params["instId"] = to_okx_swap(symbol)
            raw = self.client.get("/api/v5/account/positions", params=params, signed=True)
            return [
                self._normalize_position(p, inst_type)
                for p in raw
                if abs(float(p.get("pos") or 0)) > 0
            ]
        return await asyncio.to_thread(_call)

    async def get_funding_balance(self, ccy: str | None = None) -> list:
        """/api/v5/asset/balances — 펀딩 계정(입출금 지갑) 잔고"""
        def _call():
            return self.client.get("/api/v5/asset/balances", params={"ccy": ccy}, signed=True)
        return await asyncio.to_thread(_call)

    async def get_open_orders(self, symbol: str | None = None, inst_type: str = "SWAP") -> list:
        """/api/v5/trade/orders-pending — 미체결 일반 주문"""
        def _call():
            params = {"instType": inst_type}
            if symbol:
                params["instId"] = to_okx_swap(symbol)
            return self.client.get("/api/v5/trade/orders-pending", params=params, signed=True)
        return await asyncio.to_thread(_call)

    async def get_fills(self, symbol: str | None = None, limit: int = 100, inst_type: str = "SWAP") -> list:
        """/api/v5/trade/fills — 최근 3일 체결 내역"""
        def _call():
            params = {"instType": inst_type, "limit": limit}
            if symbol:
                params["instId"] = to_okx_swap(symbol)
            return self.client.get("/api/v5/trade/fills", params=params, signed=True)
        return await asyncio.to_thread(_call)

    async def get_instrument(self, symbol: str) -> dict:
        """/api/v5/public/instruments — ctVal(계약 크기), lotSz, minSz, tickSz 등"""
        def _call():
            d = self.client.get(
                "/api/v5/public/instruments",
                params={"instType": "SWAP", "instId": to_okx_swap(symbol)},
            )
            return d[0]
        return await asyncio.to_thread(_call)

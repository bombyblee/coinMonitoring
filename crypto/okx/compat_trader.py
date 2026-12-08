"""
OKX 트레이더 — BinanceFuturesTrader와 같은 인터페이스(메서드명·인자·응답 필드)를 제공한다.

기존 주문 경로(OrderService, SignalExecutor, SlTpMonitor, close/orders 명령, TradeLogger,
DrawdownGuard)가 바이낸스 형식을 기대하므로, 여기서 OKX ↔ 바이낸스 형식을 변환한다.

단위 규칙 (바이낸스와 동일하게 맞춤)
- quantity  : 코인 수량 (OKX 계약 수 = quantity / ctVal 로 내부 변환, lotSz 단위로 내림)
- side      : "BUY" / "SELL"
- 응답      : orderId / status / avgPrice / executedQty(코인) / algoId ...

포지션 모드
- long_short_mode: 진입은 BUY→long, SELL→short / 청산은 SELL→long, BUY→short 로 posSide 지정
- net_mode       : posSide 없이 청산은 reduceOnly
증거금 모드(tdMode): 신규 진입은 OKX_TD_MODE(기본 cross), 청산·TP/SL은 보유 포지션의 mgnMode를 따른다.
"""
from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from .futures_trader import OkxFuturesTrader
from .symbols import from_okx_inst, to_okx_swap

_STATE_MAP = {
    "live": "NEW",
    "partially_filled": "PARTIALLY_FILLED",
    "filled": "FILLED",
    "canceled": "CANCELED",
    "mmp_canceled": "CANCELED",
}


def _d(x) -> Decimal:
    return Decimal(str(x))


class _OkxCompatClient:
    """trader.client.* 로 호출되는 바이낸스 UMFutures 호환 동기 메서드 모음."""

    def __init__(self, owner: "OkxCompatTrader"):
        self._o = owner

    def account(self) -> dict:
        bal = self._o.http.get("/api/v5/account/balance", params={"ccy": "USDT"}, signed=True)[0]
        usdt = next((d for d in bal.get("details", []) if d.get("ccy") == "USDT"), {})
        return {
            "totalWalletBalance": usdt.get("cashBal") or "0",
            "totalMarginBalance": usdt.get("eq") or "0",
            "totalUnrealizedProfit": usdt.get("upl") or "0",
            "availableBalance": usdt.get("availBal") or "0",
            "assets": [],
        }

    def get_position_risk(self, symbol: str | None = None) -> list[dict]:
        params = {"instType": "SWAP"}
        if symbol:
            params["instId"] = to_okx_swap(symbol)
        raw = self._o.http.get("/api/v5/account/positions", params=params, signed=True)
        out = []
        for p in raw:
            if abs(float(p.get("pos") or 0)) <= 0:
                continue
            n = self._o.base._normalize_position(p, "SWAP")
            out.append({
                "symbol": n["symbol"],
                "positionAmt": str(n["position_amt"]),
                "entryPrice": str(n["entry_price"] or 0),
                "markPrice": str(n["mark_price"] or 0),
                "unRealizedProfit": str(n["unrealized_pnl"] or 0),
                "leverage": p.get("lever") or "",
                "liquidationPrice": p.get("liqPx") or "0",
                "positionSide": (p.get("posSide") or "net").upper(),
                "marginType": p.get("mgnMode"),
            })
        return out

    def exchange_info(self) -> dict:
        """LOT_SIZE를 코인 단위로 환산 (stepSize = lotSz × ctVal) — symbol_rules.load_symbol_rules 호환."""
        rows = self._o.http.get("/api/v5/public/instruments", params={"instType": "SWAP"})
        symbols = []
        for r in rows:
            if r.get("settleCcy") != "USDT":
                continue
            ct = _d(r.get("ctVal") or 1)
            symbols.append({
                "symbol": from_okx_inst(r["instId"]),
                "filters": [{
                    "filterType": "LOT_SIZE",
                    "stepSize": str(_d(r["lotSz"]) * ct),
                    "minQty": str(_d(r["minSz"]) * ct),
                }],
            })
        return {"symbols": symbols}


class OkxCompatTrader:
    exchange = "okx"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        passphrase: str,
        base_url: str = "https://www.okx.com",
        simulated: bool = False,
        td_mode: str | None = None,
    ):
        self.base = OkxFuturesTrader(api_key, api_secret, passphrase, base_url=base_url, simulated=simulated)
        self.http = self.base.client
        self.client = _OkxCompatClient(self)
        self.td_mode = td_mode or os.getenv("OKX_TD_MODE", "cross")
        self._inst_cache: dict[str, dict] = {}
        self._pos_mode: str | None = None

    # ── 내부 헬퍼 (동기) ────────────────────────────────────────────────────

    def _inst(self, symbol: str) -> dict:
        inst_id = to_okx_swap(symbol)
        if inst_id not in self._inst_cache:
            self._inst_cache[inst_id] = self.http.get(
                "/api/v5/public/instruments", params={"instType": "SWAP", "instId": inst_id}
            )[0]
        return self._inst_cache[inst_id]

    def _hedge_mode(self) -> bool:
        if self._pos_mode is None:
            self._pos_mode = self.http.get("/api/v5/account/config", signed=True)[0].get("posMode", "net_mode")
        return self._pos_mode == "long_short_mode"

    def _to_contracts(self, symbol: str, qty: float) -> str:
        inst = self._inst(symbol)
        lot = _d(inst["lotSz"])
        contracts = (_d(qty) / _d(inst.get("ctVal") or 1) / lot).to_integral_value(rounding=ROUND_DOWN) * lot
        if contracts < _d(inst["minSz"]):
            raise ValueError(
                f"OKX 최소 주문 수량 미달: {qty} {symbol} → {contracts}계약 (최소 {inst['minSz']}계약, "
                f"1계약={inst.get('ctVal')} {inst.get('ctValCcy')})"
            )
        return format(contracts.normalize(), "f")

    def _from_contracts(self, symbol: str, contracts) -> float:
        if contracts in (None, ""):
            return 0.0
        return float(_d(contracts) * _d(self._inst(symbol).get("ctVal") or 1))

    def _fmt_px(self, symbol: str, price: float) -> str:
        tick = _d(self._inst(symbol)["tickSz"])
        px = (_d(price) / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
        return format(px.normalize(), "f")

    def _pos_side(self, side: str, closing: bool) -> str | None:
        """바이낸스 side + 진입/청산 여부 → OKX posSide (양방향 모드에서만)."""
        if not self._hedge_mode():
            return None
        side = side.upper()
        if closing:
            return "long" if side == "SELL" else "short"
        return "long" if side == "BUY" else "short"

    def _position_mgn_mode(self, symbol: str, pos_side: str | None) -> str:
        """청산/TP·SL 대상 포지션의 증거금 모드 (없으면 기본 td_mode)."""
        try:
            rows = self.http.get(
                "/api/v5/account/positions",
                params={"instType": "SWAP", "instId": to_okx_swap(symbol)},
                signed=True,
            )
            for p in rows:
                if abs(float(p.get("pos") or 0)) <= 0:
                    continue
                if pos_side is None or (p.get("posSide") or "net") == pos_side:
                    return p.get("mgnMode") or self.td_mode
        except Exception:
            pass
        return self.td_mode

    def _place(self, symbol: str, side: str, ord_type: str, quantity: float,
               price: float | None = None, closing: bool = False) -> dict:
        pos_side = self._pos_side(side, closing)
        body = {
            "instId": to_okx_swap(symbol),
            "tdMode": self._position_mgn_mode(symbol, pos_side) if closing else self.td_mode,
            "side": side.lower(),
            "ordType": ord_type,
            "sz": self._to_contracts(symbol, quantity),
        }
        if pos_side:
            body["posSide"] = pos_side
        elif closing:
            body["reduceOnly"] = True
        if price is not None:
            body["px"] = self._fmt_px(symbol, price)
        res = self.http.post("/api/v5/trade/order", body=body)[0]
        return {"orderId": res["ordId"], "clientOrderId": res.get("clOrdId"), "symbol": symbol}

    def _query(self, symbol: str, order_id) -> dict:
        o = self.http.get(
            "/api/v5/trade/order",
            params={"instId": to_okx_swap(symbol), "ordId": str(order_id)},
            signed=True,
        )[0]
        return {
            "orderId": o["ordId"],
            "symbol": symbol,
            "status": _STATE_MAP.get(o.get("state"), o.get("state", "UNKNOWN").upper()),
            "side": o.get("side", "").upper(),
            "type": o.get("ordType", "").upper(),
            "price": o.get("px") or "0",
            "avgPrice": o.get("avgPx") or "0",
            "origQty": str(self._from_contracts(symbol, o.get("sz"))),
            "executedQty": str(self._from_contracts(symbol, o.get("accFillSz"))),
            "updateTime": int(o.get("uTime") or 0),
        }

    def _place_market_and_wait(self, symbol: str, side: str, quantity: float, closing: bool) -> dict:
        """시장가 주문 후 체결 결과(avgPrice/executedQty)를 짧게 폴링해서 바이낸스 응답처럼 반환."""
        placed = self._place(symbol, side, "market", quantity, closing=closing)
        last = {**placed, "status": "NEW", "avgPrice": "0", "executedQty": "0"}
        for _ in range(10):
            time.sleep(0.3)
            try:
                last = self._query(symbol, placed["orderId"])
            except Exception:
                continue
            if last["status"] in ("FILLED", "CANCELED"):
                break
        return last

    def _algo(self, symbol: str, side: str, kind: str, stop_price: float, quantity: float | None) -> dict:
        """TP/SL 조건부 시장가 주문 (트리거 기준: 마크가)."""
        pos_side = self._pos_side(side, closing=True)
        body = {
            "instId": to_okx_swap(symbol),
            "tdMode": self._position_mgn_mode(symbol, pos_side),
            "side": side.lower(),
            "ordType": "conditional",
            f"{kind}TriggerPx": self._fmt_px(symbol, stop_price),
            f"{kind}OrdPx": "-1",            # 트리거 시 시장가
            f"{kind}TriggerPxType": "mark",
        }
        if quantity is not None:
            body["sz"] = self._to_contracts(symbol, quantity)
        else:
            body["closeFraction"] = "1"      # 포지션 전량 (바이낸스 closePosition=true 대응)
        if pos_side:
            body["posSide"] = pos_side
        else:
            body["reduceOnly"] = True
        res = self.http.post("/api/v5/trade/order-algo", body=body)[0]
        return {"algoId": res["algoId"], "symbol": symbol}

    # ── BinanceFuturesTrader 호환 async API ──────────────────────────────────

    async def get_last_price(self, symbol: str) -> float:
        return await self.base.get_last_price(symbol)

    async def new_market_order(self, symbol: str, side: str, quantity: float) -> dict:
        return await asyncio.to_thread(self._place_market_and_wait, symbol, side, quantity, False)

    async def new_limit_order(self, symbol: str, side: str, quantity: float, price: float, tif: str = "GTC") -> dict:
        def _call():
            placed = self._place(symbol, side, "limit", quantity, price=price)
            return {**placed, "status": "NEW"}
        return await asyncio.to_thread(_call)

    async def query_order(self, symbol: str, order_id) -> dict:
        return await asyncio.to_thread(self._query, symbol, order_id)

    async def new_close_market_order(self, symbol: str, side: str, quantity: float) -> dict:
        return await asyncio.to_thread(self._place_market_and_wait, symbol, side, quantity, True)

    async def new_take_profit_order(self, symbol: str, side: str, stop_price: float, quantity: float = None) -> dict:
        return await asyncio.to_thread(self._algo, symbol, side, "tp", stop_price, quantity)

    async def new_stop_loss_order(self, symbol: str, side: str, stop_price: float, quantity: float = None) -> dict:
        return await asyncio.to_thread(self._algo, symbol, side, "sl", stop_price, quantity)

    async def get_open_orders(self, symbol: str = None) -> list:
        """일반 미체결 + TP/SL 조건부 주문을 바이낸스 형식으로."""
        def _call():
            params = {"instType": "SWAP"}
            if symbol:
                params["instId"] = to_okx_swap(symbol)
            out = []
            for o in self.http.get("/api/v5/trade/orders-pending", params=params, signed=True):
                sym = from_okx_inst(o["instId"])
                out.append({
                    "symbol": sym,
                    "orderId": o["ordId"],
                    "side": o.get("side", "").upper(),
                    "type": o.get("ordType", "").upper(),
                    "price": o.get("px") or "0",
                    "stopPrice": "0",
                    "origQty": str(self._from_contracts(sym, o.get("sz"))),
                })
            for o in self.http.get(
                "/api/v5/trade/orders-algo-pending", params={**params, "ordType": "conditional"}, signed=True,
            ):
                sym = from_okx_inst(o["instId"])
                is_tp = bool(o.get("tpTriggerPx"))
                qty = (
                    str(self._from_contracts(sym, o.get("sz")))
                    if o.get("sz") not in (None, "", "0") else "전량"
                )
                out.append({
                    "symbol": sym,
                    "orderId": o["algoId"],
                    "side": o.get("side", "").upper(),
                    "type": "TAKE_PROFIT_MARKET" if is_tp else "STOP_MARKET",
                    "price": "0",
                    "stopPrice": o.get("tpTriggerPx") if is_tp else o.get("slTriggerPx") or "0",
                    "origQty": qty,
                })
            return out
        return await asyncio.to_thread(_call)

    async def get_user_trades(self, symbol: str, start_time: int = None, limit: int = 100) -> list:
        """체결 내역 (/trade/fills-history, 최근 3개월) → 바이낸스 userTrades 형식."""
        def _call():
            params = {"instType": "SWAP", "instId": to_okx_swap(symbol), "limit": min(limit, 100)}
            if start_time:
                params["begin"] = start_time
            out = []
            for f in self.http.get("/api/v5/trade/fills-history", params=params, signed=True):
                out.append({
                    "symbol": symbol,
                    "id": f.get("tradeId"),
                    "orderId": f.get("ordId"),
                    "side": f.get("side", "").upper(),
                    "price": f.get("fillPx") or "0",
                    "qty": str(self._from_contracts(symbol, f.get("fillSz"))),
                    "realizedPnl": f.get("fillPnl") or "0",
                    "commission": str(abs(float(f.get("fee") or 0))),
                    "commissionAsset": f.get("feeCcy"),
                    "time": int(f.get("ts") or 0),
                })
            return out
        return await asyncio.to_thread(_call)

    async def exchange_info(self) -> dict:
        return await asyncio.to_thread(self.client.exchange_info)

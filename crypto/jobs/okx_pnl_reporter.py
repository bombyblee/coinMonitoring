from __future__ import annotations

import asyncio
import time

from crypto.jobs.base import ReporterJobBase
from crypto.jobs.pnl_reporter import build_pnl_report_text, snapshot_to_live
from crypto.jobs.replace_message import DailyReplacingPoster
from crypto.okx.symbols import from_okx_inst, to_okx_swap


class OkxPnlReporterJob(ReporterJobBase):
    """
    OKX 선물 계좌 스냅샷 리포트. 바이낸스 PnlReporterJob과 같은 메시지 포맷을 사용한다.
    trader: OkxFuturesTrader, market_api: OkxFuturesMarketApi
    """

    EXCHANGE = "okx"
    TITLE = "📊 Futures 상태 리포트 (OKX)"

    def __init__(self, trader, messenger, state, market_api=None):
        super().__init__(messenger=messenger, state=state)
        self.trader = trader
        self.market_api = market_api
        self._last_bill_ms = int(time.time() * 1000) - 48 * 60 * 60 * 1000
        self._cumulative_funding = 0.0
        # 같은 날이면 이전 리포트를 지우고 새로 보냄
        self._poster = DailyReplacingPoster(messenger, key="pnl_okx")

    def interval_sec(self) -> int:
        return int(getattr(self.state, "pnl_freq_sec", 600))

    async def _fetch_funding_fee(self) -> float:
        """/api/v5/account/bills type=8(펀딩비) — 마지막 조회 이후 USDT 펀딩비 합계를 누적."""
        def _call():
            return self.trader.client.get(
                "/api/v5/account/bills",
                params={"instType": "SWAP", "type": "8", "begin": self._last_bill_ms, "limit": 100},
                signed=True,
            )
        rows = await asyncio.to_thread(_call)
        delta = 0.0
        newest = self._last_bill_ms
        for r in rows:
            if r.get("ccy") != "USDT":
                continue
            delta += float(r.get("balChg") or 0.0)
            newest = max(newest, int(r.get("ts") or newest))
        if rows:
            self._last_bill_ms = newest + 1
        self._cumulative_funding += delta
        return delta

    async def _fetch_last_prices(self, symbols: list[str]) -> dict[str, float]:
        if not self.market_api or not symbols:
            return {}

        async def _one(sym: str):
            try:
                px = await asyncio.to_thread(self.market_api.fetch_last_price, sym)
                return sym, float(px)
            except Exception:
                return sym, float("nan")

        return dict(await asyncio.gather(*[_one(s) for s in symbols]))

    async def _fetch_funding_rates(self, symbols: list[str]) -> dict[str, dict]:
        """symbol → {rate, interval_h}. 주기는 nextFundingTime - fundingTime 으로 계산(없으면 8h)."""
        async def _one(sym: str):
            try:
                d = await asyncio.to_thread(
                    self.trader.client.get,
                    "/api/v5/public/funding-rate",
                    {"instId": to_okx_swap(sym)},
                )
                r = d[0]
                rate = float(r.get("fundingRate") or 0.0)
                interval_h = 8
                ft, nft = r.get("fundingTime"), r.get("nextFundingTime")
                if ft and nft:
                    h = round((int(nft) - int(ft)) / 3_600_000)
                    if h > 0:
                        interval_h = h
                return sym, {"rate": rate, "interval_h": interval_h}
            except Exception:
                return sym, {"rate": 0.0, "interval_h": 8}

        return dict(await asyncio.gather(*[_one(s) for s in symbols]))

    async def collect_snapshot(self) -> dict:
        """계좌 + 보유 포지션 스냅샷 (텔레그램 리포트 / DB 저장 공용, 바이낸스와 같은 키)."""
        ts = int(time.time() * 1000)

        # 1) account summary (USDT 기준)
        usdt = await self.trader.get_usdt_balance()
        wallet = float(usdt.get("cashBal") or 0.0)      # 바이낸스 totalWalletBalance 대응
        margin_bal = float(usdt.get("eq") or 0.0)       # 바이낸스 totalMarginBalance 대응 (wallet + uPnL)
        upnl = float(usdt.get("upl") or 0.0)

        # 2) positions — get_positions가 USDT 기준 공통 필드를 붙여서 반환
        raw = [p for p in await self.trader.get_positions() if abs(p["position_amt"]) >= 1e-12]
        raw.sort(key=lambda p: p["symbol"])
        symbols = list(dict.fromkeys(p["symbol"] for p in raw))

        # 3) last prices + funding rates
        last_map, rate_map = await asyncio.gather(
            self._fetch_last_prices(symbols),
            self._fetch_funding_rates(symbols),
        )

        positions = []
        for p in raw:
            sym = p["symbol"]
            info = rate_map.get(sym, {"rate": 0.0, "interval_h": 8})
            positions.append({
                "symbol": sym,
                "side": p["side"],
                "position_amt": p["position_amt"],
                "entry_price": p["entry_price"] or 0.0,
                "mark_price": p["mark_price"],
                "last_price": last_map.get(sym),
                "unrealized_pnl": p["unrealized_pnl"] or 0.0,
                "leverage": p["leverage"],
                "liq_price": p["liq_price"],
                "funding_rate": info["rate"],
                "funding_interval_h": info["interval_h"],
                "lev_display": p.get("lever"),
                "liq_display": p.get("liqPx") or "0",
            })

        return {
            "exchange": "okx",
            "ts": ts,
            "wallet": wallet,
            "margin_bal": margin_bal,
            "upnl": upnl,
            "positions": positions,
            "last_map": last_map,
            "rate_map": rate_map,
        }

    async def _tick(self, chat_id: str) -> None:
        snap = await self.collect_snapshot()

        # 실제 지급된 funding fee 누적
        funding_delta = await self._fetch_funding_fee()

        text = build_pnl_report_text(
            wallet=snap["wallet"],
            margin_bal=snap["margin_bal"],
            upnl=snap["upnl"],
            cumulative_funding=self._cumulative_funding,
            funding_delta=funding_delta,
            live=snapshot_to_live(snap),
            last_map=snap["last_map"],
            rate_map=snap["rate_map"],
            title=self.TITLE,
        )
        await self._poster.post(chat_id, text)

    # ---------- DB 적재용 (FuturesDbJob) ----------
    def fetch_ledger(self, start_ms: int, end_ms: int) -> list[dict]:
        """
        트레이딩 계정 원장 전체 (/api/v5/account/bills-archive, 모든 type, 최대 약 3개월).
        최신순으로 오므로 after=billId 로 과거 방향 페이지네이션.
        """
        out: list[dict] = []
        after = None
        while True:
            params = {"begin": start_ms, "end": end_ms, "limit": 100}
            if after:
                params["after"] = after
            rows = self.trader.client.get("/api/v5/account/bills-archive", params=params, signed=True)
            for r in rows:
                out.extend(_okx_bill_to_ledger(r))
            if len(rows) < 100:
                break
            after = rows[-1]["billId"]
            time.sleep(0.5)  # bills-archive rate limit (5회/2초)
        return out

    def fetch_funding_rate_history(self, symbol: str, start_ms: int) -> list[dict]:
        """
        페어의 과거 펀딩비율 (/api/v5/public/funding-rate-history, 최대 약 3개월).
        최신순으로 오므로 after=fundingTime 으로 과거 방향 페이지네이션.
        """
        inst_id = to_okx_swap(symbol)
        out: list[dict] = []
        after = None
        while True:
            params = {"instId": inst_id, "limit": 400}
            if after:
                params["after"] = after
            rows = self.trader.client.get("/api/v5/public/funding-rate-history", params=params)
            stop = False
            for r in rows:
                ft = int(r["fundingTime"])
                if ft < start_ms:
                    stop = True
                    break
                out.append({
                    "funding_time": ft,
                    "funding_rate": float(r.get("fundingRate") or 0.0),
                    "realized_rate": float(r["realizedRate"]) if r.get("realizedRate") else None,
                    "mark_price": None,
                })
            if stop or len(rows) < 400:
                break
            after = rows[-1]["fundingTime"]
            time.sleep(0.2)
        out.reverse()  # 오래된 순
        return out


# okx bill type → category (거래성 type은 pnl/fee로 분리하므로 여기엔 비거래 type만)
_OKX_TRANSFER_TYPES = {"1", "6", "12", "15", "32"}  # 이체, 증거금 이체, 전략 이체, quick margin, 포지션 이동
_OKX_FUNDING_TYPE = "8"


def _okx_bill_to_ledger(r: dict) -> list[dict]:
    """
    OKX bill 1건 → ledger 행 목록.
    - type 8 (펀딩비): pnl 칸에 펀딩비가 들어 있으므로 balChg 전체를 FUNDING_FEE로
    - 이체 type: balChg 전체를 TRANSFER로
    - 그 외 (체결, 청산, ADL, 정산 등): pnl → REALIZED_PNL, fee → COMMISSION,
      나머지(balChg - pnl - fee)는
        · 파생(SWAP/FUTURES/OPTION): 격리마진 증거금 이동 → MARGIN_MOVE (eq 불변, 손익 아님)
        · 현물(SPOT): 매수/매도 대금 → CONVERSION (USDT↔코인 전환, 손익 아님)
        · 그 외: OTHER
    """
    bill_id = str(r["billId"])
    btype = str(r.get("type", ""))
    raw_type = f"{btype}:{r.get('subType', '')}"
    base = {
        "ts": int(r["ts"]),
        "symbol": from_okx_inst(r["instId"]) if r.get("instId") else "",
        "raw_type": raw_type,
        "asset": r.get("ccy"),
    }
    bal_chg = float(r.get("balChg") or 0.0)

    if btype == _OKX_FUNDING_TYPE:
        return [{**base, "entry_id": f"{bill_id}:bal", "category": "FUNDING_FEE", "amount": bal_chg}]
    if btype in _OKX_TRANSFER_TYPES:
        return [{**base, "entry_id": f"{bill_id}:bal", "category": "TRANSFER", "amount": bal_chg}]

    pnl = float(r.get("pnl") or 0.0)
    fee = float(r.get("fee") or 0.0)
    rows = []
    if pnl:
        rows.append({**base, "entry_id": f"{bill_id}:pnl", "category": "REALIZED_PNL", "amount": pnl})
    if fee:
        rows.append({**base, "entry_id": f"{bill_id}:fee", "category": "COMMISSION", "amount": fee})
    rest = bal_chg - pnl - fee
    if abs(rest) > 1e-12 or not rows:
        inst_type = r.get("instType", "")
        if inst_type in ("SWAP", "FUTURES", "OPTION"):
            category = "MARGIN_MOVE"
        elif inst_type == "SPOT":
            category = "CONVERSION"
        else:
            category = "OTHER"
        rows.append({**base, "entry_id": f"{bill_id}:bal", "category": category, "amount": rest})
    return rows

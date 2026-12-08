from __future__ import annotations

import asyncio
import time

from crypto.jobs.base import ReporterJobBase
from crypto.jobs.pnl_reporter import build_pnl_report_text
from crypto.okx.symbols import to_okx_swap


class OkxPnlReporterJob(ReporterJobBase):
    """
    OKX 선물 계좌 스냅샷 리포트. 바이낸스 PnlReporterJob과 같은 메시지 포맷을 사용한다.
    trader: OkxFuturesTrader, market_api: OkxFuturesMarketApi
    """

    TITLE = "📊 Futures 상태 리포트 (OKX)"

    def __init__(self, trader, messenger, state, market_api=None):
        super().__init__(messenger=messenger, state=state)
        self.trader = trader
        self.market_api = market_api
        self._last_bill_ms = int(time.time() * 1000) - 48 * 60 * 60 * 1000
        self._cumulative_funding = 0.0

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

    async def _tick(self, chat_id: str) -> None:
        # 1) account summary (USDT 기준)
        usdt = await self.trader.get_usdt_balance()
        wallet = float(usdt.get("cashBal") or 0.0)      # 바이낸스 totalWalletBalance 대응
        margin_bal = float(usdt.get("eq") or 0.0)       # 바이낸스 totalMarginBalance 대응 (wallet + uPnL)
        upnl = float(usdt.get("upl") or 0.0)

        # 2) positions — get_positions가 USDT 기준 공통 필드를 붙여서 반환
        pos = await self.trader.get_positions()
        live = []
        for p in pos:
            amt = p["position_amt"]  # 코인 수량, 숏 음수
            if abs(amt) < 1e-12:
                continue
            live.append((
                p["symbol"],
                amt,
                p["entry_price"] or 0.0,
                p["unrealized_pnl"] or 0.0,
                p.get("lever"),
                p.get("liqPx") or "0",
            ))
        live.sort(key=lambda x: x[0])
        symbols = [x[0] for x in live]

        # 3) last prices + funding rates
        last_map, rate_map = await asyncio.gather(
            self._fetch_last_prices(symbols),
            self._fetch_funding_rates(symbols),
        )

        # 4) 실제 지급된 funding fee 누적
        funding_delta = await self._fetch_funding_fee()

        text = build_pnl_report_text(
            wallet=wallet,
            margin_bal=margin_bal,
            upnl=upnl,
            cumulative_funding=self._cumulative_funding,
            funding_delta=funding_delta,
            live=live,
            last_map=last_map,
            rate_map=rate_map,
            title=self.TITLE,
        )
        await self.messenger.post_message(chat_id, text)

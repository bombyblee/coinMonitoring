# jobs/pnl_job.py
from __future__ import annotations
import asyncio, time
from crypto.jobs.base import ReporterJobBase
from crypto.jobs.replace_message import DailyReplacingPoster

class PnlReporterJob(ReporterJobBase):
    EXCHANGE = "binance"

    def __init__(self, trader, messenger, state, market_api=None):
        super().__init__(messenger=messenger, state=state)
        self.trader = trader
        self.market_api = market_api
        # 같은 날이면 이전 리포트를 지우고 새로 보냄
        self._poster = DailyReplacingPoster(messenger, key="pnl_binance")
        self._last_income_ms = int(time.time() * 1000) - 48 * 60 * 60 * 1000
        self._cumulative_funding = 0.0
        self._funding_interval_cache: dict[str, int] = {}  # symbol → fundingIntervalHours

    def _get_interval_h(self, symbol: str) -> int:
        if not self._funding_interval_cache:
            try:
                rows = self.trader.client.sign_request("GET", "/fapi/v1/fundingInfo", {})
                self._funding_interval_cache = {r["symbol"]: int(r["fundingIntervalHours"]) for r in rows}
            except Exception:
                pass
        return self._funding_interval_cache.get(symbol, 8)

    def interval_sec(self) -> int:
        return int(getattr(self.state, "pnl_freq_sec", 600))

    async def _fetch_funding_fee(self, symbol: str | None = None) -> float:
        def _call():
            params = dict(
                incomeType="FUNDING_FEE",
                startTime=self._last_income_ms,
                limit=1000,
            )
            if symbol:
                params["symbol"] = symbol
            return self.trader.client.get_income_history(**params)
        rows = await asyncio.to_thread(_call)
        delta = 0.0
        newest = self._last_income_ms
        for r in rows:
            delta += float(r.get("income", 0.0))
            newest = max(newest, int(r.get("time", newest)))
        if rows:
            self._last_income_ms = newest + 1
        self._cumulative_funding += delta
        return delta

    async def _fetch_last_prices(self, symbols: list[str]) -> dict[str, float]:
        """
        symbols의 last price를 dict로 반환.
        market_api가 아래 중 하나를 제공한다고 가정하고 최대한 활용:
        - fetch_last_prices(symbols) -> dict[symbol]=price
        - fetch_last_price(symbol) -> float
        없으면 빈 dict 반환
        """
        if not self.market_api or not symbols:
            return {}

        # 1) bulk 메서드가 있으면 그게 베스트
        bulk = getattr(self.market_api, "fetch_last_prices", None)
        if callable(bulk):
            return await asyncio.to_thread(bulk, symbols)

        # 2) 없으면 심볼별로 호출
        one = getattr(self.market_api, "fetch_last_price", None)
        if not callable(one):
            return {}

        async def _one(sym: str):
            try:
                px = await asyncio.to_thread(one, sym)
                return sym, float(px)
            except Exception:
                return sym, float("nan")

        pairs = await asyncio.gather(*[_one(s) for s in symbols])
        return {s: p for s, p in pairs}

    async def _fetch_funding_rates(self, symbols: list[str]) -> dict[str, dict]:
        """보유 심볼별 펀딩 정보 조회. symbol → {rate, interval_h}"""
        async def _one(sym: str):
            try:
                r = await asyncio.to_thread(self.trader.client.mark_price, symbol=sym)
                rate = float(r.get("lastFundingRate", 0.0))
                interval_h = await asyncio.to_thread(self._get_interval_h, sym)
                mark = float(r["markPrice"]) if r.get("markPrice") else None
                return sym, {"rate": rate, "interval_h": interval_h, "mark": mark}
            except Exception:
                return sym, {"rate": 0.0, "interval_h": 8}
        pairs = await asyncio.gather(*[_one(s) for s in symbols])
        return dict(pairs)

    async def collect_snapshot(self) -> dict:
        """
        계좌 + 보유 포지션 스냅샷 (텔레그램 리포트 / DB 저장 공용).
        positions 항목은 거래소 공통 키를 사용한다 (OkxPnlReporterJob.collect_snapshot과 동일).
        """
        ts = int(time.time() * 1000)

        # 1) account summary
        acc = await asyncio.to_thread(self.trader.client.account)
        wallet = float(acc.get("totalWalletBalance", 0.0))
        upnl = float(acc.get("totalUnrealizedProfit", 0.0))
        margin_bal = float(acc.get("totalMarginBalance", 0.0))

        # 2) positions (non-zero only)
        pos = await asyncio.to_thread(self.trader.client.get_position_risk)
        raw = [p for p in pos if abs(float(p.get("positionAmt", 0.0))) >= 1e-12]
        raw.sort(key=lambda p: p["symbol"])  # 심볼명 알파벳 고정 정렬
        symbols = list(dict.fromkeys(p["symbol"] for p in raw))

        # 3) last prices + funding rates
        last_map, rate_map = await asyncio.gather(
            self._fetch_last_prices(symbols),
            self._fetch_funding_rates(symbols),
        )

        positions = []
        for p in raw:
            sym = p["symbol"]
            amt = float(p.get("positionAmt", 0.0))
            info = rate_map.get(sym, {"rate": 0.0, "interval_h": 8})
            mark = float(p["markPrice"]) if p.get("markPrice") else info.get("mark")
            positions.append({
                "symbol": sym,
                "side": "LONG" if amt > 0 else "SHORT",
                "position_amt": amt,
                "entry_price": float(p.get("entryPrice", 0.0)),
                "mark_price": mark,
                "last_price": last_map.get(sym),
                "unrealized_pnl": float(p.get("unRealizedProfit", 0.0)),
                "leverage": _to_float(p.get("leverage")),
                "liq_price": _to_float(p.get("liquidationPrice")),
                "funding_rate": info["rate"],
                "funding_interval_h": info["interval_h"],
                # 텔레그램 표시용 원본 문자열 (기존 포맷 유지)
                "lev_display": p.get("leverage"),
                "liq_display": p.get("liquidationPrice"),
            })

        return {
            "exchange": "binance",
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
        funding_delta = await self._fetch_funding_fee(symbol=None)

        text = build_pnl_report_text(
            wallet=snap["wallet"],
            margin_bal=snap["margin_bal"],
            upnl=snap["upnl"],
            cumulative_funding=self._cumulative_funding,
            funding_delta=funding_delta,
            live=snapshot_to_live(snap),
            last_map=snap["last_map"],
            rate_map=snap["rate_map"],
        )
        await self._poster.post(chat_id, text)

    # ---------- DB 적재용 (FuturesDbJob) ----------
    def fetch_ledger(self, start_ms: int, end_ms: int) -> list[dict]:
        """
        계좌 원장 전체 (/fapi/v1/income, 모든 incomeType, 최대 약 3개월).
        같은 체결의 REALIZED_PNL/COMMISSION이 tranId를 공유하므로 entry_id = '유형:tranId'.
        """
        out: list[dict] = []
        cur = start_ms
        while cur < end_ms:
            rows = self.trader.client.get_income_history(startTime=cur, endTime=end_ms, limit=1000)
            for r in rows:
                raw_type = r.get("incomeType", "")
                out.append({
                    "entry_id": f"{raw_type}:{r.get('tranId')}",
                    "ts": int(r["time"]),
                    "symbol": r.get("symbol") or "",
                    "category": _BINANCE_CATEGORY.get(raw_type, "OTHER"),
                    "raw_type": raw_type,
                    "amount": float(r.get("income", 0.0)),
                    "asset": r.get("asset"),
                })
            if len(rows) < 1000:
                break
            # 같은 ms에 여러 건이 걸칠 수 있으므로 마지막 시각부터 다시 조회 (중복은 PK로 제거)
            nxt = max(int(r["time"]) for r in rows)
            cur = nxt if nxt > cur else nxt + 1
        return out

    def fetch_funding_rate_history(self, symbol: str, start_ms: int) -> list[dict]:
        """페어의 과거 펀딩비율 (/fapi/v1/fundingRate, 오래된 순)."""
        out: list[dict] = []
        cur = start_ms
        while True:
            rows = self.trader.client.funding_rate(symbol=symbol, startTime=cur, limit=1000)
            for r in rows:
                out.append({
                    "funding_time": int(r["fundingTime"]),
                    "funding_rate": float(r["fundingRate"]),
                    "realized_rate": None,
                    "mark_price": _to_float(r.get("markPrice")),
                })
            if len(rows) < 1000:
                break
            cur = int(rows[-1]["fundingTime"]) + 1
        return out


# binance incomeType → account_ledger.category (나머지는 OTHER)
_BINANCE_CATEGORY = {
    "FUNDING_FEE": "FUNDING_FEE",
    "SPECIAL_FUNDING_FEE": "FUNDING_FEE",
    "REALIZED_PNL": "REALIZED_PNL",
    "COMMISSION": "COMMISSION",
    "TRANSFER": "TRANSFER",
    "INTERNAL_TRANSFER": "TRANSFER",
    "CROSS_COLLATERAL_TRANSFER": "TRANSFER",
    "STRATEGY_UMFUTURES_TRANSFER": "TRANSFER",
    "COIN_SWAP_DEPOSIT": "TRANSFER",
    "COIN_SWAP_WITHDRAW": "TRANSFER",
}


def _to_float(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def snapshot_to_live(snap: dict) -> list[tuple]:
    """collect_snapshot 결과 → build_pnl_report_text의 live 튜플 목록."""
    return [
        (
            p["symbol"],
            p["position_amt"],
            p["entry_price"],
            p["unrealized_pnl"],
            p["lev_display"],
            p["liq_display"],
        )
        for p in snap["positions"]
    ]


def build_pnl_report_text(
    *,
    wallet: float,
    margin_bal: float,
    upnl: float,
    cumulative_funding: float,
    funding_delta: float,
    live: list[tuple],
    last_map: dict[str, float],
    rate_map: dict[str, dict],
    title: str = "📊 Futures 상태 리포트",
) -> str:
    """
    선물 계좌 스냅샷 메시지 (바이낸스/OKX 공용 포맷).
    live: [(symbol, amt(코인 수량, 숏 음수), entry, uPnL, lev, liq), ...]  심볼 정렬된 상태로 전달
    rate_map: symbol -> {"rate": 펀딩비, "interval_h": 펀딩 주기(시간)}
    """
    symbols = [x[0] for x in live]

    # 5) 시간당 펀딩 비용 합산
    hourly_usdt = 0.0
    hourly_pct = 0.0
    for sym, amt, entry, u, lev, liq in live:
        last = last_map.get(sym)
        ref_price = last if (last and last == last) else entry
        notional = abs(amt) * ref_price
        info = rate_map.get(sym, {"rate": 0.0, "interval_h": 8})
        rate_per_h = info["rate"] / info["interval_h"]
        direction = 1 if amt > 0 else -1          # LONG=지불, SHORT=수취
        hourly_usdt += notional * rate_per_h * direction
        hourly_pct  += rate_per_h * direction * 100

    funding_str = f"funding  누적={cumulative_funding:+.4f} USDT"
    if funding_delta != 0.0:
        funding_str += f"  (Δ{funding_delta:+.4f})"
    if symbols:
        funding_str += f"\n         시간당  {hourly_pct:+.4f}%/h  ≈ {hourly_usdt:+.4f} USDT/h"

    lines = [
        title,
        f"wallet={wallet:.2f}  marginBal={margin_bal:.2f}  uPnL={upnl:.2f}",
        funding_str,
    ]

    if not live:
        lines.append("positions: (none)")
    else:
        lines.append("positions:")
        for i, (sym, amt, entry, u, lev, liq) in enumerate(live, start=1):
            last = last_map.get(sym)
            if last is None or (isinstance(last, float) and last != last):
                last_str = "?"
                ref_price = entry
            else:
                last_str = f"{last}"
                ref_price = last
            amt_usdt = amt * ref_price
            info = rate_map.get(sym, {"rate": 0.0, "interval_h": 8})
            rate_str = f"{info['rate']*100:+.4f}%/{info['interval_h']}h"
            lines.append(
                f"{i}. {sym} amt={amt_usdt:.2f}U entry={entry} last={last_str} uPnL={u:.2f} lev={lev} liq={liq} fr={rate_str}"
            )

    return "\n".join(lines)

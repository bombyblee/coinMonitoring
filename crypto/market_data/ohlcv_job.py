from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from crypto.binance.http_client import HttpClient
from crypto.okx.http_client import OkxHttpClient
from crypto.okx.symbols import to_okx_swap
from .watchlist import Watchlist
from .ohlcv_store import OhlcvStore

logger = logging.getLogger(__name__)

_INTERVAL        = "1m"
_TICK_SEC        = 60    # polling interval
_INIT_FETCH      = 3     # extra candles fetched on updates (latest may be forming)
_BINANCE_MAX_LIMIT = 1500  # Binance API hard limit per klines request
_OKX_HISTORY_LIMIT = 300   # OKX /market/history-candles 1회 최대
_INIT_RETRY_SEC    = 600   # 초기화 실패 심볼(해당 거래소에 없는 심볼 등) 재시도 간격


def _okx_to_binance_row(r: list) -> list:
    """
    OKX 캔들 [ts, o, h, l, c, vol(계약), volCcy(코인), volCcyQuote, confirm]
    → Binance kline 형식 [open_time, o, h, l, c, volume(코인), close_time]
    """
    ts = int(r[0])
    return [ts, r[1], r[2], r[3], r[4], r[6], ts + 59_999]


class OhlcvJob:
    """
    Keeps OhlcvStore in sync with 1-minute klines for all watchlist symbols.

    데이터 거래소는 exchange_getter()가 반환하는 값("binance" / "okx")을 따른다 (/cex 명령).
    거래소가 바뀌면 store를 비우고 모든 심볼을 새 거래소 데이터로 다시 로딩한다.

    Lifecycle
    ---------
    - start(): loads initial history for every symbol, then kicks off the loop.
    - stop():  cancels the background task.

    Per-tick behaviour
    ------------------
    - New symbols added to the watchlist are initialised automatically.
    - Symbols removed from the watchlist are dropped from the store.
    - Each update fetches the last 3 candles and appends all but the final one
      (which may still be forming).
    """

    def __init__(
        self,
        watchlist: Watchlist,
        store: OhlcvStore,
        http: Optional[HttpClient] = None,
        exchange_getter: Optional[Callable[[], str]] = None,
        okx_base_url: str = "https://www.okx.com",
    ):
        self.watchlist = watchlist
        self.store = store
        self._http = http or HttpClient(base_url="https://fapi.binance.com")
        self._okx = OkxHttpClient(base_url=okx_base_url)
        self._exchange_getter = exchange_getter or (lambda: "binance")
        self._exchange = self._exchange_getter()   # 현재 store에 로딩된 데이터의 거래소
        self._init_fail_until: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    @property
    def exchange(self) -> str:
        return self._exchange

    async def reload(self) -> None:
        """거래소 전환 즉시 반영: store를 비우고 새 거래소 데이터로 전체 재로딩."""
        async with self._lock:
            await self._switch_if_needed(force=True)

    async def _switch_if_needed(self, force: bool = False) -> None:
        ex = self._exchange_getter()
        if not force and ex == self._exchange:
            return
        logger.info("OhlcvJob: 데이터 거래소 %s → %s, 전체 재로딩", self._exchange, ex)
        self._exchange = ex
        self._init_fail_until.clear()
        for sym in self.store.symbols():
            self.store.remove(sym)
        for sym in self.watchlist.symbols():
            await self._init_symbol(sym)

    # ── public ───────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._stop.clear()
        self._exchange = self._exchange_getter()
        for sym in self.watchlist.symbols():
            await self._init_symbol(sym)
        self._task = asyncio.create_task(self._run(), name="ohlcv_job")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            await asyncio.sleep(0)

    # ── internal loop ─────────────────────────────────────────────────────────

    async def _run(self) -> None:
        """Wait until the next minute boundary, then tick every 60 s."""
        await self._sleep_until_next_minute()
        while not self._stop.is_set():
            await self._tick()
            await asyncio.sleep(_TICK_SEC)

    async def _sleep_until_next_minute(self) -> None:
        """Sleep until a few seconds past the next UTC minute boundary."""
        now = time.time()
        secs_into_minute = now % 60
        wait = (60 - secs_into_minute) + 2   # +2 s buffer for candle close
        if wait > _TICK_SEC:
            wait -= _TICK_SEC
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass  # normal: stop was not set

    async def _tick(self) -> None:
        async with self._lock:
            await self._tick_locked()

    async def _tick_locked(self) -> None:
        await self._switch_if_needed()

        current = set(self.watchlist.symbols())
        stored  = set(self.store.symbols())

        # initialise new symbols (실패한 심볼은 _INIT_RETRY_SEC 동안 재시도 보류)
        now = time.time()
        for sym in current - stored:
            if self._init_fail_until.get(sym, 0) > now:
                continue
            await self._init_symbol(sym)

        # remove dropped symbols
        for sym in stored - current:
            self.store.remove(sym)
            logger.info("OhlcvJob: removed %s from store", sym)

        # update existing symbols
        for sym in current & stored:
            try:
                await self._update_symbol(sym)
            except Exception as e:
                logger.warning("OhlcvJob: update failed for %s: %s", sym, e)

    # ── helpers ───────────────────────────────────────────────────────────────

    async def _init_symbol(self, symbol: str) -> None:
        try:
            raw = await asyncio.to_thread(
                self._fetch_klines_bulk, symbol, self.store.max_len
            )
            if not raw:
                raise ValueError("캔들 없음")
            self.store.init_symbol(symbol, raw)
            self._init_fail_until.pop(symbol, None)
            logger.info("OhlcvJob: initialised %s [%s] (%d candles)", symbol, self._exchange, len(raw))
        except Exception as e:
            self._init_fail_until[symbol] = time.time() + _INIT_RETRY_SEC
            logger.warning("OhlcvJob: init failed for %s [%s]: %s", symbol, self._exchange, e)

    async def _update_symbol(self, symbol: str) -> None:
        raw = await asyncio.to_thread(self._fetch_klines, symbol, _INIT_FETCH)
        # skip the last row — it may still be forming
        added = 0
        for row in raw[:-1]:
            if self.store.append(symbol, row):
                added += 1
        if added:
            logger.debug("OhlcvJob: %s +%d row(s)", symbol, added)

    def _fetch_klines(self, symbol: str, limit: int) -> list:
        if self._exchange == "okx":
            rows = self._okx.get(
                "/api/v5/market/candles",
                params={"instId": to_okx_swap(symbol), "bar": _INTERVAL, "limit": limit},
            )
            # 오래된 순, 마지막은 형성 중일 수 있음 (_update_symbol이 제외)
            return [_okx_to_binance_row(r) for r in reversed(rows)]
        return self._http.get(
            "/fapi/v1/klines",
            params={"symbol": symbol, "interval": _INTERVAL, "limit": limit},
        )

    def _fetch_klines_bulk(self, symbol: str, total: int) -> list:
        """1500개 한도를 넘는 경우 startTime 기반으로 페이지네이션해서 시계열 순 반환."""
        if self._exchange == "okx":
            return self._fetch_okx_bulk(symbol, total)
        if total <= _BINANCE_MAX_LIMIT:
            return self._fetch_klines(symbol, total)

        all_rows: list = []
        now_ms   = int(time.time() * 1000)
        start_ms = now_ms - total * 60 * 1000  # total 분 전부터 시작

        while len(all_rows) < total:
            chunk = min(_BINANCE_MAX_LIMIT, total - len(all_rows))
            rows = self._http.get(
                "/fapi/v1/klines",
                params={
                    "symbol":    symbol,
                    "interval":  _INTERVAL,
                    "startTime": start_ms,
                    "limit":     chunk,
                },
            )
            if not rows:
                break
            all_rows.extend(rows)
            # 마지막 캔들 open_time + 1분 → 다음 배치 시작점
            start_ms = int(rows[-1][0]) + 60_000

        return all_rows

    def _fetch_okx_bulk(self, symbol: str, total: int) -> list:
        """OKX 닫힌 1분봉 total개를 과거 방향으로 페이지네이션해서 오래된 순으로 반환."""
        inst_id = to_okx_swap(symbol)
        out: list = []
        after = None
        while len(out) < total:
            params = {"instId": inst_id, "bar": _INTERVAL, "limit": min(_OKX_HISTORY_LIMIT, total - len(out))}
            if after:
                params["after"] = after
            rows = self._okx.get("/api/v5/market/history-candles", params=params)
            if not rows:
                break
            out.extend(r for r in rows if r[8] == "1")  # 닫힌 봉만
            after = rows[-1][0]
            time.sleep(0.12)  # rate limit 20회/2초
        out.sort(key=lambda r: int(r[0]))
        return [_okx_to_binance_row(r) for r in out[-total:]]

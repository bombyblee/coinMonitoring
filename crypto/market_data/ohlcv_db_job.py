from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from crypto.binance.http_client import HttpClient
from crypto.okx.http_client import OkxHttpClient
from .kline_fetch import fetch_and_store_range, fetch_and_store_range_okx
from .ohlcv_db import INTERVAL, INTERVAL_MS, Ohlcv5mRepository
from .watchlist import Watchlist

logger = logging.getLogger(__name__)

_INTERVAL      = INTERVAL
_TICK_SEC      = 300                   # 5분 주기
_CATCH_UP_DAYS = 90                    # 처음 보는 (거래소, 심볼)은 최근 90일을 다시 받아 구멍까지 메움
_UNSUPPORTED_RETRY_SEC = 6 * 3600      # 해당 거래소에 없는 심볼 등 실패 시 재시도 간격
_DAY_MS = 24 * 60 * 60 * 1000
EXCHANGES = ("binance", "okx")


class Ohlcv5mDbJob:
    """
    5분봉을 거래소별로 DuckDB에 영구 저장한다 (백테스팅/분석용). /cex 선택과 무관하게 항상 동작.

    대상 = 고정 심볼(DB_OHLCV_SYMBOLS, 기본 BTC/ETH/XRP) ∪ 워치리스트(보유 포지션 자동 추가분 포함)
         × 거래소(바이낸스, OKX)
    - 처음 보는 (거래소, 심볼): 백그라운드에서 최근 90일 캐치업 (봇 기동/다른 작업을 막지 않음)
    - 이후 5분마다: DB의 마지막 캔들 다음부터 지금까지 이어받음 (중간에 멈췄어도 공백 자동 복구)
    - 해당 거래소에 없는 심볼은 6시간마다만 재시도
    - 워치리스트에서 빠져도 이미 저장된 데이터는 지우지 않음 (수집만 중단)
    """

    def __init__(
        self,
        symbols: list[str],
        db: Ohlcv5mRepository,
        http: Optional[HttpClient] = None,
        watchlist: Optional[Watchlist] = None,
        exchanges: tuple[str, ...] = EXCHANGES,
        okx_http: Optional[OkxHttpClient] = None,
    ):
        self.symbols = [s.strip().upper() for s in symbols if s.strip()]
        self.db = db
        self.watchlist = watchlist
        self.exchanges = exchanges
        self._http = http or HttpClient(base_url="https://fapi.binance.com")
        self._okx = okx_http or OkxHttpClient()
        self._ready: set[tuple[str, str]] = set()          # 캐치업 완료
        self._queued: set[tuple[str, str]] = set()         # 캐치업 대기/진행 중
        self._skip_until: dict[tuple[str, str], float] = {}
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._catchup_task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    # ── public ───────────────────────────────────────────────────────────────

    async def start(self) -> None:
        self._stop.clear()
        await asyncio.to_thread(self.db.init_schema)
        self._catchup_task = asyncio.create_task(self._catch_up_worker(), name="ohlcv_5m_catchup")
        self._task = asyncio.create_task(self._run(), name="ohlcv_5m_db_job")

    async def stop(self) -> None:
        self._stop.set()
        if self._catchup_task:
            self._catchup_task.cancel()
        if self._task:
            self._task.cancel()
        await asyncio.sleep(0)

    def targets(self) -> list[tuple[str, str]]:
        syms = list(dict.fromkeys(self.symbols + (self.watchlist.symbols() if self.watchlist else [])))
        return [(ex, s) for s in syms for ex in self.exchanges]

    # ── loop ─────────────────────────────────────────────────────────────────

    async def _run(self) -> None:
        while not self._stop.is_set():
            await self._tick()
            await self._sleep_until_next_boundary()

    async def _sleep_until_next_boundary(self) -> None:
        wait = (_TICK_SEC - time.time() % _TICK_SEC) + 3  # +3s 버퍼 for candle close
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass

    async def _tick(self) -> None:
        now = time.time()
        for key in self.targets():
            if key in self._ready:
                try:
                    await asyncio.to_thread(self._update, *key)
                except Exception as e:
                    logger.warning("Ohlcv5mDbJob: %s %s 업데이트 실패: %s", key[0], key[1], e)
            elif key not in self._queued and self._skip_until.get(key, 0) <= now:
                self._queued.add(key)
                self._queue.put_nowait(key)

    # ── catch-up (백그라운드, 순차) ───────────────────────────────────────────

    async def _catch_up_worker(self) -> None:
        while not self._stop.is_set():
            ex, sym = await self._queue.get()
            try:
                now_ms = int(time.time() * 1000)
                n = await asyncio.to_thread(self._fetch_range, ex, sym, now_ms - _CATCH_UP_DAYS * _DAY_MS, now_ms)
                if n == 0:
                    raise ValueError("캔들 없음 (해당 거래소에 없는 심볼?)")
                self._ready.add((ex, sym))
                logger.info(
                    "Ohlcv5mDbJob: %s %s 캐치업 완료 (%d행 upsert, DB 전체 %d행)",
                    ex, sym, n, self.db.count(sym, exchange=ex),
                )
            except Exception as e:
                self._skip_until[(ex, sym)] = time.time() + _UNSUPPORTED_RETRY_SEC
                logger.warning("Ohlcv5mDbJob: %s %s 캐치업 실패 (6시간 후 재시도): %s", ex, sym, e)
            finally:
                self._queued.discard((ex, sym))

    # ── fetch (동기, to_thread에서 실행) ──────────────────────────────────────

    def _fetch_range(self, exchange: str, symbol: str, start_ms: int, end_ms: int) -> int:
        if exchange == "okx":
            return fetch_and_store_range_okx(self._okx, self.db, symbol, _INTERVAL, INTERVAL_MS, start_ms, end_ms)
        return fetch_and_store_range(
            self._http, self.db, symbol, _INTERVAL, INTERVAL_MS, start_ms, end_ms,
            log_progress=False, exchange=exchange,
        )

    def _update(self, exchange: str, symbol: str) -> None:
        now_ms = int(time.time() * 1000)
        latest = self.db.get_latest_open_time(symbol, exchange=exchange)
        start = (latest + INTERVAL_MS) if latest is not None else now_ms - _DAY_MS
        if now_ms - start < INTERVAL_MS:
            return  # 아직 새로 마감된 캔들 없음
        n = self._fetch_range(exchange, symbol, start, now_ms)
        if n:
            logger.debug("Ohlcv5mDbJob: %s %s +%d row(s)", exchange, symbol, n)

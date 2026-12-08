from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from crypto.market_data.futures_account_db import FuturesAccountRepository

logger = logging.getLogger(__name__)

_HOUR_SEC = 3600
_BACKFILL_DAYS = 90         # 첫 실행 시 백필 (거래소 보관 한도 ~3개월)
_LEDGER_OVERLAP_MS = 24 * 3600 * 1000  # 늦게 반영되는 원장 대비 재조회 구간
_DAY_MS = 24 * 3600 * 1000


class FuturesDbJob:
    """
    1시간마다 선물 계좌 상태를 DB에 저장한다 (봇 기동 직후 1회 + 매 정시).
    sources: collect_snapshot / fetch_ledger / fetch_funding_rate_history 를 가진
             리포트 잡 (PnlReporterJob, OkxPnlReporterJob). EXCHANGE 속성으로 구분.

    tick마다 거래소별로:
      1) 계좌 원장 동기화 — 펀딩비/실현손익/수수료/이체 (처음엔 90일 백필, 이후 마지막 저장 시점 - 1일부터)
      2) 계좌/포지션 스냅샷 수집
      3) 보유 페어의 펀딩비율 이력 동기화 (처음엔 90일 백필)
      4) 스냅샷 저장 (누적/직전 대비 값은 1)의 원장으로 계산)
    리포트 on/off(/stop)와 무관하게 동작한다.
    """

    def __init__(self, sources: list, repo: Optional[FuturesAccountRepository] = None):
        self.sources = [s for s in sources if s is not None]
        self.repo = repo or FuturesAccountRepository()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self._stop.clear()
        await asyncio.to_thread(self.repo.init_schema)
        self._task = asyncio.create_task(self._run(), name="futures_db_job")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
        await asyncio.sleep(0)

    async def _run(self) -> None:
        while not self._stop.is_set():
            await self.tick()
            # 다음 정시 + 30초
            wait = _HOUR_SEC - (time.time() % _HOUR_SEC) + 30
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        for src in self.sources:
            try:
                await self._sync_source(src)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("FuturesDbJob: %s 저장 실패: %s", getattr(src, "EXCHANGE", src), e)

    async def _sync_source(self, src) -> None:
        ex = src.EXCHANGE
        now_ms = int(time.time() * 1000)

        # 1) 계좌 원장
        last_ts = await asyncio.to_thread(self.repo.latest_ledger_ts, ex)
        start = (last_ts - _LEDGER_OVERLAP_MS) if last_ts else (now_ms - _BACKFILL_DAYS * _DAY_MS)
        ledger = await asyncio.to_thread(src.fetch_ledger, start, now_ms)
        n_ledger = await asyncio.to_thread(self.repo.upsert_ledger, ex, ledger)

        # 2) 스냅샷
        snap = await src.collect_snapshot()

        # 3) 보유 페어 펀딩비율 이력
        n_rate = 0
        for sym in dict.fromkeys(p["symbol"] for p in snap["positions"]):
            try:
                last_ft = await asyncio.to_thread(self.repo.latest_funding_time, ex, sym)
                fr_start = (last_ft + 1) if last_ft else (now_ms - _BACKFILL_DAYS * _DAY_MS)
                rates = await asyncio.to_thread(src.fetch_funding_rate_history, sym, fr_start)
                n_rate += await asyncio.to_thread(self.repo.upsert_funding_rates, ex, sym, rates)
            except Exception as e:
                logger.warning("FuturesDbJob: %s %s 펀딩비율 이력 실패: %s", ex, sym, e)

        # 4) 저장
        await asyncio.to_thread(self.repo.insert_snapshot, snap)
        logger.info(
            "FuturesDbJob: %s snapshot 저장 (positions=%d, ledger rows=%d, funding rates=%d)",
            ex, len(snap["positions"]), n_ledger, n_rate,
        )

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from .watchlist import Watchlist

logger = logging.getLogger(__name__)

_INTERVAL_SEC = 300


class PositionWatchlistSync:
    """
    양쪽 거래소(바이낸스 + OKX)의 보유 포지션 심볼을 워치리스트에 자동으로 추가/제거한다.

    - 어느 거래소든 포지션이 생기면 워치리스트에 추가
    - 양쪽 모두에서 청산되면, 이 클래스가 자동으로 추가했던 심볼만 제거
      (원래 워치리스트에 있던 심볼이나 사용자가 직접 추가한 심볼은 유지)
    traders: {"binance": trader, "okx": trader} — 바이낸스 형식 client.get_position_risk() 제공
    """

    def __init__(self, watchlist: Watchlist, traders: dict, interval_sec: int = _INTERVAL_SEC):
        self.watchlist = watchlist
        self.traders = {k: v for k, v in traders.items() if v is not None}
        self.interval_sec = interval_sec
        self._auto_added: set[str] = set()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self._stop.clear()
        await self.sync()
        self._task = asyncio.create_task(self._run(), name="position_watchlist_sync")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
        await asyncio.sleep(0)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_sec)
            except asyncio.TimeoutError:
                pass
            if not self._stop.is_set():
                await self.sync()

    async def _held_symbols(self) -> Optional[set[str]]:
        held: set[str] = set()
        for name, trader in self.traders.items():
            try:
                rows = await asyncio.to_thread(trader.client.get_position_risk)
            except Exception as e:
                # 한 거래소라도 조회 실패하면 이번 회차 제거는 건너뜀 (잘못된 제거 방지)
                logger.warning("PositionWatchlistSync: %s 포지션 조회 실패: %s", name, e)
                return None
            held |= {p["symbol"].upper() for p in rows if abs(float(p.get("positionAmt", 0))) > 1e-12}
        return held

    async def sync(self) -> None:
        held = await self._held_symbols()
        if held is None:
            return
        for s in sorted(held):
            if self.watchlist.add(s):
                self._auto_added.add(s)
                logger.info("PositionWatchlistSync: 보유 포지션 %s 워치리스트 추가", s)
        for s in sorted(self._auto_added - held):
            self._auto_added.discard(s)
            if self.watchlist.remove(s):
                logger.info("PositionWatchlistSync: 청산된 포지션 %s 워치리스트 제거", s)

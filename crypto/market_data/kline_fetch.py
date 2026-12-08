from __future__ import annotations

import logging
import time

from crypto.binance.http_client import HttpClient
from crypto.okx.http_client import OkxHttpClient
from crypto.okx.symbols import to_okx_swap
from .ohlcv_db import Ohlcv5mRepository

logger = logging.getLogger(__name__)

_MAX_LIMIT = 1500
_SLEEP_BETWEEN_REQ = 0.3  # 레이트리밋 여유

_OKX_LIMIT = 300
_OKX_SLEEP = 0.12         # history-candles 20회/2초
_OKX_BAR = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}


def fetch_and_store_range(
    http: HttpClient,
    db: Ohlcv5mRepository,
    symbol: str,
    interval: str,
    interval_ms: int,
    start_ms: int,
    end_ms: int | None = None,
    log_progress: bool = True,
    exchange: str = "binance",
) -> int:
    """
    [바이낸스] [start_ms, end_ms) 구간의 klines를 startTime 페이지네이션으로 받아 DB에 upsert한다.
    아직 마감되지 않은(forming) 캔들은 저장하지 않는다. 저장된 행 수를 반환한다.
    """
    end_ms = end_ms if end_ms is not None else int(time.time() * 1000)
    cursor = start_ms
    total = 0

    while cursor < end_ms:
        rows = http.get(
            "/fapi/v1/klines",
            params={
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "limit": _MAX_LIMIT,
            },
        )
        if not rows:
            break

        closed = [r for r in rows if int(r[0]) + interval_ms <= end_ms]
        if closed:
            total += db.upsert_klines(symbol, closed, exchange=exchange)

        next_cursor = int(rows[-1][0]) + interval_ms
        if next_cursor <= cursor:
            break  # 진행이 없으면 중단 (안전장치)
        cursor = next_cursor

        if log_progress:
            logger.info(
                "%s: %s 까지 수집 (누적 %d행, DB 전체 %d행)",
                symbol,
                time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(cursor / 1000)),
                total,
                db.count(symbol, exchange=exchange),
            )

        if len(rows) < _MAX_LIMIT:
            break
        time.sleep(_SLEEP_BETWEEN_REQ)

    return total


def fetch_and_store_range_okx(
    http: OkxHttpClient,
    db: Ohlcv5mRepository,
    symbol: str,
    interval: str,
    interval_ms: int,
    start_ms: int,
    end_ms: int | None = None,
) -> int:
    """
    [OKX] [start_ms, end_ms) 구간의 마감된 캔들을 /market/history-candles로 받아 DB에 upsert한다.
    OKX는 최신순으로 주므로 end부터 과거 방향(after=ts)으로 페이지네이션.
    바이낸스 형식 [open_time, o, h, l, c, volume(코인), close_time]으로 변환해 저장한다.
    """
    end_ms = end_ms if end_ms is not None else int(time.time() * 1000)
    inst_id = to_okx_swap(symbol)
    bar = _OKX_BAR.get(interval, interval)
    after = end_ms + 1
    total = 0

    while True:
        rows = http.get(
            "/api/v5/market/history-candles",
            params={"instId": inst_id, "bar": bar, "after": after, "limit": _OKX_LIMIT},
        )
        if not rows:
            break
        batch = []
        for r in rows:
            ts = int(r[0])
            if ts < start_ms:
                continue
            if r[8] != "1" or ts + interval_ms > end_ms:
                continue  # 형성 중 캔들 제외
            batch.append([ts, r[1], r[2], r[3], r[4], r[6], ts + interval_ms - 1])
        if batch:
            total += db.upsert_klines(symbol, batch, exchange="okx")

        oldest = int(rows[-1][0])
        if oldest <= start_ms or len(rows) < _OKX_LIMIT or oldest >= after:
            break
        after = oldest
        time.sleep(_OKX_SLEEP)

    return total

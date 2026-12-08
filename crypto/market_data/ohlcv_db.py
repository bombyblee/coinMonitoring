from __future__ import annotations

import logging
import os
from typing import Optional

import duckdb
import pandas as pd

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = os.getenv("OHLCV_DB_PATH", "data/market_data.duckdb")
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT"]
INTERVAL = "5m"
INTERVAL_MS = 5 * 60 * 1000


class Ohlcv5mRepository:
    """DuckDB 기반 5분봉 OHLCV 영구 저장소 (백테스팅/분석용). 거래소별로 따로 저장한다."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(self.db_path)

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            exists = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'ohlcv_5m'"
            ).fetchone()[0]
            if exists:
                cols = {r[0] for r in conn.execute("DESCRIBE ohlcv_5m").fetchall()}
                if "exchange" not in cols:
                    self._migrate_add_exchange(conn)
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ohlcv_5m (
                    exchange   VARCHAR NOT NULL,  -- binance / okx
                    symbol     VARCHAR NOT NULL,
                    open_time  BIGINT  NOT NULL,
                    open       DOUBLE  NOT NULL,
                    high       DOUBLE  NOT NULL,
                    low        DOUBLE  NOT NULL,
                    close      DOUBLE  NOT NULL,
                    volume     DOUBLE  NOT NULL,  -- 코인 수량 기준 (거래소 공통)
                    close_time BIGINT  NOT NULL,
                    PRIMARY KEY (exchange, symbol, open_time)
                )
                """
            )
        finally:
            conn.close()

    @staticmethod
    def _migrate_add_exchange(conn: duckdb.DuckDBPyConnection) -> None:
        """구 스키마(거래소 구분 없음, 전부 바이낸스) → exchange 컬럼 추가. 기존 행은 'binance'."""
        n = conn.execute("SELECT COUNT(*) FROM ohlcv_5m").fetchone()[0]
        logger.info("ohlcv_5m 마이그레이션: exchange 컬럼 추가 (기존 %d행 → binance)", n)
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute(
                """
                CREATE TABLE ohlcv_5m_new (
                    exchange   VARCHAR NOT NULL,
                    symbol     VARCHAR NOT NULL,
                    open_time  BIGINT  NOT NULL,
                    open       DOUBLE  NOT NULL,
                    high       DOUBLE  NOT NULL,
                    low        DOUBLE  NOT NULL,
                    close      DOUBLE  NOT NULL,
                    volume     DOUBLE  NOT NULL,
                    close_time BIGINT  NOT NULL,
                    PRIMARY KEY (exchange, symbol, open_time)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO ohlcv_5m_new (exchange, symbol, open_time, open, high, low, close, volume, close_time)
                SELECT 'binance', symbol, open_time, open, high, low, close, volume, close_time FROM ohlcv_5m
                """
            )
            conn.execute("DROP TABLE ohlcv_5m")
            conn.execute("ALTER TABLE ohlcv_5m_new RENAME TO ohlcv_5m")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def upsert_klines(self, symbol: str, raw_rows: list[list], exchange: str = "binance") -> int:
        """Binance kline 형식 row 리스트를 upsert하고 적용된 row 수를 반환한다."""
        if not raw_rows:
            return 0
        records = [
            (
                exchange,
                symbol,
                int(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                int(row[6]),
            )
            for row in raw_rows
        ]
        # executemany는 행마다 처리돼 매우 느림(~7ms/행) → DataFrame 한 번에 upsert
        df = pd.DataFrame(
            records,
            columns=["exchange", "symbol", "open_time", "open", "high", "low", "close", "volume", "close_time"],
        ).drop_duplicates(subset=["exchange", "symbol", "open_time"], keep="last")
        conn = self._connect()
        try:
            conn.register("new_rows", df)
            conn.execute(
                """
                INSERT INTO ohlcv_5m (exchange, symbol, open_time, open, high, low, close, volume, close_time)
                SELECT exchange, symbol, open_time, open, high, low, close, volume, close_time FROM new_rows
                ON CONFLICT (exchange, symbol, open_time) DO UPDATE SET
                    open=excluded.open, high=excluded.high, low=excluded.low,
                    close=excluded.close, volume=excluded.volume, close_time=excluded.close_time
                """
            )
            conn.unregister("new_rows")
        finally:
            conn.close()
        return len(df)

    def get_latest_open_time(self, symbol: str, exchange: str = "binance") -> Optional[int]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT MAX(open_time) FROM ohlcv_5m WHERE exchange = ? AND symbol = ?", [exchange, symbol]
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row and row[0] is not None else None

    def count(self, symbol: str, exchange: str = "binance") -> int:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM ohlcv_5m WHERE exchange = ? AND symbol = ?", [exchange, symbol]
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row else 0

from __future__ import annotations

import os
from typing import Optional

import duckdb
import pandas as pd

from .ohlcv_db import DEFAULT_DB_PATH


def _bulk_upsert(conn: duckdb.DuckDBPyConnection, df: pd.DataFrame, sql: str) -> None:
    """DataFrame을 new_rows로 등록해 한 번에 INSERT ... SELECT (executemany는 행마다 처리돼 매우 느림)."""
    conn.register("new_rows", df)
    try:
        conn.execute(sql)
    finally:
        conn.unregister("new_rows")

# account_ledger.category 값
FUNDING_FEE = "FUNDING_FEE"
REALIZED_PNL = "REALIZED_PNL"
COMMISSION = "COMMISSION"
TRANSFER = "TRANSFER"      # 입출금/계정 간 이체 (손익 아님)
CONVERSION = "CONVERSION"  # 현물 매매로 인한 USDT↔코인 전환 (손익 아님, okx)
MARGIN_MOVE = "MARGIN_MOVE"  # 격리마진 증거금 이동 (eq 불변, 손익 분해에서 제외, okx)
OTHER = "OTHER"            # 리베이트, 보너스, 청산보험 등

# 스냅샷에 "직전 스냅샷 이후 합계"로 기록할 카테고리 → 컬럼 접두사
_SINCE_PREV_COLS = {
    FUNDING_FEE: "funding_since_prev_usdt",
    REALIZED_PNL: "realized_pnl_since_prev_usdt",
    COMMISSION: "commission_since_prev_usdt",
    TRANSFER: "transfer_since_prev_usdt",
    CONVERSION: "conversion_since_prev_usdt",
    OTHER: "other_since_prev_usdt",
}


class FuturesAccountRepository:
    """
    선물 계좌 스냅샷 / 계좌 원장 DuckDB 저장소 (손익 분해용).

    테이블
    - futures_account_snapshot  : 시간별 계좌 요약 + 직전 스냅샷 이후 원장 카테고리별 합계
    - futures_position_snapshot : 시간별 포지션 상세 + 직전 스냅샷 이후 심볼별 펀딩/실현손익/수수료
    - account_ledger            : 거래소 계좌 원장 전체 (펀딩비, 실현손익, 수수료, 이체, 기타) — 최대 ~3개월 백필
    - funding_rate_history      : 보유 페어의 과거 펀딩비율 — 최대 ~3개월 백필
    - v_pnl_breakdown (VIEW)    : 연속 스냅샷 간 손익 분해

    손익 분해 (스냅샷 t1 → t2, USDT 기준):
      총손익          = (marginBal(t2) - marginBal(t1)) - 이체 - 현물전환
      펀딩 손익       = 원장 FUNDING_FEE 합계
      수수료          = 원장 COMMISSION 합계
      가격(델타) 손익 = 총손익 - 펀딩 - 수수료 - 기타   (= 실현손익 + uPnL 변화)
    """

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(self.db_path)

    # ---------- schema ----------
    def init_schema(self) -> None:
        since_cols = ",\n".join(f"                    {c} DOUBLE" for c in _SINCE_PREV_COLS.values())
        conn = self._connect()
        try:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS futures_account_snapshot (
                    exchange                VARCHAR NOT NULL,
                    snapshot_ts             BIGINT  NOT NULL,   -- ms epoch
                    wallet                  DOUBLE,
                    margin_bal              DOUBLE,             -- wallet + uPnL
                    upnl                    DOUBLE,
                    position_count          INTEGER,
                    funding_cum_usdt        DOUBLE,  -- 원장에 쌓인 전체 펀딩비 합계 (스냅샷 시점까지)
                    -- 직전 스냅샷 이후 원장 카테고리별 합계 (첫 스냅샷이면 NULL)
{since_cols},
                    PRIMARY KEY (exchange, snapshot_ts)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS futures_position_snapshot (
                    exchange                     VARCHAR NOT NULL,
                    snapshot_ts                  BIGINT  NOT NULL,
                    symbol                       VARCHAR NOT NULL,
                    side                         VARCHAR NOT NULL,  -- LONG / SHORT
                    position_amt                 DOUBLE,  -- 코인 수량 (숏 음수)
                    size_usdt                    DOUBLE,  -- |수량| × 마크가
                    entry_price                  DOUBLE,
                    mark_price                   DOUBLE,
                    last_price                   DOUBLE,
                    unrealized_pnl               DOUBLE,
                    leverage                     DOUBLE,
                    liq_price                    DOUBLE,
                    funding_rate                 DOUBLE,  -- 현재(다음 정산 예정) 펀딩비율
                    funding_interval_h           INTEGER,
                    funding_cum_usdt             DOUBLE,  -- 이 심볼의 원장 전체 펀딩비 합계 (스냅샷 시점까지)
                    funding_since_prev_usdt      DOUBLE,  -- 직전 스냅샷 이후 이 심볼 펀딩비
                    realized_pnl_since_prev_usdt DOUBLE,  -- 직전 스냅샷 이후 이 심볼 실현손익
                    commission_since_prev_usdt   DOUBLE,  -- 직전 스냅샷 이후 이 심볼 수수료
                    PRIMARY KEY (exchange, snapshot_ts, symbol, side)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_ledger (
                    exchange  VARCHAR NOT NULL,
                    entry_id  VARCHAR NOT NULL,  -- binance '유형:tranId' / okx 'billId:pnl|fee|bal'
                    ts        BIGINT  NOT NULL,
                    symbol    VARCHAR,           -- 이체 등은 빈 문자열
                    category  VARCHAR NOT NULL,  -- FUNDING_FEE / REALIZED_PNL / COMMISSION / TRANSFER / CONVERSION / MARGIN_MOVE / OTHER
                    raw_type  VARCHAR,           -- binance incomeType / okx 'type:subType'
                    amount    DOUBLE  NOT NULL,  -- 잔고 증감 (+수취 / -지불)
                    asset     VARCHAR,
                    PRIMARY KEY (exchange, entry_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ledger_ts ON account_ledger (exchange, ts)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS funding_rate_history (
                    exchange      VARCHAR NOT NULL,
                    symbol        VARCHAR NOT NULL,
                    funding_time  BIGINT  NOT NULL,
                    funding_rate  DOUBLE  NOT NULL,
                    realized_rate DOUBLE,   -- okx 실제 적용 비율
                    mark_price    DOUBLE,   -- binance 정산 시점 마크가
                    PRIMARY KEY (exchange, symbol, funding_time)
                )
                """
            )
            conn.execute(
                """
                CREATE OR REPLACE VIEW v_pnl_breakdown AS
                SELECT
                    exchange,
                    LAG(snapshot_ts) OVER w                       AS from_ts,
                    snapshot_ts                                   AS to_ts,
                    margin_bal - LAG(margin_bal) OVER w           AS margin_change,
                    transfer_since_prev_usdt                      AS transfer,
                    conversion_since_prev_usdt                    AS conversion,
                    margin_bal - LAG(margin_bal) OVER w
                        - transfer_since_prev_usdt
                        - conversion_since_prev_usdt              AS total_pnl,
                    funding_since_prev_usdt                       AS funding_pnl,
                    commission_since_prev_usdt                    AS commission,
                    other_since_prev_usdt                         AS other,
                    realized_pnl_since_prev_usdt                  AS realized_pnl,
                    upnl - LAG(upnl) OVER w                       AS upnl_change,
                    margin_bal - LAG(margin_bal) OVER w
                        - transfer_since_prev_usdt
                        - conversion_since_prev_usdt
                        - funding_since_prev_usdt
                        - commission_since_prev_usdt
                        - other_since_prev_usdt                   AS price_pnl
                FROM futures_account_snapshot
                WINDOW w AS (PARTITION BY exchange ORDER BY snapshot_ts)
                """
            )
        finally:
            conn.close()

    # ---------- ledger ----------
    def latest_ledger_ts(self, exchange: str) -> Optional[int]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT MAX(ts) FROM account_ledger WHERE exchange = ?", [exchange]
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row and row[0] is not None else None

    def upsert_ledger(self, exchange: str, rows: list[dict]) -> int:
        if not rows:
            return 0
        conn = self._connect()
        try:
            df = pd.DataFrame(
                [
                    (exchange, r["entry_id"], r["ts"], r.get("symbol") or "", r["category"],
                     r.get("raw_type"), r["amount"], r.get("asset"))
                    for r in rows
                ],
                columns=["exchange", "entry_id", "ts", "symbol", "category", "raw_type", "amount", "asset"],
            ).drop_duplicates(subset=["exchange", "entry_id"], keep="last")
            _bulk_upsert(
                conn, df,
                """
                INSERT INTO account_ledger (exchange, entry_id, ts, symbol, category, raw_type, amount, asset)
                SELECT exchange, entry_id, ts, symbol, category, raw_type, amount, asset FROM new_rows
                ON CONFLICT (exchange, entry_id) DO UPDATE SET
                    ts=excluded.ts, symbol=excluded.symbol, category=excluded.category,
                    raw_type=excluded.raw_type, amount=excluded.amount, asset=excluded.asset
                """,
            )
        finally:
            conn.close()
        return len(df)

    # ---------- funding rates ----------
    def latest_funding_time(self, exchange: str, symbol: str) -> Optional[int]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT MAX(funding_time) FROM funding_rate_history WHERE exchange = ? AND symbol = ?",
                [exchange, symbol],
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row and row[0] is not None else None

    def upsert_funding_rates(self, exchange: str, symbol: str, rows: list[dict]) -> int:
        if not rows:
            return 0
        conn = self._connect()
        try:
            df = pd.DataFrame(
                [
                    (exchange, symbol, r["funding_time"], r["funding_rate"], r["realized_rate"], r["mark_price"])
                    for r in rows
                ],
                columns=["exchange", "symbol", "funding_time", "funding_rate", "realized_rate", "mark_price"],
            ).drop_duplicates(subset=["exchange", "symbol", "funding_time"], keep="last")
            _bulk_upsert(
                conn, df,
                """
                INSERT INTO funding_rate_history
                    (exchange, symbol, funding_time, funding_rate, realized_rate, mark_price)
                SELECT exchange, symbol, funding_time, funding_rate, realized_rate, mark_price FROM new_rows
                ON CONFLICT (exchange, symbol, funding_time) DO UPDATE SET
                    funding_rate=excluded.funding_rate,
                    realized_rate=excluded.realized_rate,
                    mark_price=excluded.mark_price
                """,
            )
        finally:
            conn.close()
        return len(rows)

    # ---------- snapshots ----------
    def insert_snapshot(self, snap: dict) -> None:
        """
        collect_snapshot() 결과 저장. 누적/직전 대비 값은 account_ledger에서 계산하므로
        원장을 먼저 동기화한 뒤 호출할 것.
        """
        ex, ts = snap["exchange"], snap["ts"]
        conn = self._connect()
        try:
            conn.execute("BEGIN TRANSACTION")
            prev = conn.execute(
                "SELECT MAX(snapshot_ts) FROM futures_account_snapshot WHERE exchange = ? AND snapshot_ts < ?",
                [ex, ts],
            ).fetchone()
            prev_ts = prev[0] if prev and prev[0] is not None else None

            def _sums(symbol: Optional[str], since: Optional[int]) -> dict[str, float]:
                """(since, ts] 구간 USDT 원장의 카테고리별 합계. since=None이면 처음부터."""
                where = ["exchange = ?", "asset = 'USDT'", "ts <= ?"]
                args: list = [ex, ts]
                if since is not None:
                    where.append("ts > ?")
                    args.append(since)
                if symbol is not None:
                    where.append("symbol = ?")
                    args.append(symbol)
                rows = conn.execute(
                    f"SELECT category, SUM(amount) FROM account_ledger WHERE {' AND '.join(where)} GROUP BY category",
                    args,
                ).fetchall()
                out = {c: 0.0 for c in _SINCE_PREV_COLS}
                out.update({c: float(v) for c, v in rows})
                return out

            cum = _sums(None, None)
            since = _sums(None, prev_ts) if prev_ts is not None else None
            cols = list(_SINCE_PREV_COLS.values())
            conn.execute(
                f"""
                INSERT OR REPLACE INTO futures_account_snapshot
                    (exchange, snapshot_ts, wallet, margin_bal, upnl, position_count, funding_cum_usdt,
                     {", ".join(cols)})
                VALUES (?, ?, ?, ?, ?, ?, ?, {", ".join("?" for _ in cols)})
                """,
                [
                    ex, ts, snap["wallet"], snap["margin_bal"], snap["upnl"], len(snap["positions"]),
                    cum[FUNDING_FEE],
                    *[(since[c] if since is not None else None) for c in _SINCE_PREV_COLS],
                ],
            )

            for p in snap["positions"]:
                ref = p.get("mark_price") or p.get("last_price") or p.get("entry_price") or 0.0
                if ref != ref:  # NaN
                    ref = p.get("entry_price") or 0.0
                last = p.get("last_price")
                sym_cum = _sums(p["symbol"], None)
                sym_since = _sums(p["symbol"], prev_ts) if prev_ts is not None else None
                conn.execute(
                    """
                    INSERT OR REPLACE INTO futures_position_snapshot
                        (exchange, snapshot_ts, symbol, side, position_amt, size_usdt, entry_price,
                         mark_price, last_price, unrealized_pnl, leverage, liq_price,
                         funding_rate, funding_interval_h, funding_cum_usdt, funding_since_prev_usdt,
                         realized_pnl_since_prev_usdt, commission_since_prev_usdt)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        ex, ts, p["symbol"], p["side"], p["position_amt"], abs(p["position_amt"]) * ref,
                        p["entry_price"], p.get("mark_price"),
                        last if (last is not None and last == last) else None,
                        p["unrealized_pnl"], p.get("leverage"), p.get("liq_price"),
                        p.get("funding_rate"), p.get("funding_interval_h"),
                        sym_cum[FUNDING_FEE],
                        sym_since[FUNDING_FEE] if sym_since else None,
                        sym_since[REALIZED_PNL] if sym_since else None,
                        sym_since[COMMISSION] if sym_since else None,
                    ],
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

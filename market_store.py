from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd


class MarketStore:
    def __init__(
        self,
        parquet_root: str | Path = "data/parquet/bars",
        db_path: str | Path = "data/market_store.duckdb",
    ) -> None:
        self.parquet_root = Path(parquet_root)
        self.parquet_root.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def write_bars(
        self,
        symbol: str,
        source: str,
        df: pd.DataFrame,
        ingested_at: datetime | None = None,
    ) -> Path:
        ts = ingested_at or datetime.now(timezone.utc)
        rec = df.copy()
        raw_idx = pd.to_datetime(rec.index)
        idx = raw_idx.tz_localize("UTC") if raw_idx.tz is None else raw_idx.tz_convert("UTC")
        if (idx.hour == 0).all() and (idx.minute == 0).all():
            bar_dates = idx.strftime("%Y-%m-%d")
        else:
            bar_dates = idx.tz_convert("America/New_York").strftime("%Y-%m-%d")
        rec = rec.assign(
            symbol=symbol.upper(),
            source=source,
            bar_date=bar_dates,
            bar_ts_utc=idx,
            ingested_at_utc=ts,
        )
        safe = symbol.upper().replace("/", "_").replace("^", "IDX_")
        out_path = (
            self.parquet_root
            / f"symbol={safe}"
            / f"{ts.strftime('%Y%m%dT%H%M%SZ')}_{source}.parquet"
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rec.to_parquet(out_path, index=False)
        return out_path

    def query_pit(
        self,
        symbol: str,
        as_of_date: str,
        lookback_days: int = 400,
    ) -> pd.DataFrame:
        pattern = str(self.parquet_root / "**" / "*.parquet")
        if not list(self.parquet_root.rglob("*.parquet")):
            return pd.DataFrame()

        safe = symbol.upper().replace("/", "_").replace("^", "IDX_")
        con = duckdb.connect(str(self.db_path))
        try:
            sql = """
            WITH ranked AS (
                SELECT
                    *,
                    ROW_NUMBER() OVER (
                        PARTITION BY symbol, bar_date
                        ORDER BY ingested_at_utc DESC
                    ) AS rn
                FROM read_parquet(?, union_by_name=true)
                WHERE UPPER(REPLACE(REPLACE(symbol, '/', '_'), '^', 'IDX_')) = ?
                  AND CAST(bar_date AS DATE) <= CAST(? AS DATE)
                  AND CAST(bar_date AS DATE) >= CAST(? AS DATE) - INTERVAL (? || ' days')
            )
            SELECT bar_date, Open, High, Low, Close, Volume, source, ingested_at_utc
            FROM ranked
            WHERE rn = 1
            ORDER BY bar_date ASC
            """
            rows = con.execute(
                sql, [pattern, safe, as_of_date, as_of_date, int(lookback_days)]
            ).fetchdf()
        finally:
            con.close()

        if rows.empty:
            return rows
        rows["Date"] = pd.to_datetime(rows["bar_date"])
        return rows.set_index("Date")

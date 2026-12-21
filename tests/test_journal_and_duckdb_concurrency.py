from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mission_control
from market_store import MarketStore


def test_mixed_currency_and_empty_closed_journal(tmp: Path) -> None:
    journal_path = tmp / "mixed_journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "trades": [
                    {"ticker": "SAP", "status": "CLOSED_PAPER", "simulated_pnl_eur": -120.5},
                    {"ticker": "MSFT", "status": "CLOSED_PAPER", "pnl_usd": 240.0},
                    {"ticker": "NVDA", "status": "OPEN_PAPER", "shares": 10, "entry_price": 140.0},
                ]
            }
        ),
        encoding="utf-8",
    )
    trades = mission_control._load_journal(journal_path)
    closed = [t for t in trades if t.get("status") == "CLOSED_PAPER"]
    open_pos = [t for t in trades if t.get("status") == "OPEN_PAPER"]
    assert len(closed) == 2
    assert abs(sum(mission_control._extract_pnl(t) for t in closed) - 119.5) < 1e-6
    assert abs(sum(mission_control._extract_notional(t) for t in open_pos) - 1400.0) < 1e-6

    empty_path = tmp / "empty_closed_journal.json"
    empty_path.write_text(
        json.dumps({"trades": [{"ticker": "AAPL", "status": "OPEN_PAPER", "notional_usd": 500.0}]}),
        encoding="utf-8",
    )
    empty_trades = mission_control._load_journal(empty_path)
    assert [t for t in empty_trades if t.get("status") == "CLOSED_PAPER"] == []


def test_concurrent_duckdb_reads_during_writer(tmp: Path) -> None:
    db_path = tmp / "market_store.duckdb"
    parquet_root = tmp / "parquet"
    store = MarketStore(parquet_root=str(parquet_root), db_path=str(db_path))

    errors: list[str] = []
    stop_event = threading.Event()

    def writer_loop() -> None:
        try:
            for i in range(6):
                idx = pd.to_datetime([f"2026-12-{10 + i:02d}"], utc=True)
                df = pd.DataFrame(
                    {
                        "Open": [100.0 + i],
                        "High": [102.0 + i],
                        "Low": [99.0 + i],
                        "Close": [101.0 + i],
                        "Volume": [1_000_000 + i],
                    },
                    index=idx,
                )
                store.write_bars("SPY", "test_vendor", df)
                time.sleep(0.03)
        except Exception as exc:
            errors.append(f"writer:{exc}")
        finally:
            stop_event.set()

    def reader_loop() -> None:
        try:
            while not stop_event.is_set():
                df = mission_control._duckdb_summary(db_path)
                if not df.empty and "error" in df.columns:
                    errors.append(f"reader_error:{df['error'].iloc[0]}")
                time.sleep(0.02)
        except Exception as exc:
            errors.append(f"reader:{exc}")

    wt = threading.Thread(target=writer_loop)
    rt = threading.Thread(target=reader_loop)
    wt.start()
    rt.start()
    wt.join(timeout=10)
    rt.join(timeout=10)

    assert not errors, f"Concurrency errors detected: {errors}"

    parquet_files = list(parquet_root.rglob("*.parquet"))
    assert parquet_files, f"Expected Parquet bars under {parquet_root}"

    # If DuckDB materialized a bars table, verify SPY is present; otherwise confirm read-only summary doesn't crash.
    summary = mission_control._duckdb_summary(db_path)
    if db_path.exists():
        con = duckdb.connect(str(db_path), read_only=True)
        try:
            tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        finally:
            con.close()
        if "bars" in tables:
            assert not summary.empty and "SPY" in set(summary["symbol"]), summary


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_mixed_currency_and_empty_closed_journal(tmp)
        test_concurrent_duckdb_reads_during_writer(tmp)
    print("PASS: mixed-currency journal, empty closed list, and DuckDB concurrent reads")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

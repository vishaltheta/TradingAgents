import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import duckdb


def _load_export_module(repo_root: Path):
    mod_path = repo_root / "warehouse" / "export_tca_fills.py"
    spec = importlib.util.spec_from_file_location("export_tca_fills_under_test", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_export_skips_quarantined_idempotency_keys(tmp_path: Path, monkeypatch, capsys):
    repo_root = Path(__file__).resolve().parents[1]
    mod = _load_export_module(repo_root)

    # 1. Seed isolated SQLite OMS with 1 quarantined orphan and 1 eligible order.
    oms_path = tmp_path / "warehouse" / "oms.sqlite"
    oms_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(oms_path)
    try:
        conn.execute(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                idempotency_key TEXT NOT NULL,
                run_date TEXT,
                ticker TEXT,
                status TEXT,
                strategy_id TEXT NOT NULL DEFAULT 'default',
                quarantine_reason TEXT
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO orders (id, idempotency_key, run_date, ticker, status, strategy_id, quarantine_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (1, "2026-12-22:NESR:BUY", "2026-12-22", "NESR", "FILLED", "default", "orphan_default_nesr_missing_tca"),
                (2, "2026-12-22:AAPL:BUY", "2026-12-22", "AAPL", "FILLED", "MEAN_REVERSION", None),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    # 2. Seed a minimal journal file so the exporter passes the existence check.
    run_date = "2026-12-22"
    journal_path = tmp_path / "logs" / f"events_{run_date}.jsonl"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(
        "\n".join(
            [
                json.dumps({"event": "fill", "idempotency_key": "2026-12-22:NESR:BUY", "ticker": "NESR"}),
                json.dumps({"event": "fill", "idempotency_key": "2026-12-22:AAPL:BUY", "ticker": "AAPL"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Stub _extract_rows with all columns projected by export_tca_fills.py's COPY/SELECT.
    monkeypatch.setattr(
        mod,
        "_extract_rows",
        lambda _journal, _run_date: [
            {
                "run_date": run_date,
                "ts_utc": "2026-12-22T15:00:00Z",
                "event_type": "fill",
                "idempotency_key": "2026-12-22:NESR:BUY",
                "ticker": "NESR",
                "side": "BUY",
                "shares": 10.0,
                "price_ref": 10.0,
                "fill_price": 10.0,
                "slippage_bps": 0.0,
                "mode": "paper",
                "strategy_id": "default",
                "hypothesis_id": "H_NESR",
                "status": "FILLED",
            },
            {
                "run_date": run_date,
                "ts_utc": "2026-12-22T15:01:00Z",
                "event_type": "fill",
                "idempotency_key": "2026-12-22:AAPL:BUY",
                "ticker": "AAPL",
                "side": "BUY",
                "shares": 5.0,
                "price_ref": 200.0,
                "fill_price": 200.1,
                "slippage_bps": 5.0,
                "mode": "paper",
                "strategy_id": "MEAN_REVERSION",
                "hypothesis_id": "H_AAPL",
                "status": "FILLED",
            },
        ],
    )

    monkeypatch.setenv("ENABLE_PAPER_EXEC", "0")
    monkeypatch.setattr(sys, "argv", ["export_tca_fills.py", run_date, "--root", str(tmp_path)])

    rc = mod.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "FILTER: skipped 1 quarantined fill row(s)" in out
    assert mod._tca_load_quarantined_keys(tmp_path)["keys"] == {"2026-12-22:NESR:BUY"}

    out_parquet = tmp_path / "warehouse" / "tca_fills" / f"run_date={run_date}" / "fills.parquet"
    assert out_parquet.exists()

    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            "SELECT idempotency_key, ticker FROM read_parquet(?) ORDER BY idempotency_key",
            [str(out_parquet)],
        ).fetchall()
    finally:
        con.close()

    assert rows == [("2026-12-22:AAPL:BUY", "AAPL")]

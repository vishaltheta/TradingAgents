import importlib.util
import json
import sys
from pathlib import Path

import duckdb


def _load_feedback_module(repo_root: Path):
    mod_path = repo_root / "risk" / "build_tca_feedback.py"
    spec = importlib.util.spec_from_file_location("build_tca_feedback_under_test", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _write_parquet(con: duckdb.DuckDBPyConnection, path: Path, sql_select: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"COPY ({sql_select}) TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")


def test_excludes_attributed_preview_and_falls_back_to_strategy_id(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    mod = _load_feedback_module(repo_root)

    con = duckdb.connect(":memory:")
    try:
        # 1. Preview snapshot that must be excluded by _attributed_preview filter.
        preview_parquet = tmp_path / "warehouse" / "tca_fills" / "_attributed_preview" / "fills.parquet"
        _write_parquet(
            con,
            preview_parquet,
            """
            SELECT
                DATE '2026-12-22' AS run_date,
                '2026-12-22T14:59:00Z' AS created_at_utc,
                'PREVIEW_LEAK' AS hypothesis_id,
                'PREVIEW_STRAT' AS strategy_id,
                'NESR' AS ticker,
                'BUY' AS side,
                10.0 AS fill_price,
                10.0 AS price_ref,
                50.0 AS slippage_bps
            """,
        )

        # 2. Dated partition testing hypothesis_id precedence, strategy_id fallback, and sentinel rejection.
        dated_parquet = tmp_path / "warehouse" / "tca_fills" / "run_date=2026-12-22" / "fills.parquet"
        _write_parquet(
            con,
            dated_parquet,
            """
            SELECT * FROM (
                VALUES
                    (DATE '2026-12-22', '2026-12-22T15:00:00Z', 'HYP_ALPHA', 'IGNORED_STRAT', 'AAPL', 'BUY', 200.1, 200.0, 5.0),
                    (DATE '2026-12-22', '2026-12-22T15:01:00Z', '',          'MEAN_REVERSION', 'MSFT', 'BUY', 400.2, 400.0, 5.0),
                    (DATE '2026-12-22', '2026-12-22T15:02:00Z', '',          'default',        'NVDA', 'BUY', 120.0, 120.0, 0.0)
            ) AS t(run_date, created_at_utc, hypothesis_id, strategy_id, ticker, side, fill_price, price_ref, slippage_bps)
            """,
        )

        # 3. Minimal bars partition so bars glob is non-empty.
        bars_parquet = tmp_path / "warehouse" / "bars" / "run_date=2026-12-22" / "bars.parquet"
        _write_parquet(
            con,
            bars_parquet,
            """
            SELECT * FROM (
                VALUES
                    (DATE '2026-12-22', 'AAPL', 201.0, 199.5),
                    (DATE '2026-12-22', 'MSFT', 401.0, 399.0),
                    (DATE '2026-12-22', 'NVDA', 121.0, 119.0)
            ) AS b(run_date, ticker, high, low)
            """,
        )
    finally:
        con.close()

    out_report = tmp_path / "logs" / "tca_feedback_report.json"
    monkeypatch.setenv("ENABLE_PAPER_EXEC", "0")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_tca_feedback.py",
            "--root",
            str(tmp_path),
            "--tca-glob",
            "warehouse/tca_fills/**/fills.parquet",
            "--bars-glob",
            "warehouse/bars/**/bars.parquet",
            "--out",
            str(out_report),
            "--window-fills",
            "50",
            "--min-samples",
            "1",
            "--quarantine-slip-bps",
            "75.0",
            "--quarantine-mae-bps",
            "250.0",
            "--min-mult",
            "0.25",
            "--max-mult",
            "1.25",
        ],
    )

    rc = mod.main()
    assert rc == 0
    assert out_report.exists()

    report = json.loads(out_report.read_text(encoding="utf-8"))
    assert report["tca_partitions"] == 1

    hyps = report.get("hypotheses", {})
    assert "PREVIEW_LEAK" not in hyps
    assert "HYP_ALPHA" in hyps
    assert "MEAN_REVERSION" in hyps
    assert "UNATTRIBUTED" in hyps

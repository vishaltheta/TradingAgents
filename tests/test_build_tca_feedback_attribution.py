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


def _load_gates_module(repo_root: Path):
    mod_path = repo_root / "risk" / "evaluate_promotion_gates.py"
    spec = importlib.util.spec_from_file_location("evaluate_promotion_gates_under_test", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run_tca_main(
    tmp_path: Path,
    monkeypatch,
    mod,
    *,
    min_samples: int,
    quarantine_mae_bps: float = 250.0,
) -> Path:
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
            str(min_samples),
            "--quarantine-slip-bps",
            "75.0",
            "--quarantine-mae-bps",
            str(quarantine_mae_bps),
            "--min-mult",
            "0.25",
            "--max-mult",
            "1.25",
        ],
    )
    rc = mod.main()
    assert rc == 0
    assert out_report.exists()
    return out_report


def _run_gates_main(tmp_path: Path, monkeypatch, gates_mod, extra_args: list[str] | None = None) -> dict:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(exist_ok=True)
    metrics_path = logs_dir / "shadow_sleeve_metrics.json"
    metrics_path.write_text(
        json.dumps(
            {
                "updated_at_utc": "2026-12-31T15:30:00Z",
                "candidates": {
                    "default_sleeve": {
                        "shadow_runs": 10,
                        "shadow_fills": 25,
                        "walk_forward_oos_pass": True,
                        "hypothesis_ids": ["HYP_2026-12-22_MEAN_REVERSION"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    repo_root = Path(__file__).resolve().parents[1]
    fake_script = tmp_path / "risk" / "evaluate_promotion_gates.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    policy_src = repo_root / "risk" / "promotion_policy.json"
    policy_dst = fake_script.parent / "promotion_policy.json"
    if policy_src.exists() and not policy_dst.exists():
        policy_dst.write_text(policy_src.read_text(encoding="utf-8"), encoding="utf-8")

    # Mirror repo-root walk-forward report into tmp_path when gates_mod resolves paths via __file__.
    for name in ("walk_forward_oos_report.json", "walk_forward_report.json"):
        src = repo_root / "logs" / name
        dst = logs_dir / name
        if not dst.exists() and src.exists():
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setattr(gates_mod, "__file__", str(fake_script))
    for attr, val in list(vars(gates_mod).items()):
        if isinstance(val, Path):
            if val == logs_dir or val.name == "logs":
                monkeypatch.setattr(gates_mod, attr, logs_dir)
            elif val == repo_root:
                monkeypatch.setattr(gates_mod, attr, tmp_path)
            elif val.parent == repo_root / "logs":
                monkeypatch.setattr(gates_mod, attr, logs_dir / val.name)
    monkeypatch.chdir(tmp_path)
    argv = ["evaluate_promotion_gates.py", "--strict"]
    if extra_args:
        argv.extend(extra_args)
    monkeypatch.setattr(sys, "argv", argv)
    rc = gates_mod.main()
    assert rc in (0, 1, 2)

    out_gates = logs_dir / "promotion_gates.json"
    assert out_gates.exists(), "evaluate_promotion_gates.py did not write logs/promotion_gates.json"
    return json.loads(out_gates.read_text(encoding="utf-8"))


def test_filled_simulated_mae_bps_quarantine_and_low_sample_guard(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    tca_mod = _load_feedback_module(repo_root)
    gates_mod = _load_gates_module(repo_root)

    hyp_id = "HYP_2026-12-22_MEAN_REVERSION"
    con = duckdb.connect(":memory:")
    try:
        fills_parquet = tmp_path / "warehouse" / "tca_fills" / "run_date=2026-12-22" / "fills.parquet"
        _write_parquet(
            con,
            fills_parquet,
            f"""
            SELECT * FROM (
                VALUES
                    (DATE '2026-12-22', '2026-12-22T15:00:00Z', '{hyp_id}', 'MEAN_REVERSION', 'BGC',  'BUY', 'FILLED_SIMULATED', 11.45, 10.60, 0.0),
                    (DATE '2026-12-22', '2026-12-22T15:01:00Z', '{hyp_id}', 'MEAN_REVERSION', 'HIW',  'BUY', 'FILLED_SIMULATED', 28.64, 28.60, 0.0),
                    (DATE '2026-12-22', '2026-12-22T15:02:00Z', '{hyp_id}', 'MEAN_REVERSION', 'NESR', 'BUY', 'FILLED_SIMULATED', 26.49, 20.70, 0.0),
                    (DATE '2026-12-22', '2026-12-22T15:03:00Z', '{hyp_id}', 'MEAN_REVERSION', 'SPB',  'BUY', 'FILLED_SIMULATED', 80.63, 69.00, 0.0),
                    (DATE '2026-12-22', '2026-12-22T15:04:00Z', '{hyp_id}', 'MEAN_REVERSION', 'STIM', 'BUY', 'FILLED_SIMULATED',  2.36,  1.85, 0.0)
            ) AS f(run_date, created_at_utc, hypothesis_id, strategy_id, ticker, side, status, fill_price, price_ref, slippage_bps)
            """,
        )

        bars_parquet = tmp_path / "warehouse" / "bars" / "run_date=2026-12-22" / "bars.parquet"
        _write_parquet(
            con,
            bars_parquet,
            """
            SELECT * FROM (
                VALUES
                    (DATE '2026-12-22', 'BGC',  10.69, 10.47, 10.62),
                    (DATE '2026-12-22', 'HIW',  28.76, 28.34, 28.73),
                    (DATE '2026-12-22', 'NESR', 20.88, 20.11, 20.78),
                    (DATE '2026-12-22', 'SPB',  69.90, 67.99, 68.32),
                    (DATE '2026-12-22', 'STIM',  1.89,  1.75, 1.76)
            ) AS b(run_date, ticker, high, low, close)
            """,
        )
    finally:
        con.close()

    # 1. Low min-samples (3 < 5): extreme FILLED_SIMULATED excursions should quarantine and demote.
    tca_report = json.loads(
        _run_tca_main(tmp_path, monkeypatch, tca_mod, min_samples=3).read_text(encoding="utf-8")
    )
    mr = tca_report["hypotheses"][hyp_id]
    assert mr["n_fills"] == 5
    assert mr["mae_bps"] is not None and mr["mae_bps"] < -1000
    assert mr["quarantined"] is True

    gates_report = _run_gates_main(tmp_path, monkeypatch, gates_mod)
    ds = gates_report["candidates"]["default_sleeve"]
    assert hyp_id in (ds.get("quarantined_hypotheses") or [])
    assert "quarantined_hypothesis" in (ds.get("failures") or [])
    assert ds["decision"] == "DEMOTED_QUARANTINE"

    # 2a. Re-running with min_samples=10 over existing report preserves prior quarantine.
    tca_preserved_path = _run_tca_main(tmp_path, monkeypatch, tca_mod, min_samples=10)
    tca_preserved = json.loads(tca_preserved_path.read_text(encoding="utf-8"))
    assert tca_preserved["hypotheses"][hyp_id]["quarantined"] is True
    assert tca_preserved["hypotheses"][hyp_id]["reason"] == "insufficient_samples_preserve_prior"

    # 2b. Fresh low-sample run (min_samples=10 > 5, no prior) does not quarantine or fail mae_bps.
    tca_preserved_path.unlink()
    tca_guarded = json.loads(
        _run_tca_main(tmp_path, monkeypatch, tca_mod, min_samples=10).read_text(encoding="utf-8")
    )
    assert tca_guarded["hypotheses"][hyp_id]["quarantined"] is False
    gates_guarded = _run_gates_main(tmp_path, monkeypatch, gates_mod)
    ds_guarded = gates_guarded["candidates"]["default_sleeve"]
    assert hyp_id not in (ds_guarded.get("quarantined_hypotheses") or [])
    assert "quarantined_hypothesis" not in (ds_guarded.get("failures") or [])
    assert "mae_bps" in (ds_guarded.get("failures") or [])

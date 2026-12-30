import importlib.util
from pathlib import Path

import duckdb


def _load_runner(repo_root: Path):
    mod_path = repo_root / "research" / "run_backtest.py"
    spec = importlib.util.spec_from_file_location("run_backtest_wf_under_test", mod_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _write_bars(bars_path: Path, rows: list[tuple]) -> None:
    bars_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            "CREATE TABLE bars (run_date DATE, ticker VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE)"
        )
        con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        con.execute(f"COPY bars TO '{bars_path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    finally:
        con.close()


def test_walk_forward_embargo_and_oos_degradation_gate(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    mod = _load_runner(repo_root)

    # 1. Pure window-builder embargo check: train_end -> test_start must skip `embargo` unique dates.
    con = duckdb.connect(":memory:")
    try:
        dates = [
            str(r[0])
            for r in con.execute(
                "SELECT CAST(DATE '2026-01-01' + INTERVAL (i) DAY AS VARCHAR) FROM range(120) t(i)"
            ).fetchall()
        ]
    finally:
        con.close()

    embargo = 3
    windows = mod._build_walk_forward_windows(
        dates=dates,
        train_size=40,
        test_size=15,
        step_size=20,
        embargo=embargo,
    )
    assert len(windows) >= 2
    date_to_idx = {d: i for i, d in enumerate(dates)}
    for _fold, train_dates, test_dates in windows:
        gap = date_to_idx[test_dates[0]] - date_to_idx[train_dates[-1]] - 1
        assert gap == embargo

    # 2. End-to-end OOS degradation gate check:
    # run_backtest builds walk-forward windows over unique signal dates in `by_date`.
    # Ensure total signal dates >= train_window + embargo_days + test_window (4 + 1 + 6 = 11).
    con = duckdb.connect(":memory:")
    try:
        all_dates = [
            str(r[0])
            for r in con.execute(
                "SELECT CAST(DATE '2026-01-01' + INTERVAL (i) DAY AS VARCHAR) FROM range(55) t(i)"
            ).fetchall()
        ]
    finally:
        con.close()

    train_sigs = set(all_dates[18:23])   # 5 dip dates -> 5 signal rows
    test_sigs = set(all_dates[28:38])    # 10 dip dates -> 10 signal rows

    rows = []
    for idx, dt in enumerate(all_dates):
        prev_dt = all_dates[idx - 1] if idx > 0 else None
        if prev_dt in train_sigs:
            # Strong +10% return on train signals
            rows.append((dt, "SPY", 82.0, 91.0, 81.0, 90.2, 1_500_000.0))
        elif prev_dt in test_sigs:
            # Decaying +1% return on test signals (> 35% degradation vs +10%)
            rows.append((dt, "SPY", 82.0, 84.0, 81.0, 82.82, 1_500_000.0))
        elif dt in train_sigs or dt in test_sigs:
            rows.append((dt, "SPY", 99.0, 100.0, 79.0, 80.0, 1_200_000.0))
        else:
            rows.append((dt, "SPY", 100.0, 101.0, 99.0, 100.0, 1_000_000.0))

    bars_path = tmp_path / "wf" / "bars.parquet"
    _write_bars(bars_path, rows)

    payload = mod.run_backtest(
        bars_glob=str(bars_path),
        candidate="wf_sleeve",
        hypothesis_id="HYP_WF_DECAY",
        lookback=10,
        base_slippage_bps=0.0,
        fee_bps=0.0,
        prompt_hash="wf_test",
        model_tag="wf_test",
        train_window=4,
        test_window=6,
        step_size=10,
        embargo_days=1,
        max_degradation_ratio=0.35,
    )
    wf = payload["candidates"]["wf_sleeve"]["walk_forward"]
    assert wf["folds_count"] >= 1
    assert wf["aggregate_is_1x"]["mean_ret"] > wf["aggregate_oos_1x"]["mean_ret"]
    assert wf["aggregate_degradation_ratio"] > 0.35
    assert wf["passed_oos_gate"] is False

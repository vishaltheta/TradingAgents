import importlib.util
from pathlib import Path

import duckdb


def _load_runner(repo_root: Path):
    mod_path = repo_root / "research" / "run_backtest.py"
    spec = importlib.util.spec_from_file_location("run_backtest_under_test", mod_path)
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


def test_signal_and_entry_ignore_future_bar_mutations_after_signal_date(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    mod = _load_runner(repo_root)

    # 29 trading days (2026-01-01 .. 2026-01-29):
    # - idx 25 (2026-01-26): dip close=80.0
    # - idx 26 (2026-01-27): prev_close=80.0 < 0.98 * rolling_mean_prev (~99.0) -> signal row
    #   exec_entry_px = LEAD(open, 1) -> idx 27 (2026-01-28) open=82.0
    #   exec_exit_px  = LEAD(open, 2) -> idx 28 (2026-01-29) open=84.0
    rows_a = []
    for idx in range(29):
        dt = f"2026-01-{idx + 1:02d}"
        if idx < 25:
            px = 100.0
            rows_a.append((dt, "AAPL", px, px + 1.0, px - 1.0, px, 1_000_000.0))
        elif idx == 25:
            rows_a.append((dt, "AAPL", 99.0, 100.0, 79.0, 80.0, 1_000_000.0))
        elif idx == 26:
            rows_a.append((dt, "AAPL", 81.0, 83.0, 79.5, 80.5, 1_000_000.0))
        elif idx == 27:
            rows_a.append((dt, "AAPL", 82.0, 86.0, 81.0, 85.0, 1_200_000.0))
        else:
            rows_a.append((dt, "AAPL", 84.0, 87.0, 83.0, 86.0, 1_100_000.0))

    # Variant B: mutate ONLY entry-bar non-open fields (high/low/close/volume) and exit-bar high/low/close.
    # Entry open (idx 27) and exit open (idx 28) stay identical, so mean_ret must be unchanged.
    rows_b = list(rows_a)
    rows_b[27] = ("2026-01-28", "AAPL", 82.0, 500.0, 1.0, 490.0, 9_999_999.0)
    rows_b[28] = ("2026-01-29", "AAPL", 84.0, 550.0, 10.0, 540.0, 9_999_999.0)

    # Variant C: mutate exit open (idx 28) as well; signal count and entry price must stay unchanged.
    rows_c = list(rows_a)
    rows_c[28] = ("2026-01-29", "AAPL", 120.0, 550.0, 10.0, 540.0, 9_999_999.0)

    bars_a = tmp_path / "a" / "bars.parquet"
    bars_b = tmp_path / "b" / "bars.parquet"
    bars_c = tmp_path / "c" / "bars.parquet"
    _write_bars(bars_a, rows_a)
    _write_bars(bars_b, rows_b)
    _write_bars(bars_c, rows_c)

    res_a = mod.run_backtest(
        bars_glob=str(bars_a),
        candidate="default_sleeve",
        hypothesis_id="HYP_TEST",
        lookback=20,
        base_slippage_bps=0.0,
        fee_bps=0.0,
        prompt_hash="h1",
        model_tag="m1",
    )
    res_b = mod.run_backtest(
        bars_glob=str(bars_b),
        candidate="default_sleeve",
        hypothesis_id="HYP_TEST",
        lookback=20,
        base_slippage_bps=0.0,
        fee_bps=0.0,
        prompt_hash="h1",
        model_tag="m1",
    )
    res_c = mod.run_backtest(
        bars_glob=str(bars_c),
        candidate="default_sleeve",
        hypothesis_id="HYP_TEST",
        lookback=20,
        base_slippage_bps=0.0,
        fee_bps=0.0,
        prompt_hash="h1",
        model_tag="m1",
    )

    cand_a = res_a["candidates"]["default_sleeve"]
    cand_b = res_b["candidates"]["default_sleeve"]
    cand_c = res_c["candidates"]["default_sleeve"]

    assert cand_a["shadow_fills"] == 1
    assert cand_b["shadow_fills"] == 1
    assert cand_c["shadow_fills"] == 1
    assert cand_a["backtest_stress"]["1x"]["mean_ret"] == cand_b["backtest_stress"]["1x"]["mean_ret"]
    assert cand_a["backtest_stress"]["1x"]["mean_ret"] != cand_c["backtest_stress"]["1x"]["mean_ret"]

    con = duckdb.connect(":memory:")
    try:
        out_a = con.execute(mod.compute_signal_sql(str(bars_a), 20)).fetchall()
        out_c = con.execute(mod.compute_signal_sql(str(bars_c), 20)).fetchall()
    finally:
        con.close()

    assert len(out_a) == len(out_c) == 1
    assert out_a[0][:4] == out_c[0][:4]  # ticker, run_date, raw_signal, exec_entry_px

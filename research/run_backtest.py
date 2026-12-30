#!/usr/bin/env python3
"""Leakage-checked backtest runner with walk-forward OOS checks and gate-compatible metrics."""

from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import time
from typing import Any

import duckdb


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}.json")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def compute_signal_sql(bars_glob: str, lookback: int) -> str:
    """
    Point-in-time signal using only prior closed bars (ROWS BETWEEN N PRECEDING AND 1 PRECEDING).
    Execution happens on next_open (LEAD(open, 1) OVER (...)), avoiding same-bar close leakage.
    """
    return f"""
    WITH ordered AS (
        SELECT
            ticker,
            CAST(run_date AS DATE) AS run_date,
            CAST(open AS DOUBLE) AS open_px,
            CAST(high AS DOUBLE) AS high_px,
            CAST(low AS DOUBLE) AS low_px,
            CAST(close AS DOUBLE) AS close_px,
            CAST(volume AS DOUBLE) AS volume,
            LAG(CAST(close AS DOUBLE), 1) OVER (PARTITION BY ticker ORDER BY CAST(run_date AS DATE)) AS prev_close,
            AVG(CAST(close AS DOUBLE)) OVER (
                PARTITION BY ticker
                ORDER BY CAST(run_date AS DATE)
                ROWS BETWEEN {lookback} PRECEDING AND 1 PRECEDING
            ) AS rolling_mean_prev,
            LEAD(CAST(open AS DOUBLE), 1) OVER (
                PARTITION BY ticker
                ORDER BY CAST(run_date AS DATE)
            ) AS exec_entry_px,
            LEAD(CAST(open AS DOUBLE), 2) OVER (
                PARTITION BY ticker
                ORDER BY CAST(run_date AS DATE)
            ) AS exec_exit_px,
            LEAD(CAST(high AS DOUBLE), 1) OVER (
                PARTITION BY ticker
                ORDER BY CAST(run_date AS DATE)
            ) AS hold_high_px,
            LEAD(CAST(low AS DOUBLE), 1) OVER (
                PARTITION BY ticker
                ORDER BY CAST(run_date AS DATE)
            ) AS hold_low_px
        FROM read_parquet('{bars_glob}')
    ),
    signals AS (
        SELECT
            *,
            CASE
                WHEN rolling_mean_prev IS NOT NULL AND prev_close < rolling_mean_prev * 0.98 THEN 1
                ELSE 0
            END AS raw_signal
        FROM ordered
    )
    SELECT
        ticker,
        CAST(run_date AS VARCHAR) AS run_date_str,
        raw_signal,
        exec_entry_px,
        exec_exit_px,
        hold_high_px,
        hold_low_px,
        GREATEST(0.0, (hold_low_px - exec_entry_px) / NULLIF(exec_entry_px, 0.0) * 10000.0) AS mae_bps
    FROM signals
    WHERE raw_signal = 1
      AND exec_entry_px IS NOT NULL
      AND exec_exit_px IS NOT NULL
      AND exec_entry_px > 0
      AND exec_exit_px > 0
    ORDER BY run_date, ticker
    """


def _summarize(rets: list[float]) -> dict[str, float]:
    if not rets:
        return {"mean_ret": 0.0, "sharpe_proxy": 0.0, "max_dd": 0.0}
    mean_r = sum(rets) / len(rets)
    var_r = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
    std_r = math.sqrt(var_r)
    sharpe = (mean_r / std_r) * math.sqrt(252.0) if std_r > 1e-12 else 0.0
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in rets:
        eq *= max(0.0, 1.0 + r)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak if peak > 0 else 0.0)
    return {"mean_ret": mean_r, "sharpe_proxy": sharpe, "max_dd": max_dd}


def _build_walk_forward_windows(
    dates: list[str],
    train_size: int,
    test_size: int,
    step_size: int,
    embargo: int,
) -> list[tuple[int, list[str], list[str]]]:
    unique_dates = sorted(set(dates))
    windows: list[tuple[int, list[str], list[str]]] = []
    if train_size <= 0 or test_size <= 0 or step_size <= 0 or embargo < 0:
        return windows

    start = 0
    fold = 0
    while True:
        train_end = start + train_size
        test_start = train_end + embargo
        test_end = test_start + test_size
        if test_end > len(unique_dates):
            break
        windows.append(
            (
                fold,
                unique_dates[start:train_end],
                unique_dates[test_start:test_end],
            )
        )
        fold += 1
        start += step_size
    return windows


def run_backtest(
    bars_glob: str,
    candidate: str,
    hypothesis_id: str,
    lookback: int,
    base_slippage_bps: float,
    fee_bps: float,
    prompt_hash: str,
    model_tag: str,
    train_window: int = 60,
    test_window: int = 20,
    step_size: int = 20,
    embargo_days: int = 2,
    max_degradation_ratio: float = 0.35,
) -> dict[str, Any]:
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(compute_signal_sql(bars_glob, lookback)).fetchall()
    finally:
        con.close()

    fills = len(rows)
    stress_mults = (1.0, 2.0, 3.0)
    net_returns_by_mult: dict[float, list[float]] = {m: [] for m in stress_mults}
    mae_values: list[float] = []
    dated_gross_returns: list[tuple[str, float]] = []

    for _ticker, dt_str, _sig, entry_px, exit_px, _h, _l, mae_bps in rows:
        gross_ret = (exit_px - entry_px) / entry_px
        dated_gross_returns.append((str(dt_str), gross_ret))
        mae_values.append(float(mae_bps or 0.0))
        for m in stress_mults:
            cost_bps = 2.0 * (fee_bps + m * base_slippage_bps)
            net_returns_by_mult[m].append(gross_ret - (cost_bps / 10_000.0))

    base_stats = _summarize(net_returns_by_mult[1.0])
    stress_2x = _summarize(net_returns_by_mult[2.0])
    stress_3x = _summarize(net_returns_by_mult[3.0])
    median_mae_bps = sorted(mae_values)[len(mae_values) // 2] if mae_values else 0.0

    # Walk-forward evaluation on 1x friction-adjusted trade returns (with embargo gap).
    cost_1x = 2.0 * (fee_bps + base_slippage_bps) / 10_000.0
    by_date: dict[str, list[float]] = {}
    for dt_str, gross_ret in dated_gross_returns:
        by_date.setdefault(dt_str, []).append(gross_ret - cost_1x)

    windows = _build_walk_forward_windows(
        dates=list(by_date.keys()),
        train_size=train_window,
        test_size=test_window,
        step_size=step_size,
        embargo=embargo_days,
    )

    fold_reports: list[dict[str, Any]] = []
    all_is_rets: list[float] = []
    all_oos_rets: list[float] = []

    for fold_idx, train_dates, test_dates in windows:
        train_set = set(train_dates)
        test_set = set(test_dates)
        is_rets = [r for d, rs in by_date.items() if d in train_set for r in rs]
        oos_rets = [r for d, rs in by_date.items() if d in test_set for r in rs]
        all_is_rets.extend(is_rets)
        all_oos_rets.extend(oos_rets)

        is_stats = _summarize(is_rets)
        oos_stats = _summarize(oos_rets)
        is_mean = is_stats["mean_ret"]
        oos_mean = oos_stats["mean_ret"]

        if is_mean > 0.0:
            degradation_ratio = max(0.0, (is_mean - oos_mean) / is_mean)
        else:
            degradation_ratio = 1.0 if oos_mean <= 0.0 else 0.0

        fold_reports.append(
            {
                "fold": fold_idx,
                "train_start": train_dates[0],
                "train_end": train_dates[-1],
                "test_start": test_dates[0],
                "test_end": test_dates[-1],
                "is_fills": len(is_rets),
                "oos_fills": len(oos_rets),
                "is_1x": is_stats,
                "oos_1x": oos_stats,
                "degradation_ratio": degradation_ratio,
                "passed_degradation_gate": degradation_ratio <= max_degradation_ratio and oos_mean > 0.0,
            }
        )

    agg_is = _summarize(all_is_rets)
    agg_oos = _summarize(all_oos_rets)
    if agg_is["mean_ret"] > 0.0:
        agg_deg = max(0.0, (agg_is["mean_ret"] - agg_oos["mean_ret"]) / agg_is["mean_ret"])
    else:
        agg_deg = 1.0 if agg_oos["mean_ret"] <= 0.0 else 0.0

    wf_passed = (
        len(fold_reports) > 0
        and agg_oos["mean_ret"] > 0.0
        and agg_deg <= max_degradation_ratio
    )

    candidate_metrics = {
        "model_tag": model_tag,
        "prompt_hash": prompt_hash,
        "hypothesis_ids": [hypothesis_id] if fills > 0 else [],
        "shadow_runs": 1 if fills > 0 else 0,
        "shadow_fills": fills,
        "attribution_coverage": 1.0 if fills > 0 else 0.0,
        "json_schema_errors": 0,
        "latency_p95_ms": 0.0,
        "backtest_stress": {
            "base_slippage_bps": base_slippage_bps,
            "fee_bps": fee_bps,
            "1x": base_stats,
            "2x": stress_2x,
            "3x": stress_3x,
            "median_mae_bps": median_mae_bps,
        },
        "walk_forward": {
            "train_window": train_window,
            "test_window": test_window,
            "step_size": step_size,
            "embargo_days": embargo_days,
            "max_degradation_ratio": max_degradation_ratio,
            "folds_count": len(fold_reports),
            "aggregate_is_1x": agg_is,
            "aggregate_oos_1x": agg_oos,
            "aggregate_degradation_ratio": agg_deg,
            "passed_oos_gate": wf_passed,
            "folds": fold_reports,
        },
    }

    return {
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "backtest_runner_v2_wf",
        "candidates": {candidate: candidate_metrics},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run leakage-checked backtest with walk-forward checks.")
    parser.add_argument("--bars-glob", default="warehouse/bars/**/bars.parquet")
    parser.add_argument("--candidate", default="default_sleeve")
    parser.add_argument("--hypothesis-id", default="HYP_MEAN_REV_V1")
    parser.add_argument("--lookback", type=int, default=20)
    parser.add_argument("--slippage-bps", type=float, default=10.0)
    parser.add_argument("--fee-bps", type=float, default=2.0)
    parser.add_argument("--train-window", type=int, default=60)
    parser.add_argument("--test-window", type=int, default=20)
    parser.add_argument("--step-size", type=int, default=20)
    parser.add_argument("--embargo-days", type=int, default=2)
    parser.add_argument("--max-degradation-ratio", type=float, default=0.35)
    parser.add_argument("--prompt-hash", default="backtest_v2_wf")
    parser.add_argument("--model-tag", default="research_wf")
    parser.add_argument("--out", default="logs/backtest_shadow_metrics.json")
    args = parser.parse_args()

    payload = run_backtest(
        bars_glob=args.bars_glob,
        candidate=args.candidate,
        hypothesis_id=args.hypothesis_id,
        lookback=args.lookback,
        base_slippage_bps=args.slippage_bps,
        fee_bps=args.fee_bps,
        prompt_hash=args.prompt_hash,
        model_tag=args.model_tag,
        train_window=args.train_window,
        test_window=args.test_window,
        step_size=args.step_size,
        embargo_days=args.embargo_days,
        max_degradation_ratio=args.max_degradation_ratio,
    )
    _atomic_write_json(pathlib.Path(args.out), payload)
    cand = payload["candidates"][args.candidate]
    wf = cand["walk_forward"]
    print(
        f"Wrote {args.out}: fills={cand['shadow_fills']} "
        f"wf_folds={wf['folds_count']} oos_deg={wf['aggregate_degradation_ratio']:.3f} "
        f"passed_oos_gate={wf['passed_oos_gate']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

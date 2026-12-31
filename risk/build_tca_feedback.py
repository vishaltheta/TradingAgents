#!/usr/bin/env python3
"""Compute rolling slippage, MFE, and MAE per hypothesis_id and write bounded TCA feedback."""

import argparse
import glob
import json
import math
import os
import pathlib
import time
import uuid

import duckdb

ROOT = pathlib.Path("/Users/vishalsharma/TradingAgents")


def atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def load_existing_report(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _norm_date(raw: object) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    return s[:10] if len(s) >= 10 else None


def _compute_fill_excursion_bps(
    side: str, fill_price: float, bar_low: float, bar_high: float
) -> tuple[float, float]:
    if fill_price <= 0:
        raise ValueError("fill_price must be positive")
    side_norm = (side or "BUY").strip().upper()
    if side_norm in {"SELL", "SHORT"}:
        mfe_bps = (fill_price - bar_low) / fill_price * 10000.0
        mae_bps = (fill_price - bar_high) / fill_price * 10000.0
    else:
        mfe_bps = (bar_high - fill_price) / fill_price * 10000.0
        mae_bps = (bar_low - fill_price) / fill_price * 10000.0
    return mfe_bps, mae_bps


def main() -> int:
    parser = argparse.ArgumentParser(description="Build bounded TCA feedback report.")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--tca-glob", default="warehouse/tca_fills/**/fills.parquet")
    parser.add_argument("--bars-glob", default="warehouse/bars/**/bars.parquet")
    parser.add_argument("--out", default="logs/tca_feedback_report.json")
    parser.add_argument("--window-fills", type=int, default=50, help="Rolling fills per hypothesis_id")
    parser.add_argument("--min-samples", type=int, default=5, help="Min fills before adjusting sizing")
    parser.add_argument("--quarantine-slip-bps", type=float, default=75.0, help="Mean slippage bps trigger")
    parser.add_argument("--quarantine-mae-bps", type=float, default=250.0, help="Worst MAE bps trigger")
    parser.add_argument("--min-mult", type=float, default=0.25)
    parser.add_argument("--max-mult", type=float, default=1.25)
    args = parser.parse_args()

    root = pathlib.Path(args.root)
    out_path = root / args.out
    prior = load_existing_report(out_path)
    prior_hyp = prior.get("hypotheses") if isinstance(prior.get("hypotheses"), dict) else {}

    tca_files = sorted(glob.glob(str(root / args.tca_glob), recursive=True))
    bar_files = sorted(glob.glob(str(root / args.bars_glob), recursive=True))

    # Exclude preview snapshots so they cannot double-count dated partitions.
    tca_files = [p for p in tca_files if "_attributed_preview" not in pathlib.Path(p).parts]

    now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    con = duckdb.connect(":memory:")

    rows = []
    try:
        if tca_files:
            tca_cols = {
                r[0]
                for r in con.execute(
                    "DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)", [tca_files]
                ).fetchall()
            }

            def expr(name: str, fallback: str) -> str:
                return name if name in tca_cols else fallback

            hyp_expr = expr("hypothesis_id", "CAST(NULL AS VARCHAR)")
            strat_expr = expr("strategy_id", "CAST(NULL AS VARCHAR)")
            ticker_expr = expr("ticker", "CAST(NULL AS VARCHAR)")
            side_expr = expr("side", "'BUY'")
            fill_expr = expr("fill_price", "CAST(NULL AS DOUBLE)")
            ref_expr = expr("price_ref", "fill_price")
            slip_expr = expr("slippage_bps", "CAST(NULL AS DOUBLE)")
            ts_expr = expr("coalesce(CAST(created_at_utc AS VARCHAR), CAST(run_date AS VARCHAR), '')", "''")
            attr_expr = f"""
                COALESCE(
                    NULLIF(TRIM(CAST({hyp_expr} AS VARCHAR)), ''),
                    CASE
                        WHEN UPPER(TRIM(COALESCE(CAST({strat_expr} AS VARCHAR), ''))) IN ('', 'DEFAULT', 'UNATTRIBUTED')
                            THEN NULL
                        ELSE TRIM(CAST({strat_expr} AS VARCHAR))
                    END,
                    'UNATTRIBUTED'
                )
            """

            sql = f"""
            WITH fills AS (
                SELECT
                    {attr_expr} AS hypothesis_id,
                    UPPER(TRIM(CAST({ticker_expr} AS VARCHAR))) AS ticker,
                    UPPER(TRIM(COALESCE(CAST({side_expr} AS VARCHAR), 'BUY'))) AS side,
                    CAST({fill_expr} AS DOUBLE) AS fill_price,
                    CAST({ref_expr} AS DOUBLE) AS price_ref,
                    CAST({slip_expr} AS DOUBLE) AS slippage_bps,
                    {ts_expr} AS ts,
                    ROW_NUMBER() OVER (
                        PARTITION BY {attr_expr}
                        ORDER BY {ts_expr} DESC
                    ) AS rn
                FROM read_parquet(?, union_by_name=true)
                WHERE {fill_expr} IS NOT NULL
            ),
            windowed AS (
                SELECT * FROM fills WHERE rn <= ?
            ),
            fill_rows AS (
                SELECT
                    hypothesis_id,
                    ticker,
                    side,
                    fill_price,
                    COALESCE(NULLIF(SUBSTR(CAST(run_date AS VARCHAR), 1, 10), ''), SUBSTR(CAST(ts AS VARCHAR), 1, 10)) AS day
                FROM windowed
            )
            SELECT
                hypothesis_id,
                COUNT(*) AS n_fills,
                AVG(
                    COALESCE(
                        slippage_bps,
                        CASE
                            WHEN price_ref IS NOT NULL AND price_ref > 0 THEN
                                CASE WHEN side = 'SELL' THEN (price_ref - fill_price) / price_ref * 10000.0
                                     ELSE (fill_price - price_ref) / price_ref * 10000.0 END
                            ELSE 0.0
                        END
                    )
                ) AS mean_slippage_bps,
                MIN(fill_price) AS min_fill,
                MAX(fill_price) AS max_fill,
                STRING_AGG(DISTINCT ticker, ',') AS tickers
            FROM windowed
            GROUP BY hypothesis_id
            """
            raw_stats = con.execute(sql, [tca_files, args.window_fills]).fetchall()

            # Optional excursion enrichment from bars.parquet when ticker & close exist
            bars_by_ticker = {}
            if bar_files:
                bar_cols = {
                    r[0]
                    for r in con.execute(
                        "DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)", [bar_files]
                    ).fetchall()
                }
                if {"ticker", "close"}.issubset(bar_cols):
                    high_col = "high" if "high" in bar_cols else "close"
                    low_col = "low" if "low" in bar_cols else "close"
                    b_rows = con.execute(
                        f"""
                        SELECT UPPER(TRIM(ticker)) AS ticker, MIN({low_col}) AS lo, MAX({high_col}) AS hi
                        FROM read_parquet(?, union_by_name=true)
                        WHERE close IS NOT NULL
                        GROUP BY 1
                        """,
                        [bar_files],
                    ).fetchall()
                    bars_by_ticker = {t: (lo, hi) for t, lo, hi in b_rows if t}
            bars_by_ticker_date = {}
            if bar_files:
                bar_cols = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM (DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true))"
                        if False
                        else "DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true)",
                        [bar_files],
                    ).fetchall()
                }
                date_col = next((c for c in ("run_date", "date", "trade_date", "bar_date", "ts", "timestamp") if c in bar_cols), None)
                if date_col and {"ticker", "low", "high"}.issubset(bar_cols):
                    d_rows = con.execute(
                        f"""
                        SELECT
                            UPPER(TRIM(CAST(ticker AS VARCHAR))) AS ticker,
                            SUBSTR(CAST({date_col} AS VARCHAR), 1, 10) AS day,
                            MIN(CAST(low AS DOUBLE)) AS lo,
                            MAX(CAST(high AS DOUBLE)) AS hi
                        FROM read_parquet(?, union_by_name=true)
                        WHERE ticker IS NOT NULL AND low IS NOT NULL AND high IS NOT NULL
                        GROUP BY 1, 2
                        """,
                        [bar_files],
                    ).fetchall()
                    bars_by_ticker_date = {
                        (t, d): (lo, hi)
                        for t, d, lo, hi in d_rows
                        if t and d and len(d) >= 10
                    }

            for hyp_id, n_fills, mean_slip, min_fill, max_fill, tickers_csv in raw_stats:
                mean_slip_val = float(mean_slip) if mean_slip is not None and not math.isnan(mean_slip) else 0.0
                t_list = [x for x in (tickers_csv or "").split(",") if x]

                # Compute per-fill side-aware MFE/MAE in bps scoped to same-day bars when available
                mfe_bps = None
                mae_bps = None
                if bars_by_ticker_date:
                    fill_details = con.execute(
                        """
                        SELECT
                            hypothesis_id,
                            ticker,
                            side,
                            fill_price,
                            COALESCE(NULLIF(SUBSTR(CAST(run_date AS VARCHAR), 1, 10), ''), SUBSTR(CAST(ts AS VARCHAR), 1, 10)) AS day
                        FROM (
                            SELECT
                                *,
                                ROW_NUMBER() OVER (
                                    PARTITION BY hypothesis_id
                                    ORDER BY ts DESC
                                ) AS rn
                            FROM (
                                SELECT
                                    {attr_expr} AS hypothesis_id,
                                    UPPER(TRIM(CAST({ticker_expr} AS VARCHAR))) AS ticker,
                                    UPPER(TRIM(COALESCE(CAST({side_expr} AS VARCHAR), 'BUY'))) AS side,
                                    CAST({fill_expr} AS DOUBLE) AS fill_price,
                                    run_date,
                                    {ts_expr} AS ts
                                FROM read_parquet(?, union_by_name=true)
                                WHERE {fill_expr} IS NOT NULL
                            )
                        )
                        WHERE hypothesis_id = ? AND rn <= ?
                        """.format(
                            attr_expr=attr_expr,
                            ticker_expr=ticker_expr,
                            side_expr=side_expr,
                            fill_expr=fill_expr,
                            ts_expr=ts_expr,
                        ),
                        [tca_files, hyp_id, args.window_fills],
                    ).fetchall()
                    mfe_samples, mae_samples = [], []
                    for _, f_ticker, f_side, f_price, f_day in fill_details:
                        bar = bars_by_ticker_date.get((f_ticker, f_day))
                        if not bar or f_price is None or float(f_price) <= 0:
                            continue
                        lo, hi = bar
                        if lo is None or hi is None:
                            continue
                        f_mfe, f_mae = _compute_fill_excursion_bps(f_side, float(f_price), float(lo), float(hi))
                        mfe_samples.append(f_mfe)
                        mae_samples.append(f_mae)
                    if mfe_samples:
                        mfe_bps = round(max(mfe_samples), 2)
                        mae_bps = round(min(mae_samples), 2)

                prior_entry = prior_hyp.get(hyp_id) if isinstance(prior_hyp.get(hyp_id), dict) else {}
                prior_mult = float(prior_entry.get("sizing_multiplier", 1.0))
                prior_quarantined = bool(prior_entry.get("quarantined", False))

                if int(n_fills) < args.min_samples:
                    mult = clamp(prior_mult, args.min_mult, args.max_mult)
                    quarantined = prior_quarantined
                    reason = "insufficient_samples_preserve_prior"
                else:
                    worst_mae_mag = abs(mae_bps) if mae_bps is not None else 0.0
                    quarantined = (
                        mean_slip_val >= args.quarantine_slip_bps
                        or worst_mae_mag >= args.quarantine_mae_bps
                    )
                    if quarantined:
                        mult = args.min_mult
                        reason = "quarantined_slippage_or_mae"
                    else:
                        # Linearly damp sizing multiplier as slippage rises toward quarantine threshold
                        penalty = max(0.0, mean_slip_val) / max(args.quarantine_slip_bps, 1.0)
                        raw_mult = 1.0 - 0.5 * penalty
                        mult = round(clamp(raw_mult, args.min_mult, args.max_mult), 4)
                        reason = "bounded_tca_feedback"

                rows.append((
                    hyp_id,
                    {
                        "n_fills": int(n_fills),
                        "tickers": t_list,
                        "rolling_slippage_bps": round(mean_slip_val, 2),
                        "mfe_bps": mfe_bps,
                        "mae_bps": mae_bps,
                        "sizing_multiplier": mult,
                        "quarantined": quarantined,
                        "reason": reason,
                        "updated_at_utc": now_utc,
                    },
                ))
    finally:
        con.close()

    hypotheses_out = {
        k: v for k, v in prior_hyp.items()
        if k != "UNATTRIBUTED"
    }
    for hyp_id, entry in rows:
        hypotheses_out[hyp_id] = entry

    quarantined_ids = sorted(k for k, v in hypotheses_out.items() if isinstance(v, dict) and v.get("quarantined"))
    report = {
        "updated_at_utc": now_utc,
        "window_fills": args.window_fills,
        "min_samples": args.min_samples,
        "bounds": {"min_multiplier": args.min_mult, "max_multiplier": args.max_mult},
        "tca_partitions": len(tca_files),
        "bars_partitions": len(bar_files),
        "quarantined_hypothesis_ids": quarantined_ids,
        "hypotheses": hypotheses_out,
    }

    atomic_write_json(out_path, report)
    print(
        f"Wrote {out_path}: hypotheses={len(hypotheses_out)}, "
        f"quarantined={len(quarantined_ids)}, tca_partitions={len(tca_files)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

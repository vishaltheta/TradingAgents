#!/usr/bin/env python3
"""Compute pairwise return correlations from warehouse/bars into risk/correlations.json."""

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
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=False))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0.0 or dy == 0.0:
        return None
    return round(num / (dx * dy), 6)



def _extract_bar_rows(con, files):
    desc = con.execute(
        "DESCRIBE SELECT * FROM read_parquet(?, union_by_name=true, hive_partitioning=false, filename=true)",
        [files],
    ).fetchall()
    cols = {r[0].lower(): r[0] for r in desc}
    sym_col = next((cols[k] for k in ("ticker", "symbol", "asset") if k in cols), None)
    px_col = next((cols[k] for k in ("adj_close", "close", "c") if k in cols), None)
    date_col = next(
        (cols[k] for k in ("date", "dt", "bar_date", "as_of", "as_of_date", "session_date", "timestamp", "ts", "datetime") if k in cols),
        None,
    )
    if not (sym_col and px_col):
        return [], sym_col, date_col, px_col
    if date_col:
        date_expr = f"TRY_CAST({date_col} AS DATE)"
    else:
        date_expr = (
            "COALESCE("
            "TRY_CAST(regexp_extract(filename, 'run_date=([0-9]{4}-[0-9]{2}-[0-9]{2})', 1) AS DATE), "
            "TRY_CAST(concat(regexp_extract(filename, 'year=([0-9]{4})', 1), '-', "
            "lpad(regexp_extract(filename, 'month=([0-9]{1,2})', 1), 2, '0'), '-01') AS DATE)"
            ")"
        )
    rows = con.execute(
        f"""
        WITH px AS (
            SELECT
                UPPER(TRIM(CAST({sym_col} AS VARCHAR))) AS sym,
                {date_expr} AS d,
                CAST({px_col} AS DOUBLE) AS close_px
            FROM read_parquet(?, union_by_name=true, hive_partitioning=false, filename=true)
            WHERE {px_col} IS NOT NULL AND NOT isnan(CAST({px_col} AS DOUBLE)) AND CAST({px_col} AS DOUBLE) > 0
        ),
        rets AS (
            SELECT
                sym,
                d,
                (close_px / LAG(close_px) OVER (PARTITION BY sym ORDER BY d)) - 1.0 AS ret
            FROM px
            WHERE d IS NOT NULL
        )
        SELECT sym, CAST(d AS VARCHAR), ret
        FROM rets
        WHERE ret IS NOT NULL AND NOT isnan(ret) AND isfinite(ret)
        ORDER BY sym, d
        """,
        [files],
    ).fetchall()
    return rows, sym_col, date_col or "path_derived", px_col


# --- CORRELATION_PREFLIGHT_HELPER ---
def _attach_correlation_preflight(
    payload: dict,
    *,
    min_periods: int = 20,
    source_tickers=None,
    series_by_sym=None,
    files_count: int | None = None,
    reason: str | None = None,
) -> dict:
    pairs = payload.get("pairs") if isinstance(payload.get("pairs"), dict) else {}
    tickers = set()
    overlap_days = 0

    for k, v in pairs.items():
        if not isinstance(v, dict):
            continue
        if "ticker_a" in v and "ticker_b" in v:
            tickers.add(v["ticker_a"])
            tickers.add(v["ticker_b"])
            obs = v.get("overlap_obs") or v.get("n_obs") or 0
            if isinstance(obs, (int, float)) and obs > overlap_days:
                overlap_days = int(obs)
        elif isinstance(v, dict):
            tickers.add(k)
            for _, edge in v.items():
                if isinstance(edge, dict):
                    obs = edge.get("n_obs") or edge.get("overlap_obs") or 0
                    if isinstance(obs, (int, float)) and obs > overlap_days:
                        overlap_days = int(obs)

    if overlap_days == 0 and isinstance(series_by_sym, dict) and len(series_by_sym) >= 2:
        syms = sorted(series_by_sym.keys())
        for i in range(len(syms)):
            sa = series_by_sym[syms[i]]
            for j in range(i + 1, len(syms)):
                sb = series_by_sym[syms[j]]
                shared = len(sa.keys() & sb.keys())
                if shared > overlap_days:
                    overlap_days = shared

    ticker_count = len(tickers)
    if reason is None:
        if files_count == 0:
            reason = "no_bar_files"
        elif ticker_count == 0:
            if not source_tickers:
                reason = "no_input_tickers"
            elif overlap_days < min_periods:
                reason = "insufficient_overlap_days"
            else:
                reason = "empty_correlation_matrix"
        else:
            reason = "ok"

    payload["reason"] = reason
    payload["overlap_days"] = overlap_days
    payload["min_periods"] = int(min_periods)
    return payload
# --- END CORRELATION_PREFLIGHT_HELPER ---


def main() -> int:
    raw_syms: set[str] = set()
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--bars-glob", default="warehouse/bars/**/*.parquet")
    parser.add_argument("--out", default="risk/correlations.json")
    parser.add_argument("--min-overlap-obs", type=int, default=20)
    args = parser.parse_args()

    root = pathlib.Path(args.root)
    files = sorted(glob.glob(str(root / args.bars_glob), recursive=True))
    now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    dropped: dict[str, str] = {}
    series_by_sym: dict[str, dict[str, float]] = {}

    if files:
        con = duckdb.connect(":memory:")
        try:
            rows, sym_col, date_col, px_col = _extract_bar_rows(con, files)
            if not (sym_col and px_col):
                print(f"WARN: missing required columns sym={sym_col} date={date_col} px={px_col}")
            else:
                for sym, d, ret in rows:
                    series_by_sym.setdefault(sym, {})[d] = float(ret)
                raw_syms = {
                    r[0]
                    for r in con.execute(
                        f"SELECT DISTINCT UPPER(TRIM(CAST({sym_col} AS VARCHAR))) FROM read_parquet(?, union_by_name=true, hive_partitioning=false, filename=true) WHERE {sym_col} IS NOT NULL",
                        [files],
                    ).fetchall()
                }
                for sym in sorted(raw_syms):
                    n_ret = len(series_by_sym.get(sym, {}))
                    if n_ret == 0:
                        dropped[sym] = "missing_or_nan_close_or_no_returns"
                    elif n_ret < args.min_overlap_obs:
                        dropped[sym] = f"fewer_than_{args.min_overlap_obs}_return_obs({n_ret})"
        finally:
            con.close()

    syms = sorted(series_by_sym.keys())
    pairs: dict[str, dict] = {}
    for i in range(len(syms)):
        for j in range(i + 1, len(syms)):
            a, b = syms[i], syms[j]
            sa, sb = series_by_sym[a], series_by_sym[b]
            shared_dates = sorted(sa.keys() & sb.keys())
            if len(shared_dates) < args.min_overlap_obs:
                continue
            xs = [sa[d] for d in shared_dates]
            ys = [sb[d] for d in shared_dates]
            r = pearson(xs, ys)
            if r is not None:
                pairs[f"{a}__{b}"] = {
                    "ticker_a": a,
                    "ticker_b": b,
                    "corr": r,
                    "overlap_obs": len(shared_dates),
                }

    out_path = root / args.out
    payload = {
        "updated_at_utc": now_utc,
        "method": "pearson_daily_returns",
        "min_overlap_obs": args.min_overlap_obs,
        "dropped_tickers": dropped,
        "pairs": pairs,
    }
    _attach_correlation_preflight(
        payload,
        min_periods=args.min_overlap_obs,
        source_tickers=sorted(raw_syms) or syms,
        series_by_sym=series_by_sym,
        files_count=len(files),
    )
    atomic_write_json(out_path, payload)
    print(f"Wrote {out_path}: pairs={len(pairs)} dropped={len(dropped)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

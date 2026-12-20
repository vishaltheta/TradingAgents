import json
import os
import warnings
from datetime import datetime, timedelta
import numpy as np
import pandas as pd
import yfinance as yf

warnings.filterwarnings("ignore")

SIGNALS_FILE = "quant_alpha_signals.json"
SNAPSHOTS_FILE = "shadow_snapshots.json"
BENCHMARK = "^GSPC"
HORIZONS = (5, 10, 30)


def _normalize_dt(idx: pd.Index) -> pd.DatetimeIndex:
    dt = pd.to_datetime(idx, errors="coerce")
    if isinstance(dt, pd.DatetimeIndex) and dt.tz is not None:
        dt = dt.tz_localize(None)
    return pd.DatetimeIndex(dt).normalize()


def load_snapshots() -> list[dict]:
    if not os.path.exists(SNAPSHOTS_FILE):
        return []
    try:
        with open(SNAPSHOTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_snapshots(records: list[dict]) -> None:
    with open(SNAPSHOTS_FILE, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=4)


def get_latest_benchmark_bar_date() -> str | None:
    try:
        df = yf.download(BENCHMARK, period="10d", progress=False, auto_adjust=True)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        closes = df["Close"].dropna()
        if closes.empty:
            return None
        idx = _normalize_dt(closes.index)
        idx = idx[~idx.isna()]
        if len(idx) == 0:
            return None
        return pd.Timestamp(idx.max()).strftime("%Y-%m-%d")
    except Exception:
        return None


def record_daily_snapshot(run_date_str: str | None = None) -> int:
    if not os.path.exists(SIGNALS_FILE):
        print(f"[ShadowEval] '{SIGNALS_FILE}' not found. Run quant_alpha_screener.py first.")
        return 0

    try:
        with open(SIGNALS_FILE, "r", encoding="utf-8") as f:
            signals = json.load(f)
    except Exception as e:
        print(f"[ShadowEval] Failed reading '{SIGNALS_FILE}': {e}")
        return 0

    if not isinstance(signals, list) or not signals:
        print("[ShadowEval] No signals in quant_alpha_signals.json to snapshot today.")
        return 0

    latest_spx_bar = get_latest_benchmark_bar_date()
    records = load_snapshots()
    existing_spx_bars = {str(r.get("benchmark_bar_date")) for r in records if r.get("benchmark_bar_date")}
    existing_snap_dates = {str(r.get("snapshot_date")) for r in records if r.get("snapshot_date")}

    if (
        run_date_str is None
        and latest_spx_bar
        and (latest_spx_bar in existing_spx_bars or latest_spx_bar in existing_snap_dates)
    ):
            print(
                f"[ShadowEval] Skipping duplicate snapshot: latest ^GSPC bar ({latest_spx_bar}) "
                f"already recorded (total stored: {len(records)})."
            )
            return 0

    snap_date = run_date_str or latest_spx_bar or datetime.now().strftime("%Y-%m-%d")
    existing_keys = {(r.get("snapshot_date"), r.get("ticker")) for r in records}

    added = 0
    for sig in signals:
        ticker = str(sig.get("ticker", "")).strip().upper()
        ref_price = sig.get("price")
        if not ticker or ref_price is None or float(ref_price) <= 0:
            continue
        key = (snap_date, ticker)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        records.append(
            {
                "id": f"{ticker}_{snap_date}",
                "snapshot_date": snap_date,
                "ticker": ticker,
                "entry_price": float(ref_price),
                "signal_type": sig.get("signal_type", "QUANT_ALPHA"),
                "alpha_score": sig.get("alpha_score"),
                "residual_mom_z": sig.get("residual_mom_z"),
                "rvol": sig.get("rvol"),
                "regime": sig.get("market_regime", {}).get("posture", "UNKNOWN"),
                "benchmark_bar_date": latest_spx_bar or snap_date,
                "evaluations": {},
            }
        )
        added += 1

    save_snapshots(records)
    print(f"[ShadowEval] Snapshot '{snap_date}': added {added} new signal records (total stored: {len(records)}).")
    return added


def _fetch_close_series(ticker: str, start_date: str, end_date: str) -> pd.Series:
    df = yf.download(ticker, start=start_date, end=end_date, progress=False, auto_adjust=True)
    if df is None or df.empty:
        return pd.Series(dtype=float)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if "Close" not in df.columns:
        return pd.Series(dtype=float)
    s = df["Close"].dropna().astype(float)
    s.index = _normalize_dt(s.index)
    s = s[~s.index.isna()]
    return s[~s.index.duplicated(keep="last")].sort_index()


def _forward_return_on_trading_days(series: pd.Series, snap_dt: pd.Timestamp, days: int) -> float | None:
    if series.empty:
        return None
    future_bars = series.loc[series.index > snap_dt]
    if len(future_bars) < days:
        return None
    base_bars = series.loc[series.index <= snap_dt]
    base_px = float(base_bars.iloc[-1]) if not base_bars.empty else None
    if base_px is None or base_px <= 0:
        return None
    exit_px = float(future_bars.iloc[days - 1])
    return float((exit_px - base_px) / base_px)


def evaluate_snapshots() -> list[dict]:
    records = load_snapshots()
    if not records:
        return []

    min_date = min(r["snapshot_date"] for r in records)
    start_str = (datetime.strptime(min_date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
    end_str = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")

    spx_series = _fetch_close_series(BENCHMARK, start_str, end_str)
    tickers = sorted({r["ticker"] for r in records if r.get("ticker")})
    price_cache: dict[str, pd.Series] = {t: _fetch_close_series(t, start_str, end_str) for t in tickers}

    updated = 0
    for rec in records:
        snap_dt = pd.Timestamp(rec["snapshot_date"]).normalize()
        t_series = price_cache.get(rec["ticker"], pd.Series(dtype=float))
        evals = rec.setdefault("evaluations", {})

        for h in HORIZONS:
            h_key = f"{h}d"
            if h_key in evals and evals[h_key].get("matured"):
                continue

            t_ret = _forward_return_on_trading_days(t_series, snap_dt, h)
            b_ret = _forward_return_on_trading_days(spx_series, snap_dt, h)

            if t_ret is not None and b_ret is not None:
                excess = t_ret - b_ret
                evals[h_key] = {
                    "matured": True,
                    "evaluated_on": datetime.now().strftime("%Y-%m-%d"),
                    "stock_return_pct": round(t_ret * 100.0, 2),
                    "spx_return_pct": round(b_ret * 100.0, 2),
                    "excess_return_pct": round(excess * 100.0, 2),
                    "beat_spx": bool(excess > 0),
                }
                updated += 1
            else:
                evals[h_key] = {"matured": False}

    save_snapshots(records)
    if updated:
        print(f"[ShadowEval] Matured {updated} new horizon return observations.")
    return records


def print_shadow_report(records: list[dict]) -> None:
    print("\n============================================================")
    print("🕵️  QUANT ALPHA SHADOW EVALUATION (VS ^GSPC)")
    print("============================================================")
    print(f"Total Logged Signal Snapshots : {len(records)}")

    for h in HORIZONS:
        h_key = f"{h}d"
        matured = [r["evaluations"][h_key] for r in records if r.get("evaluations", {}).get(h_key, {}).get("matured")]
        if not matured:
            print(f"  {h_key:>3} Horizon : 0 matured observations yet")
            continue

        avg_stock = float(np.mean([m["stock_return_pct"] for m in matured]))
        avg_spx = float(np.mean([m["spx_return_pct"] for m in matured]))
        avg_excess = float(np.mean([m["excess_return_pct"] for m in matured]))
        beat_rate = float(np.mean([100.0 if m["beat_spx"] else 0.0 for m in matured]))
        print(
            f"  {h_key:>3} Horizon : n={len(matured):<3} | "
            f"Avg Stock: {avg_stock:+6.2f}% | ^GSPC: {avg_spx:+6.2f}% | "
            f"Excess: {avg_excess:+6.2f}% | Beat ^GSPC: {beat_rate:5.1f}%"
        )
    print("============================================================\n")


def main() -> None:
    record_daily_snapshot()
    records = evaluate_snapshots()
    print_shadow_report(records)


if __name__ == "__main__":
    main()

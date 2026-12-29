import glob
import json
import os
import warnings

import numpy as np
import pandas as pd
import yfinance as yf

from quant_guards import check_ohlcv_hygiene
from screener import detect_market_regime

warnings.filterwarnings("ignore")

DATA_DIR = "./data"
OUTPUT_FILE = "quant_alpha_signals.json"
BENCHMARK = "^GSPC"
MAX_SHARE_PRICE = 2500.0


def _normalize_dt_index(idx: pd.Index) -> pd.DatetimeIndex:
    if np.issubdtype(idx.dtype, np.number):
        # Detect millisecond vs second epoch timestamps
        numeric = pd.to_numeric(idx, errors="coerce")
        unit = "ms" if np.nanmedian(np.abs(numeric)) > 1e11 else "s"
        dt = pd.to_datetime(numeric, unit=unit, errors="coerce")
    else:
        dt = pd.to_datetime(idx, errors="coerce")
    if isinstance(dt, pd.DatetimeIndex) and dt.tz is not None:
        dt = dt.tz_localize(None)
    return pd.DatetimeIndex(dt).normalize()


def load_benchmark_returns(period: str = "2y") -> pd.Series:
    bench = yf.download(BENCHMARK, period=period, progress=False, auto_adjust=True)
    if isinstance(bench.columns, pd.MultiIndex):
        bench.columns = bench.columns.get_level_values(0)
    closes = bench["Close"].dropna()
    closes.index = _normalize_dt_index(closes.index)
    closes = closes[~closes.index.isna()]
    closes = closes[~closes.index.duplicated(keep="last")].sort_index()
    return closes.pct_change().dropna()


def compute_residual_momentum(close: pd.Series, bench_ret: pd.Series) -> float | None:
    """
    Blitz-Huij-Martens Residual Momentum (252d formation, skipping last 21d).
    Strips out ^GSPC market beta and standardizes residual sum by residual std.
    """
    if len(close) < 260 or not isinstance(close.index, pd.DatetimeIndex):
        return None
    stock_ret = close.pct_change().dropna()
    aligned = pd.concat([stock_ret, bench_ret], axis=1, join="inner").dropna()
    aligned.columns = ["stock", "mkt"]
    if len(aligned) < 252:
        return None

    full = aligned.iloc[-252:]
    mkt_var = float(np.var(full["mkt"], ddof=1))
    if mkt_var <= 1e-12:
        return None

    cov = float(np.cov(full["stock"], full["mkt"], ddof=1)[0, 1])
    beta = cov / mkt_var
    alpha = float(full["stock"].mean() - beta * full["mkt"].mean())
    # Evaluate idiosyncratic residual drift over the 11-month formation window (excluding last 21d reversal)
    form_residuals = full["stock"].iloc[:-21] - (alpha + beta * full["mkt"].iloc[:-21])
    # Add back per-bar idiosyncratic alpha so cumulative drift is non-zero
    idio_returns = full["stock"].iloc[:-21] - beta * full["mkt"].iloc[:-21]
    res_std = float(form_residuals.std(ddof=1))
    if res_std <= 1e-9:
        return None

    return float(idio_returns.sum() / (res_std * np.sqrt(len(idio_returns))))


def detect_ttm_squeeze_release(df: pd.DataFrame) -> tuple[bool, float]:
    """
    Detects Bollinger Band (20, 2.0) inside Keltner Channel (20, 1.5 ATR) release
    above SMA20 & SMA200 with relative volume >= 1.5x.
    Expects lowercase columns: close, high, low, volume.
    """
    if len(df) < 210:
        return False, 0.0

    close = df["close"]
    high = df["high"]
    low = df["low"]
    vol = df["volume"]

    sma20 = close.rolling(20).mean()
    sma200 = close.rolling(200).mean()
    std20 = close.rolling(20).std(ddof=0)

    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr20 = tr.rolling(20).mean()

    squeeze_on = (2.0 * std20) < (1.5 * atr20)
    vol_avg20 = vol.rolling(20).mean().iloc[-1]
    rvol = float(vol.iloc[-1] / vol_avg20) if pd.notna(vol_avg20) and vol_avg20 > 0 else 0.0

    prior_squeeze = bool(squeeze_on.iloc[-6:-1].sum() >= 3)
    released_today = bool(not squeeze_on.iloc[-1] and squeeze_on.iloc[-2])
    trend_ok = bool(close.iloc[-1] > sma20.iloc[-1] > sma200.iloc[-1])

    if prior_squeeze and released_today and trend_ok and rvol >= 1.5:
        return True, rvol
    return False, rvol


def run_quant_alpha_scan(top_n: int = 10) -> None:
    regime = detect_market_regime()
    bench_ret = load_benchmark_returns("2y")
    csv_files = glob.glob(os.path.join(DATA_DIR, "**", "*.csv"), recursive=True)

    print(f"\n=== Running Institutional Quant Alpha Scan ({len(csv_files)} stocks) ===")
    eligible_count = 0
    res_mom_hits = 0
    squeeze_hits = 0
    candidates = []

    for path in csv_files:
        ticker = os.path.splitext(os.path.basename(path))[0].upper()
        try:
            df = pd.read_csv(path)
            df.columns = [str(c).strip().lower() for c in df.columns]
            if not {"close", "high", "low", "volume"}.issubset(df.columns):
                continue

            if "timestamp" in df.columns:
                dt_idx = _normalize_dt_index(df["timestamp"])
                df = df.assign(_dt=dt_idx).dropna(subset=["_dt", "close", "high", "low", "volume"])
                df = df[~df["_dt"].duplicated(keep="last")].sort_values("_dt").set_index("_dt")
            elif "date" in df.columns:
                dt_idx = _normalize_dt_index(df["date"])
                df = df.assign(_dt=dt_idx).dropna(subset=["_dt", "close", "high", "low", "volume"])
                df = df[~df["_dt"].duplicated(keep="last")].sort_values("_dt").set_index("_dt")
            else:
                df = df.dropna(subset=["close", "high", "low", "volume"])
                df.index = _normalize_dt_index(df.index)
                df = df[~df.index.isna()]
                df = df[~df.index.duplicated(keep="last")].sort_index()

            if (
                len(df) < 260
                or df["volume"].iloc[-1] <= 0
                or df["close"].iloc[-1] < 2.0
                or df["close"].iloc[-1] > MAX_SHARE_PRICE
            ):
                continue

            avg_dollar_vol = float((df["close"] * df["volume"]).rolling(20).mean().iloc[-1])
            if np.isnan(avg_dollar_vol) or avg_dollar_vol < 1_000_000:
                continue

            eligible_count += 1
            res_mom = compute_residual_momentum(df["close"], bench_ret)
            squeeze_fired, rvol = detect_ttm_squeeze_release(df)

            res_hit = res_mom is not None and res_mom > 1.25
            if res_hit:
                res_mom_hits += 1
            if squeeze_fired:
                squeeze_hits += 1

            if res_hit or squeeze_fired:
                score = (res_mom or 0.0) + (1.5 if squeeze_fired else 0.0)
                signal_type = (
                    "RESIDUAL_MOM+SQUEEZE"
                    if (res_hit and squeeze_fired)
                    else ("TTM_SQUEEZE_RELEASE" if squeeze_fired else "RESIDUAL_MOMENTUM")
                )
                candidates.append(
                    {
                        "ticker": ticker,
                        "signal_type": signal_type,
                        "score": round(score, 4),
                        "residual_mom_z": round(res_mom, 4) if res_mom is not None else None,
                        "rvol": round(rvol, 2),
                    }
                )
        except Exception:
            continue

    print(
        f"[Quant Alpha Diagnostics] Eligible (>=260 bars, vol>0, px>=2): {eligible_count} | "
        f"ResidualMom(>1.25): {res_mom_hits} | SqueezeRelease: {squeeze_hits} | "
        f"Combined Candidates: {len(candidates)}"
    )

    candidates.sort(key=lambda x: x["score"], reverse=True)
    shortlist = candidates[:35]

    validated = []
    for item in shortlist:
        if len(validated) >= top_n:
            break
        t = item["ticker"]
        try:
            hist = yf.download(t, period="3mo", progress=False, auto_adjust=True)
            if isinstance(hist.columns, pd.MultiIndex):
                hist.columns = hist.columns.get_level_values(0)
            ok, reason = check_ohlcv_hygiene(hist)
            if not ok:
                print(f"Skipping {t}: {reason}")
                continue

            tr = pd.concat(
                [
                    hist["High"] - hist["Low"],
                    (hist["High"] - hist["Close"].shift(1)).abs(),
                    (hist["Low"] - hist["Close"].shift(1)).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr14 = float(tr.rolling(14).mean().iloc[-1])
            last_px = float(hist["Close"].iloc[-1])
            if last_px > MAX_SHARE_PRICE:
                print(f"Skipping {t}: Share price ({last_px:.2f}) exceeds max cap ({MAX_SHARE_PRICE:.2f}).")
                continue

            validated.append(
                {
                    "ticker": t,
                    "price": round(last_px, 4),
                    "atr": round(atr14, 4),
                    "signal_type": item["signal_type"],
                    "alpha_score": item["score"],
                    "residual_mom_z": item["residual_mom_z"],
                    "rvol": item["rvol"],
                    "market_regime": regime,
                }
            )
        except Exception:
            continue

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(validated, f, indent=4)

    print(f"[Success] Institutional Quant Alpha Scan complete! Saved {len(validated)} assets to '{OUTPUT_FILE}'.")


if __name__ == "__main__":
    run_quant_alpha_scan()

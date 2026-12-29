from __future__ import annotations

import math

import numpy as np
import pandas as pd


def _clamp_0_100(val: float) -> float:
    if val is None or not math.isfinite(float(val)):
        return 0.0
    return round(max(0.0, min(100.0, float(val))), 2)


def _compute_atr(df: pd.DataFrame, period: int = 14) -> float:
    high = df["High"].astype(float)
    low = df["Low"].astype(float)
    close = df["Close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_series = tr.rolling(period).mean().dropna()
    return float(atr_series.iloc[-1]) if not atr_series.empty else float("nan")


def _compute_rsi(close: pd.Series, period: int = 2) -> float:
    delta = close.diff()
    gain = delta.clip(lower=0.0).rolling(period).mean()
    loss = (-delta.clip(upper=0.0)).rolling(period).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    val = rsi.dropna()
    return float(val.iloc[-1]) if not val.empty else 50.0


def score_vcp(df: pd.DataFrame, market_risk_on: bool = True) -> dict | None:
    """Scores a Stage-2 VCP breakout setup on a 0-100 scale."""
    if not market_risk_on or df is None or len(df) < 200:
        return None

    close = df["Close"].astype(float)
    volume = df["Volume"].astype(float)
    price = float(close.iloc[-1])
    sma_50 = float(close.iloc[-50:].mean())
    sma_200 = float(close.iloc[-200:].mean())
    atr = _compute_atr(df, 14)
    if not (math.isfinite(price) and price > 0 and math.isfinite(atr) and atr > 0):
        return None

    # Require Stage-2 uptrend (Price > 50d SMA > 200d SMA)
    if not (price > sma_50 > sma_200):
        return None

    atr_10 = float(df["High"].iloc[-10:].sub(df["Low"].iloc[-10:]).mean())
    atr_50 = float(df["High"].iloc[-50:].sub(df["Low"].iloc[-50:]).mean())
    contraction_ratio = atr_10 / atr_50 if atr_50 > 0 else 1.0
    contraction_pts = max(0.0, min(45.0, (1.10 - contraction_ratio) * 125.0))

    high_50 = float(close.iloc[-50:].max())
    dist_from_high_pct = max(0.0, (high_50 - price) / high_50) if high_50 > 0 else 1.0
    proximity_pts = max(0.0, min(35.0, (1.0 - dist_from_high_pct / 0.10) * 35.0))

    avg_vol_20 = float(volume.iloc[-21:-1].mean())
    rel_vol = float(volume.iloc[-1]) / avg_vol_20 if avg_vol_20 > 0 else 1.0
    vol_pts = max(0.0, min(20.0, ((rel_vol - 0.85) / 1.15) * 20.0))

    score = _clamp_0_100(contraction_pts + proximity_pts + vol_pts)
    stop_price = round(max(0.01, price - 1.5 * atr), 4)
    target_price = round(price + 3.25 * atr, 4)

    return {
        "strategy": "VCP",
        "score": score,
        "entry": round(price, 4),
        "stop": stop_price,
        "target": target_price,
        "atr": round(atr, 4),
        "meta": {
            "contraction_ratio": round(contraction_ratio, 3),
            "dist_from_50d_high_pct": round(dist_from_high_pct * 100.0, 2),
            "rel_vol_20d": round(rel_vol, 2),
        },
    }



import json as _json  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_OOS_RESULTS_PATH = _Path("oos_comparison_results.json")
_MEAN_REV_MIN_SCORE = 80.0


def _is_mean_rev_oos_validated() -> bool:
    """Returns True only if MEAN_REV_ONLY achieved positive OOS avg_net_r and Sharpe ratio."""
    if not _OOS_RESULTS_PATH.exists():
        return False
    try:
        rows = _json.loads(_OOS_RESULTS_PATH.read_text(encoding="utf-8"))
        for row in rows:
            if str(row.get("mode", "")).upper() == "MEAN_REV_ONLY":
                avg_r = float(row.get("avg_net_r", 0.0))
                sharpe = float(row.get("sharpe_ratio", 0.0))
                return avg_r > 0.0 and sharpe > 0.0
    except Exception:
        return False
    return False


def score_mean_reversion(df: pd.DataFrame, market_risk_on: bool = True) -> dict | None:
    """Scores a dual-regime-filtered RSI(2) pullback setup on a 0-100 scale."""
    if not _is_mean_rev_oos_validated():
        return None
    if not market_risk_on or df is None or len(df) < 200:
        return None

    close = df["Close"].astype(float)
    price = float(close.iloc[-1])
    sma_200 = float(close.iloc[-200:].mean())
    atr = _compute_atr(df, 14)
    if not (math.isfinite(price) and price > 0 and math.isfinite(atr) and atr > 0):
        return None

    # Require stock above 200-day SMA alongside SPY > 200-day SMA
    if price <= sma_200:
        return None

    rsi_2 = _compute_rsi(close, period=2)
    if rsi_2 > 10.0:
        return None

    mean_10 = float(close.iloc[-10:].mean())
    std_10 = float(close.iloc[-10:].std())
    z_score_10 = (price - mean_10) / std_10 if std_10 > 1e-9 else 0.0

    # Deep RSI(2) flush (< 20, strongest < 5) + negative 10d z-score
    rsi_pts = max(0.0, min(55.0, ((10.0 - rsi_2) / 9.0) * 55.0))
    z_pts = max(0.0, min(30.0, (-z_score_10 / 2.2) * 30.0))
    trend_cushion_pct = (price - sma_200) / sma_200
    trend_pts = max(0.0, min(15.0, (trend_cushion_pct / 0.15) * 15.0))

    score = _clamp_0_100(rsi_pts + z_pts + trend_pts)
    if score < _MEAN_REV_MIN_SCORE:
        return None
    stop_price = round(max(0.01, price - 1.75 * atr), 4)
    target_price = round(max(price + 2.0 * atr, mean_10), 4)

    return {
        "strategy": "MEAN_REV",
        "score": score,
        "entry": round(price, 4),
        "stop": stop_price,
        "target": target_price,
        "atr": round(atr, 4),
        "meta": {
            "rsi_2": round(rsi_2, 2),
            "z_score_10": round(z_score_10, 2),
            "above_sma200_pct": round(trend_cushion_pct * 100.0, 2),
        },
    }


def evaluate_ticker_signals(ticker: str, df: pd.DataFrame, market_risk_on: bool = True) -> dict | None:
    """Evaluates VCP and MEAN_REV and picks the higher-scoring setup."""
    vcp = score_vcp(df, market_risk_on=market_risk_on)
    mr = score_mean_reversion(df, market_risk_on=market_risk_on)

    candidates = [c for c in (vcp, mr) if c is not None and c["score"] > 0]
    if not candidates:
        return None

    best = max(candidates, key=lambda c: c["score"])
    return {
        "ticker": ticker,
        "selected_strategy": best["strategy"],
        "quant_score": best["score"],
        "entry": best["entry"],
        "stop": best["stop"],
        "target": best["target"],
        "atr": best["atr"],
        "vcp_score": vcp["score"] if vcp else 0.0,
        "mean_rev_score": mr["score"] if mr else 0.0,
        "details": best["meta"],
    }

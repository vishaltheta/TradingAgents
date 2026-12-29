import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd


def _extract_latest_timestamp(df: pd.DataFrame) -> pd.Timestamp | None:
    """Return the latest bar timestamp from DatetimeIndex or common date/epoch columns."""
    if isinstance(df.index, pd.DatetimeIndex) and len(df.index) > 0:
        ts = pd.Timestamp(df.index[-1])
        return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts

    for col in ("Date", "date", "Datetime", "datetime", "Timestamp", "timestamp"):
        if col in df.columns:
            series = df[col].dropna()
            if series.empty:
                return None
            last_val = series.iloc[-1]
            if isinstance(last_val, (int, float, np.integer, np.floating)):
                val = float(last_val)
                if not np.isfinite(val) or val <= 0:
                    return None
                unit = "ms" if val > 1e11 else "s"
                return pd.to_datetime(val, unit=unit, utc=True).tz_localize(None)
            ts = pd.to_datetime(last_val, utc=True, errors="coerce")
            if pd.notna(ts):
                return ts.tz_localize(None)
    return None


def check_ohlcv_hygiene(
    df: pd.DataFrame,
    min_bars: int = 60,
    max_atr_pct: float = 12.0,
    max_single_day_drop_pct: float = 22.0,
    max_intraday_drop_pct: float = 22.0,
    max_age_days: int | None = None,
    reference_date: datetime | None = None,
    max_nan_bars: int = 5,
) -> tuple[bool, str]:
    """
    ml4t + Lean data hygiene check:
    - Ensures enough history without NaN/inf gaps
    - Rejects extreme ATR% volatility or severe single-bar crash/gap anomalies
    - Optionally rejects stale latest-bar dates when max_age_days is set
    """
    if df is None or df.empty or len(df) < min_bars:
        return False, "Insufficient history bars"

    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = df.columns.get_level_values(0)

    required = {"Close", "High", "Low"}
    if not required.issubset(df.columns):
        return False, "Missing OHLC columns"

    if max_age_days is not None:
        latest_ts = _extract_latest_timestamp(df)
        if latest_ts is None:
            return False, "Missing or unparseable latest bar date"
        ref = reference_date or datetime.now(timezone.utc)
        ref_ts = pd.Timestamp(ref)
        if ref_ts.tzinfo is not None:
            ref_ts = ref_ts.tz_convert("UTC").tz_localize(None)
        age_days = (ref_ts - latest_ts).total_seconds() / 86400.0
        if age_days > max_age_days:
            return False, f"Stale latest bar ({age_days:.1f}d old > {max_age_days}d)"

    sub = df[["Close", "High", "Low"]].tail(min_bars).copy()
    sub = sub.replace([np.inf, -np.inf], np.nan).dropna()
    min_required_bars = max(1, int(min_bars) - max(0, int(max_nan_bars)))
    if len(sub) < min_required_bars or (sub["Close"] <= 0).any():
        return False, "Invalid/non-positive price data"

    closes = sub["Close"].astype(float)
    highs = sub["High"].astype(float)
    lows = sub["Low"].astype(float)

    prev_close = closes.shift(1)
    tr = pd.concat(
        [
            highs - lows,
            (highs - prev_close).abs(),
            (lows - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    atr_14 = float(tr.tail(14).mean())
    last_close = float(closes.iloc[-1])
    atr_pct = (atr_14 / last_close) * 100.0 if last_close > 0 else 999.0

    daily_rets = closes.pct_change().dropna()
    worst_drop_pct = abs(float(daily_rets.min()) * 100.0) if not daily_rets.empty else 0.0

    low_vs_prev_close = ((lows - prev_close) / prev_close).dropna() * 100.0
    worst_low_drop_pct = abs(float(low_vs_prev_close.min())) if not low_vs_prev_close.empty else 0.0

    if atr_pct > max_atr_pct:
        return False, f"Extreme volatility (ATR%={atr_pct:.1f}% > {max_atr_pct:.1f}%)"

    if worst_drop_pct > max_single_day_drop_pct:
        return False, f"Severe gap/drop anomaly ({worst_drop_pct:.1f}% > {max_single_day_drop_pct:.1f}%)"

    if worst_low_drop_pct > max_intraday_drop_pct:
        return False, f"Severe intraday low gap/drop ({worst_low_drop_pct:.1f}% > {max_intraday_drop_pct:.1f}%)"

    return True, "OK"


def validate_live_price(
    ticker: str,
    current_price: float | None,
    previous_price: float | None,
    entry_price: float,
    volume: float | None = None,
) -> tuple[bool, float, str]:
    """Validate a live quote against previous close and entry price."""
    if current_price is None or not np.isfinite(current_price) or current_price <= 0:
        return False, 0.0, f"{ticker}: invalid live price"
    if previous_price is not None and np.isfinite(previous_price) and previous_price > 0:
        jump_pct = abs((current_price - previous_price) / previous_price) * 100.0
        if jump_pct > 50.0:
            return False, float(current_price), f"{ticker}: anomalous price jump ({jump_pct:.1f}%)"
    if entry_price <= 0 or not np.isfinite(entry_price):
        return False, float(current_price), f"{ticker}: invalid entry price"
    if volume is not None and np.isfinite(volume) and volume < 0:
        return False, float(current_price), f"{ticker}: negative volume"
    return True, float(current_price), "OK"


# _GUARDED_SIGNAL_WRITER: avoid wiping existing non-empty signal files with empty payloads
def should_skip_empty_signal_overwrite(target_path, payload) -> bool:
    try:
        if payload:
            return False
        p = Path(target_path)
        if not p.exists() or p.stat().st_size <= 2:
            return False
        existing = json.loads(p.read_text(encoding="utf-8"))
        return isinstance(existing, list) and len(existing) > 0
    except Exception:
        return False


_should_skip_empty_signal_overwrite = should_skip_empty_signal_overwrite

import os
import json
import logging
import warnings
import numpy as np
import pandas as pd
import yfinance as yf
from kaggle_loader import load_kaggle_price_data
from quant_guards import check_ohlcv_hygiene, _should_skip_empty_signal_overwrite

OUTPUT_FILE = "mean_reversion_signals.json"


def evaluate_mean_reversion(
    df: pd.DataFrame,
    ticker: str,
    min_avg_volume: float | None = None,
    min_avg_dollar_volume: float | None = None,
) -> dict | None:
    """Evaluates stock for Mean Reversion (Statistical Arbitrage Dip-Buying):

    1. Trend Filter: Price > 200-day SMA (Long-term bull regime).
    2. Stretch Trigger: Z-Score <= -2.0 relative to 20-day SMA.
    3. Target: Exit at 20-day SMA mean.
    4. Stop Loss: Entry - 1.5 * ATR.
    """
    if len(df) < 200:
        return None

    # _MR_EVAL_LIQUIDITY_GUARD: optional 20-bar share volume and dollar-volume thresholds
    _env_vol = os.environ.get("MR_MIN_AVG_VOLUME", "").strip()
    _env_dvol = os.environ.get("MR_MIN_AVG_DOLLAR_VOLUME", "").strip()
    _min_vol = float(min_avg_volume) if min_avg_volume is not None else (float(_env_vol) if _env_vol else 0.0)
    _min_dvol = float(min_avg_dollar_volume) if min_avg_dollar_volume is not None else (float(_env_dvol) if _env_dvol else 0.0)
    if _min_vol > 0.0 or _min_dvol > 0.0:
        _cols = {str(c).strip().lower(): c for c in df.columns}
        _c_col = _cols.get("close")
        _v_col = _cols.get("volume")
        if _c_col is None or _v_col is None:
            return None
        _c_s = pd.to_numeric(df[_c_col], errors="coerce")
        _v_s = pd.to_numeric(df[_v_col], errors="coerce")
        _c_clean = _c_s[_c_s.notna() & (_c_s > 0)].tail(20)
        _v_clean = _v_s.reindex(_c_clean.index).fillna(0.0).tail(20)
        if len(_c_clean) < 20 or len(_v_clean) < 20:
            return None
        _avg_vol = float(_v_clean.mean())
        _avg_dvol = float((_c_clean.to_numpy(dtype=float) * _v_clean.to_numpy(dtype=float)).mean())
        if _avg_vol < _min_vol or _avg_dvol < _min_dvol:
            return None

    # _EVAL_MR_LIQUIDITY_FILTERS: enforce optional 20-bar volume and dollar-volume floors
    _env_vol = os.environ.get("MR_MIN_AVG_VOLUME", "").strip()
    _env_dvol = os.environ.get("MR_MIN_AVG_DOLLAR_VOLUME", "").strip()
    _min_vol = float(min_avg_volume) if min_avg_volume is not None else (float(_env_vol) if _env_vol else 0.0)
    _min_dvol = float(min_avg_dollar_volume) if min_avg_dollar_volume is not None else (float(_env_dvol) if _env_dvol else 0.0)
    if _min_vol > 0.0 or _min_dvol > 0.0:
        _cols = {str(c).strip().lower(): c for c in df.columns}
        _c_col = _cols.get("close")
        _v_col = _cols.get("volume")
        if _c_col is None or _v_col is None:
            return None
        _c_s = pd.to_numeric(df[_c_col], errors="coerce")
        _v_s = pd.to_numeric(df[_v_col], errors="coerce")
        _c_clean = _c_s[_c_s.notna() & (_c_s > 0)].tail(20)
        _v_clean = _v_s.reindex(_c_clean.index).fillna(0.0).tail(20)
        if len(_c_clean) < 20 or len(_v_clean) < 20:
            return None
        _avg_vol = float(_v_clean.mean())
        _avg_dvol = float((_c_clean.to_numpy(dtype=float) * _v_clean.to_numpy(dtype=float)).mean())
        if _avg_vol < _min_vol or _avg_dvol < _min_dvol:
            return None

    hygiene = check_ohlcv_hygiene(df, max_age_days=None)
    if isinstance(hygiene, tuple):
        passed = bool(hygiene[0])
    elif isinstance(hygiene, dict):
        passed = bool(hygiene.get("ok", hygiene.get("passed", True)))
    else:
        passed = bool(hygiene)
    if not passed:
        return None

    close = df["Close"]
    high = df["High"]
    low = df["Low"]

    current_price = float(close.iloc[-1])

    # 1. Rolling Moving Averages
    sma_20 = float(close.tail(20).mean())
    sma_200 = float(close.tail(200).mean())

    # 2. Compute 20-day Rolling Standard Deviation & Z-Score
    std_20 = float(close.tail(20).std())
    if not (
        np.isfinite(current_price)
        and np.isfinite(sma_20)
        and np.isfinite(sma_200)
        and np.isfinite(std_20)
        and current_price > 1.0
        and std_20 > 0
    ):
        return None

    z_score = (current_price - sma_20) / std_20

    # 3. Calculate 14-day ATR for volatility-based stops
    tr = np.maximum(
        high - low,
        np.maximum(
            abs(high - close.shift(1)),
            abs(low - close.shift(1)),
        ),
    )
    atr = float(tr.tail(14).mean())
    if not np.isfinite(atr) or atr <= 0 or not np.isfinite(z_score):
        return None

    # --- Screening Rules ---
    # Rule A: Stock MUST be in a macro uptrend (Above 200-day SMA) to avoid falling knives
    if current_price < sma_200:
        return None

    # Rule B: Stock MUST be dynamically stretched at least 2.0 Standard Deviations below 20-day mean
    if z_score > -2.0:
        return None

    # Calculate Targets
    target_price = round(sma_20, 2)  # Revert to 20-day SMA
    stop_loss = round(current_price - (1.5 * atr), 2)
    upside_pct = round(((target_price - current_price) / current_price) * 100, 2)

    return {
        "ticker": ticker,
        "strategy": "MEAN_REVERSION",
        "price": current_price,
        "sma_20_target": target_price,
        "sma_200": round(sma_200, 2),
        "z_score": round(z_score, 2),
        "atr_14": round(atr, 2),
        "stop_loss": stop_loss,
        "projected_upside_pct": upside_pct,
        "time_exit_days": 15,  # Mandatory exit after 15 sessions if target isn't reached
    }


def run_mean_reversion_scan(
    min_avg_volume: float | None = None,
    min_avg_dollar_volume: float | None = None,
):
    print(
        "\n=== Running Mean Reversion Screener (Z-Score <= -2.0 & SMA 200 Filter) ==="
    )
    stock_data = load_kaggle_price_data("./data")

    candidates = []
    # _MR_LIQUIDITY_FILTERS: resolve optional liquidity thresholds from args or environment
    _env_vol = os.environ.get("MR_MIN_AVG_VOLUME", "").strip()
    _env_dvol = os.environ.get("MR_MIN_AVG_DOLLAR_VOLUME", "").strip()
    _min_vol = float(min_avg_volume) if min_avg_volume is not None else (float(_env_vol) if _env_vol else 0.0)
    _min_dvol = float(min_avg_dollar_volume) if min_avg_dollar_volume is not None else (float(_env_dvol) if _env_dvol else 0.0)
    _filtered_liquidity = 0

    for ticker, df in stock_data.items():
        if _min_vol > 0.0 or _min_dvol > 0.0:
            _cols = {str(c).strip().lower(): c for c in df.columns}
            _c_col = _cols.get("close")
            _v_col = _cols.get("volume")
            if _c_col is None or _v_col is None:
                _filtered_liquidity += 1
                continue
            _c_s = pd.to_numeric(df[_c_col], errors="coerce")
            _v_s = pd.to_numeric(df[_v_col], errors="coerce")
            _c_clean = _c_s[_c_s.notna() & (_c_s > 0)].tail(20)
            _v_clean = _v_s.reindex(_c_clean.index).fillna(0.0).tail(20)
            if len(_c_clean) < 20 or len(_v_clean) < 20:
                _filtered_liquidity += 1
                continue
            _avg_vol = float(_v_clean.mean())
            _avg_dvol = float((_c_clean.to_numpy(dtype=float) * _v_clean.to_numpy(dtype=float)).mean())
            if _avg_vol < _min_vol or _avg_dvol < _min_dvol:
                _filtered_liquidity += 1
                continue
        res = evaluate_mean_reversion(
            df,
            ticker,
            min_avg_volume=min_avg_volume,
            min_avg_dollar_volume=min_avg_dollar_volume,
        )
        if res:
            candidates.append(res)

    # Sort candidates by most oversold Z-score
    candidates.sort(key=lambda x: x["z_score"])

    # Save outputs
    _top_mr = candidates[:10]
    if not _should_skip_empty_signal_overwrite(OUTPUT_FILE, _top_mr):
        with open(OUTPUT_FILE, "w") as f:
            json.dump(_top_mr, f, indent=4)

    print(
        f"[Success] Found {len(candidates)} Mean Reversion setups. Saved top 10 to '{OUTPUT_FILE}'."
    )


if __name__ == "__main__":
    run_mean_reversion_scan()

import re

_LEADING_DOLLAR_RE = re.compile(r"^\$+")

def normalize_yfinance_ticker(ticker: str) -> str:
    """Normalize display/cashtag symbols like '$SPY' -> 'SPY' for yfinance."""
    return _LEADING_DOLLAR_RE.sub("", (ticker or "").strip()).upper()

import glob
import json
import os
import warnings
import numpy as np
import pandas as pd
import yfinance as yf
from quant_guards import check_ohlcv_hygiene, _should_skip_empty_signal_overwrite
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError


from signals import evaluate_ticker_signals
from pathlib import Path
import re

DATA_DIR = "./data"
OUTPUT_FILE = "market_signals.json"
BENCHMARK = "^GSPC"


def _compute_spy_risk_on() -> bool:
    """Returns True when SPY closes above its 200-day SMA (defaults True if unavailable)."""
    try:
        spy_df = _safe_yf_download(normalize_tickers("SPY", log_stripped=True), period="1y", timeout_sec=12.0) if "_safe_yf_download" in globals() else None
        if spy_df is None or getattr(spy_df, "empty", True):
            return True
        close = spy_df["Close"]
        if hasattr(close, "iloc") and getattr(close, "ndim", 1) > 1:
            close = close.iloc[:, 0]
        close = close.dropna().astype(float)
        if len(close) < 200:
            return True
        return bool(float(close.iloc[-1]) > float(close.iloc[-200:].mean()))
    except Exception:
        return True

def _attach_dual_signal_scores(row: dict, df, market_risk_on: bool | None = None) -> dict:
    """Attaches 0-100 VCP and Mean-Reversion scores from signals.py if df is available."""
    ticker = str(row.get("ticker", "")).strip()
    if not ticker or df is None or getattr(df, "empty", True):
        return row
    if market_risk_on is None:
        market_risk_on = _compute_spy_risk_on()
    sig = evaluate_ticker_signals(ticker, df, market_risk_on=market_risk_on)
    if sig:
        row["selected_strategy"] = sig["selected_strategy"]
        row["quant_score"] = sig["quant_score"]
        row["vcp_score"] = sig["vcp_score"]
        row["mean_rev_score"] = sig["mean_rev_score"]
        row["signal_entry"] = sig["entry"]
        row["signal_stop"] = sig["stop"]
        row["signal_target"] = sig["target"]
        row["signal_atr"] = sig["atr"]
    else:
        row.setdefault("selected_strategy", "NONE")
        row.setdefault("quant_score", 0.0)
        row.setdefault("vcp_score", 0.0)
        row.setdefault("mean_rev_score", 0.0)
    return row



_YF_CACHE_DIR = Path(".cache/yf_bars")

def _safe_yf_download(ticker_or_sym: str, period: str = "6mo", timeout_sec: float = 12.0):
    """Downloads OHLCV with a hard timeout and falls back to cached/local CSV on stall or error."""
    _YF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(ticker_or_sym))
    cache_file = _YF_CACHE_DIR / f"{safe_name}_{period}.csv"

    def _call():
        return yf.download(
            normalize_tickers(ticker_or_sym, log_stripped=True),
            period=period,
            progress=False,
            auto_adjust=True,
            threads=False,
        )

    df = None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_call)
            df = fut.result(timeout=timeout_sec)
        if df is not None and not getattr(df, "empty", True):
            df.to_csv(cache_file)
            return df
    except FuturesTimeoutError:
        print(f"[warn] yf.download timed out ({timeout_sec}s) for {ticker_or_sym}; trying cache/local CSV.")
    except Exception as exc:
        print(f"[warn] yf.download failed for {ticker_or_sym}: {exc}")

    if cache_file.exists():
        try:
            cached = pd.read_csv(cache_file, index_col=0)
            if not cached.empty:
                try:
                    cached.index = pd.to_datetime(cached.index, format="ISO8601", utc=True).tz_convert("America/New_York")
                except Exception:
                    cached.index = pd.to_datetime(cached.index, errors="coerce")
            if cached is not None and not cached.empty:
                return cached
        except Exception:
            pass

    for csv_dir in (Path("."), Path("data"), Path("historical_data"), Path("market_data")):
        for pat in (f"{ticker_or_sym}.csv", f"{safe_name}.csv", f"*{safe_name}*.csv"):
            matches = list(csv_dir.glob(pat)) if csv_dir.exists() else []
            if matches:
                try:
                    local_df = pd.read_csv(matches[0])
                    if "Date" in local_df.columns:
                        local_df["Date"] = pd.to_datetime(local_df["Date"])
                        local_df = local_df.set_index("Date")
                    if not local_df.empty:
                        return local_df
                except Exception:
                    continue
    return None

def detect_market_regime() -> dict:
    try:
        bench = _safe_yf_download(normalize_tickers(BENCHMARK, log_stripped=True), period="1y", timeout_sec=12.0)
        if isinstance(bench.columns, pd.MultiIndex):
            bench.columns = bench.columns.get_level_values(0)
        closes = bench["Close"].dropna()
        if len(closes) >= 200:
            sma200 = float(closes.rolling(200).mean().iloc[-1])
            last_px = float(closes.iloc[-1])
            is_risk_on = last_px >= sma200
            return {
                "posture": "RISK_ON" if is_risk_on else "RISK_OFF",
                "exposure_scaling": 1.0 if is_risk_on else 0.5,
                "reason": f"{BENCHMARK} {'above' if is_risk_on else 'below'} 200-day SMA ({'Bullish' if is_risk_on else 'Bearish'})",
            }
    except Exception:
        pass
    return {
        "posture": "RISK_OFF",
        "exposure_scaling": 0.5,
        "reason": "Benchmark fallback to conservative RISK_OFF",
    }


def scan_local_csvs(
    limit_candidates: int = 40,
    min_avg_volume: float = 250_000.0,
    min_avg_dollar_volume: float = 1_000_000.0,
) -> list[tuple[str, float]]:
    # _PHASE1_LIQUIDITY_FILTER: filter liquid names when Volume is present; skip gracefully if absent
    csv_files = glob.glob(os.path.join(DATA_DIR, "**", "*.csv"), recursive=True)
    print(f"[Info] Found {len(csv_files)} CSV files. Loading data into memory...")
    print(f"\n=== Phase 1: Institutional VCP & Cross-Sectional Scan ({len(csv_files)} stocks) ===")

    scored = []
    for path in csv_files:
        ticker = os.path.splitext(os.path.basename(path))[0].upper()
        try:
            df = pd.read_csv(path)
            df.rename(columns={c: c.strip().capitalize() for c in df.columns}, inplace=True)
            if "Date" in df.columns:
                df = df.sort_values("Date")
            elif "Timestamp" in df.columns:
                df = df.sort_values("Timestamp")
            if "Close" not in df.columns or len(df) < 60:
                continue
            closes = pd.to_numeric(df["Close"], errors="coerce").dropna()
            if len(closes) < 60 or float(closes.iloc[-1]) < 3.0:
                continue

            sma20 = closes.rolling(20).mean().iloc[-1]
            sma50 = closes.rolling(50).mean().iloc[-1]
            last_px = closes.iloc[-1]
            high_20 = closes.tail(20).max()

            if pd.isna(sma20) or pd.isna(sma50) or sma50 <= 0 or high_20 <= 0:
                continue

            # Optional liquidity check only when Volume column is present with finite values
            if "Volume" in df.columns and (min_avg_volume > 0 or min_avg_dollar_volume > 0):
                vols = pd.to_numeric(df["Volume"], errors="coerce").dropna().tail(20)
                if not vols.empty:
                    avg_vol = float(vols.mean())
                    if not np.isfinite(avg_vol) or avg_vol < min_avg_volume:
                        continue
                    if min_avg_dollar_volume > 0:
                        px_tail = closes.tail(len(vols))
                        if len(px_tail) == len(vols):
                            avg_dvol = float((px_tail.to_numpy(dtype=float) * vols.to_numpy(dtype=float)).mean())
                            if not np.isfinite(avg_dvol) or avg_dvol < min_avg_dollar_volume:
                                continue

            # VCP / momentum proximity score: above 20/50 SMA and near 20-day high
            trend_score = ((last_px / sma50) - 1.0) + (last_px / high_20)
            if last_px >= sma20 * 0.97:
                scored.append((ticker, float(trend_score)))
        except Exception:
            continue

    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit_candidates]


def _normalize_quant_scores(candidates: list[tuple[str, float]]) -> dict[str, float]:
    """Map ticker -> normalized 0-100 score from Phase 1 trend_score values."""
    if not candidates:
        return {}
    scores = [s for _, s in candidates]
    max_s = max(scores)
    min_s = min(scores)
    span = max_s - min_s
    score_map: dict[str, float] = {}
    for ticker, raw_score in candidates:
        if not np.isfinite(raw_score) or span <= 0.0:
            norm = 50.0
        else:
            norm = ((raw_score - min_s) / span) * 100.0
        norm = max(0.0, min(100.0, float(norm)))
        score_map[ticker.upper()] = round(norm, 1)
    return score_map


# --- TICKER_NORMALIZER ---
import re as _ticker_re_mod

_TICKER_RE = _ticker_re_mod.compile(r"^[A-Z0-9][A-Z0-9._=-]{0,19}$")

def normalize_ticker(raw, *, log_stripped=False):
    if raw is None:
        return None
    s = str(raw).strip().upper()
    stripped = False
    while s.startswith("$"):
        s = s[1:].strip()
        stripped = True
    if not s or not _TICKER_RE.match(s):
        return None
    if stripped and log_stripped:
        print(f"[WARN] Normalized cashtag ticker -> {s} (from {raw!r})")
    return s

def normalize_tickers(items, *, log_stripped=False):
    out = []
    seen = set()
    for item in items:
        norm = normalize_ticker(item, log_stripped=log_stripped)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out

def main():
    regime = detect_market_regime()
    print(f"[Market Regime] Posture: {regime['posture']} | Exposure Scaling: {int(regime['exposure_scaling']*100)}% ({regime['reason']})")

    candidates = scan_local_csvs(limit_candidates=40)
    quant_scores = _normalize_quant_scores(candidates)
    print(f"=== Phase 2: Batch Live Validation ({len(candidates)} candidates) ===")

    # _PHASE2_SKIP_DIAGNOSTICS
    signals = []
    skip_counts: dict[str, int] = {}

    def _record_skip(sym: str, category: str, detail: str) -> None:
        skip_counts[category] = skip_counts.get(category, 0) + 1
        print(f"Skipping {sym} [{category}]: {detail}")

    for ticker, _ in candidates:
        if len(signals) >= 10:
            break
        try:
            df = _safe_yf_download(normalize_tickers(ticker, log_stripped=True), period="6mo", timeout_sec=12.0)
            if df is None or getattr(df, "empty", True):
                _record_skip(ticker, "empty_or_missing_df", "No OHLCV data returned")
                continue

            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)

            ok, reason = check_ohlcv_hygiene(df, min_bars=60, max_atr_pct=12.0, max_single_day_drop_pct=22.0, max_age_days=5)
            if not ok:
                cat = reason.split("(", 1)[0].strip() if reason else "hygiene_failed"
                _record_skip(ticker, cat, reason)
                continue

            closes = df["Close"].astype(float)
            highs = df["High"].astype(float)
            lows = df["Low"].astype(float)
            prev_close = closes.shift(1)
            tr = pd.concat([(highs - lows), (highs - prev_close).abs(), (lows - prev_close).abs()], axis=1).max(axis=1)
            atr = float(tr.tail(14).mean())
            # _LAST_VALID_CLOSE_FALLBACK: fallback to last valid non-NaN close if trailing bar is NaN
            _valid_closes = closes.dropna()
            raw_price = float(closes.iloc[-1]) if (len(closes) and pd.notna(closes.iloc[-1])) else (float(_valid_closes.iloc[-1]) if len(_valid_closes) else float("nan"))

            if not (
                np.isfinite(raw_price)
                and np.isfinite(atr)
                and raw_price > 1.0
                and atr > 0.0
            ):
                _record_skip(ticker, "invalid_price_or_atr", f"price={raw_price}, atr={atr}")
                continue

            price = round(raw_price, 2)

            _sig_row = {
                "ticker": ticker,
                "price": price,
                "atr": round(atr, 4),
                "quant_score": quant_scores.get(ticker, 0.0),
                "market_regime": regime,
            }

            _attach_dual_signal_scores(_sig_row, df)
            signals.append(_sig_row)
        except Exception as exc:
            _record_skip(ticker, f"exception:{type(exc).__name__}", str(exc))
            continue

    total_skipped = sum(skip_counts.values())
    print(f"[Phase 2 Summary] Accepted: {len(signals)} | Skipped: {total_skipped}")
    for cat, cnt in sorted(skip_counts.items(), key=lambda x: (-x[1], x[0])):
        print(f"  - {cat}: {cnt}")

    if not _should_skip_empty_signal_overwrite(OUTPUT_FILE, signals):
        with open(OUTPUT_FILE, "w") as f:
            json.dump(signals, f, indent=4)

    print(f"\n[Success] Screen complete! Saved {len(signals)} assets to '{OUTPUT_FILE}'.")


if __name__ == "__main__":
    main()

# === PILLAR1_PIT_FEEDS ===
import os as _os
from datetime import datetime as _dt, timezone as _tz
from data_contracts import ContractConfig as _ContractConfig
from data_feeds import fetch_bars_with_fallback as _fetch_bars_with_fallback
from market_store import MarketStore as _MarketStore

_PIT_STORE: _MarketStore | None = None

def pit_feeds_enabled() -> bool:
    return _os.getenv("ENABLE_PIT_FEEDS", "0").strip().lower() in ("1", "true", "yes", "on")

def fetch_screener_bars(symbol: str, as_of_date: str | None = None, lookback_days: int = 400):
    """
    Feature-flagged PIT-safe bar loader for screener.py.
    When ENABLE_PIT_FEEDS=1, routes through data_feeds -> data_contracts -> MarketStore.
    Returns (df, source, diagnostics).
    """
    global _PIT_STORE
    if not pit_feeds_enabled():
        return None, "legacy_disabled", []
    if _PIT_STORE is None:
        _PIT_STORE = _MarketStore()
    eff_date = as_of_date or _dt.now(_tz.utc).strftime("%Y-%m-%d")
    cfg = _ContractConfig(
        max_abs_return=float(_os.getenv("PIT_MAX_ABS_RETURN", "0.80")),
        max_gap_days=int(_os.getenv("PIT_MAX_GAP_DAYS", "7")),
        quarantine_spikes=_os.getenv("PIT_QUARANTINE_SPIKES", "0").strip().lower() in ("1", "true", "yes"),
    )
    return _fetch_bars_with_fallback(
        symbol=symbol,
        as_of_date=eff_date,
        store=_PIT_STORE,
        cfg=cfg,
    )

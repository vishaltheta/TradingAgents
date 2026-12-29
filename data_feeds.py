from __future__ import annotations

import os
from collections.abc import Callable
from urllib.parse import quote

import pandas as pd
import requests

from data_contracts import ContractConfig, validate_bars
from market_store import MarketStore


def _normalize_bars(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [str(c[0]).strip().title() for c in out.columns]
    else:
        out.columns = [str(c).strip().title() for c in out.columns]
    if "Adj Close" in out.columns and "Close" not in out.columns:
        out["Close"] = out["Adj Close"]
    return out


def fetch_tiingo_daily(symbol: str, lookback_days: int = 400, timeout: float = 10.0) -> pd.DataFrame | None:
    token = os.getenv("TIINGO_API_KEY", "").strip()
    if not token:
        return None
    start_date = (pd.Timestamp.utcnow() - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    url = f"https://api.tiingo.com/tiingo/daily/{quote(symbol.upper())}/prices"
    resp = requests.get(
        url,
        params={"startDate": start_date, "token": token},
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    rows = resp.json()
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df["Date"] = pd.to_datetime(df["date"], utc=True)
    df = df.set_index("Date").rename(
        columns={
            "open": "Open",
            "high": "High",
            "low": "Low",
            "adjClose": "Close",
            "close": "RawClose",
            "volume": "Volume",
        }
    )
    if "Close" not in df.columns and "RawClose" in df.columns:
        df["Close"] = df["RawClose"]
    return _normalize_bars(df[["Open", "High", "Low", "Close", "Volume"]])


def fetch_alpaca_daily(symbol: str, lookback_days: int = 400, timeout: float = 10.0) -> pd.DataFrame | None:
    key = os.getenv("APCA_API_KEY_ID", "").strip()
    secret = os.getenv("APCA_API_SECRET_KEY", "").strip()
    if not key or not secret:
        return None
    start = (pd.Timestamp.utcnow() - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    feed = os.getenv("ALPACA_DATA_FEED", "iex").strip() or "iex"
    resp = requests.get(
        "https://data.alpaca.markets/v2/stocks/bars",
        params={"symbols": symbol.upper(), "timeframe": "1Day", "start": start, "feed": feed, "limit": 10000},
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
        timeout=timeout,
    )
    resp.raise_for_status()
    bars = (resp.json().get("bars") or {}).get(symbol.upper()) or []
    if not bars:
        return None
    df = pd.DataFrame(bars)
    df["Date"] = pd.to_datetime(df["t"], utc=True)
    df = df.set_index("Date").rename(
        columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
    )
    return _normalize_bars(df[["Open", "High", "Low", "Close", "Volume"]])


def fetch_massive_daily(symbol: str, lookback_days: int = 400, timeout: float = 10.0) -> pd.DataFrame | None:
    api_key = os.getenv("MASSIVE_API_KEY", "").strip() or os.getenv("POLYGON_API_KEY", "").strip()
    if not api_key:
        return None
    end_date = pd.Timestamp.utcnow().strftime("%Y-%m-%d")
    start_date = (pd.Timestamp.utcnow() - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    url = f"https://api.massive.com/v2/aggs/ticker/{quote(symbol.upper())}/range/1/day/{start_date}/{end_date}"
    resp = requests.get(
        url,
        params={"adjusted": "true", "sort": "asc", "limit": 50000, "apiKey": api_key},
        timeout=timeout,
    )
    resp.raise_for_status()
    results = resp.json().get("results") or []
    if not results:
        return None
    df = pd.DataFrame(results)
    df["Date"] = pd.to_datetime(df["t"], unit="ms", utc=True)
    df = df.set_index("Date").rename(
        columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
    )
    return _normalize_bars(df[["Open", "High", "Low", "Close", "Volume"]])


def fetch_yfinance_daily(symbol: str, period: str = "1y") -> pd.DataFrame | None:
    import yfinance as yf

    df = yf.Ticker(symbol).history(period=period, auto_adjust=True)
    return _normalize_bars(df)


def build_default_fetchers(lookback_days: int = 400) -> list[tuple[str, Callable[[str], pd.DataFrame | None]]]:
    chain: list[tuple[str, Callable[[str], pd.DataFrame | None]]] = []
    if os.getenv("TIINGO_API_KEY", "").strip():
        chain.append(("tiingo", lambda s: fetch_tiingo_daily(s, lookback_days=lookback_days)))
    if os.getenv("APCA_API_KEY_ID", "").strip() and os.getenv("APCA_API_SECRET_KEY", "").strip():
        chain.append(("alpaca", lambda s: fetch_alpaca_daily(s, lookback_days=lookback_days)))
    if (os.getenv("MASSIVE_API_KEY", "").strip() or os.getenv("POLYGON_API_KEY", "").strip()):
        chain.append(("massive", lambda s: fetch_massive_daily(s, lookback_days=lookback_days)))
    chain.append(("yfinance", lambda s: fetch_yfinance_daily(s, period="1y")))
    return chain


def fetch_bars_with_fallback(
    symbol: str,
    as_of_date: str,
    store: MarketStore,
    fetchers: list[tuple[str, Callable[[str], pd.DataFrame | None]]] | None = None,
    cfg: ContractConfig | None = None,
) -> tuple[pd.DataFrame | None, str, list[str]]:
    if cfg is None:
        cfg = ContractConfig()
    diagnostics: list[str] = []
    active_fetchers = fetchers if fetchers is not None else build_default_fetchers()

    for source_name, fn in active_fetchers:
        try:
            raw = fn(symbol)
            if raw is None:
                diagnostics.append(f"{source_name}:skip_or_empty")
                continue
            cleaned, report = validate_bars(raw, symbol=symbol, cfg=cfg)
            diagnostics.append(f"{source_name}:{report.issues}")
            if report.passed and not cleaned.empty:
                store.write_bars(symbol=symbol, source=source_name, df=cleaned)
                pit = cleaned[cleaned.index.strftime("%Y-%m-%d") <= as_of_date]
                if not pit.empty:
                    return pit, source_name, diagnostics
        except Exception as exc:
            diagnostics.append(f"{source_name}:err={exc}")

    pit_cached = store.query_pit(symbol=symbol, as_of_date=as_of_date)
    if not pit_cached.empty:
        diagnostics.append("parquet_pit:hit")
        return pit_cached, "parquet_pit", diagnostics

    return None, "none", diagnostics

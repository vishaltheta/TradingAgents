#!/usr/bin/env python3
"""Safely refresh current_price in open_positions.json from yfinance."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import yfinance as yf

_LEADING_DOLLAR_RE = re.compile(r"^\$+")


def normalize_yfinance_ticker(ticker: str) -> str:
    """Normalize display/cashtag symbols like '$SPY' -> 'SPY' for yfinance."""
    return _LEADING_DOLLAR_RE.sub("", (ticker or "").strip()).upper()


def _extract_latest_close(df: Any, yf_sym: str, single_ticker: bool) -> float | None:
    if df is None or getattr(df, "empty", True):
        return None

    try:
        if single_ticker:
            series = df["Close"] if "Close" in df else df
        else:
            if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
                close_df = df["Close"] if "Close" in df.columns.get_level_values(0) else df
                if yf_sym not in close_df.columns:
                    return None
                series = close_df[yf_sym]
            else:
                series = df["Close"] if "Close" in df else df

        cleaned = series.dropna()
        if cleaned.empty:
            return None
        val = float(cleaned.iloc[-1])
        if not math.isfinite(val) or val <= 0.0:
            return None
        return round(val, 4)
    except Exception:
        return None


def fetch_marks(yf_tickers: list[str], period: str = "5d") -> dict[str, float]:
    if not yf_tickers:
        return {}

    single = len(yf_tickers) == 1
    target = yf_tickers[0] if single else yf_tickers

    df = yf.download(
        target,
        period=period,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )

    marks: dict[str, float] = {}
    for sym in yf_tickers:
        price = _extract_latest_close(df, sym, single_ticker=single)
        if price is not None:
            marks[sym] = price
    return marks


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh open_positions.json marks via yfinance.")
    parser.add_argument("--positions-file", default="open_positions.json")
    parser.add_argument("--backups-dir", default="backups")
    parser.add_argument("--period", default="5d", help="yfinance lookback period (default: 5d)")
    parser.add_argument("--dry-run", action="store_true", help="Print proposed updates without writing")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any position fails to get a valid positive mark",
    )
    args = parser.parse_args()

    pos_path = Path(args.positions_file)
    if not pos_path.exists():
        print(f"ERROR: missing {pos_path}", file=sys.stderr)
        return 2

    raw = json.loads(pos_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("positions"), dict):
        positions = raw["positions"]
        is_dict_doc = True
    else:
        print("ERROR: expected {'positions': {...}} dict in open_positions.json", file=sys.stderr)
        return 2

    ticker_map: dict[str, str] = {}
    for sym in positions.keys():
        norm = normalize_yfinance_ticker(str(sym))
        if norm:
            ticker_map[str(sym)] = norm

    unique_yf = list(dict.fromkeys(ticker_map.values()))
    marks = fetch_marks(unique_yf, period=args.period)

    now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    updated: list[str] = []
    skipped: list[str] = []

    for sym, pos in positions.items():
        if not isinstance(pos, dict):
            skipped.append(f"{sym}(non-dict)")
            continue
        yf_sym = ticker_map.get(str(sym))
        price = marks.get(yf_sym) if yf_sym else None
        if price is None:
            skipped.append(f"{sym}(no-valid-mark)")
            continue

        old_entry = pos.get("entry_price")
        old_mark = pos.get("current_price")
        pos["current_price"] = price
        pos["mark_updated_at_utc"] = now_utc
        updated.append(f"{sym}: {old_mark} -> {price} (entry_price={old_entry} preserved)")

    for line in updated:
        print(f"UPDATED {line}")
    for item in skipped:
        print(f"WARN skipped {item}", file=sys.stderr)

    if args.dry_run:
        print("DRY_RUN: no files written.")
    elif updated:
        backup_dir = Path(args.backups_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
        backup_path = backup_dir / f"open_positions.pre_mark_refresh.{stamp}.json"
        shutil.copy2(pos_path, backup_path)

        if is_dict_doc:
            raw["positions"] = positions
        pos_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        print(f"BACKUP {backup_path}")
        print(f"WROTE {pos_path}")

    if args.strict and skipped:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

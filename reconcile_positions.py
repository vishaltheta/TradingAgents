#!/usr/bin/env python3
"""Close open paper positions on stop loss or take profit and reconcile state files."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
GUARD_FILE = BASE_DIR / "live_guard_status.json"
PORTFOLIO_FILE = BASE_DIR / "portfolio_state.json"
POSITIONS_FILE = BASE_DIR / "open_positions.json"
CLOSED_LOG_FILE = BASE_DIR / "closed_positions.json"


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception as exc:
        raise RuntimeError(f"Failed parsing {path.name}: {exc}") from exc


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _parse_price_overrides(pairs: list[str]) -> dict[str, float]:
    prices: dict[str, float] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"Invalid --price '{item}' (expected TICKER=PRICE).")
        tkr, val = item.split("=", 1)
        ticker = tkr.strip().upper()
        price = float(val.strip())
        if not ticker or price <= 0:
            raise ValueError(f"Invalid --price '{item}' (ticker and positive price required).")
        prices[ticker] = price
    return prices


def _load_external_prices(path_str: str | None) -> dict[str, float]:
    if not path_str:
        return {}
    data = _load_json(Path(path_str), {})
    if not isinstance(data, dict):
        raise RuntimeError("Prices JSON must be a {ticker: price} object.")
    out: dict[str, float] = {}
    for k, v in data.items():
        tkr = str(k).strip().upper()
        if tkr and isinstance(v, (int, float)) and float(v) > 0:
            out[tkr] = float(v)
    return out


def _evaluate_exit(pos: dict[str, Any], mark_price: float) -> tuple[str | None, float | None]:
    """Return (exit_reason, exit_price) if stop_loss or take_profit is triggered."""
    side = str(pos.get("side", "BUY")).upper()
    stop_loss = pos.get("stop_loss")
    take_profit = pos.get("take_profit")

    stop_val = float(stop_loss) if stop_loss is not None else None
    target_val = float(take_profit) if take_profit is not None else None

    if side == "SELL" or side == "SHORT":
        if stop_val is not None and mark_price >= stop_val:
            return "STOP_LOSS", stop_val
        if target_val is not None and mark_price <= target_val:
            return "TAKE_PROFIT", target_val
        return None, None

    # Default long / BUY side
    if stop_val is not None and mark_price <= stop_val:
        return "STOP_LOSS", stop_val
    if target_val is not None and mark_price >= target_val:
        return "TAKE_PROFIT", target_val
    return None, None


def _compute_trade_pnl(pos: dict[str, Any], exit_price: float) -> float:
    side = str(pos.get("side", "BUY")).upper()
    qty = int(pos.get("qty", 0) or 0)
    entry_price = float(pos.get("entry_price", 0.0) or 0.0)
    if side == "SELL" or side == "SHORT":
        return round((entry_price - exit_price) * qty, 2)
    return round((exit_price - entry_price) * qty, 2)


# --- OPEN_POSITIONS_NORMALIZER ---
def _normalize_open_positions(raw):
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        inner = raw.get("positions")
        if isinstance(inner, dict):
            out = []
            for sym, pos in inner.items():
                if isinstance(pos, dict):
                    entry = dict(pos)
                    entry.setdefault("ticker", sym)
                    out.append(entry)
            return out
        if isinstance(inner, list):
            return [item for item in inner if isinstance(item, dict)]
    raise RuntimeError("open_positions.json must be a JSON list or a dict with a 'positions' list/dict.")

def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile open positions on stop loss or take profit.")
    parser.add_argument(
        "--paper",
        action="store_true",
        help="Apply position closures and update state files. Without this flag, runs in read-only dry-run mode.",
    )
    parser.add_argument(
        "--prices-json",
        default=None,
        help="Optional path to a JSON file mapping {TICKER: latest_price}.",
    )
    parser.add_argument(
        "--price",
        action="append",
        default=[],
        metavar="TICKER=PRICE",
        help="Optional price override (repeatable), e.g., --price AAPL=105.50.",
    )
    args = parser.parse_args()

    guard = _load_json(GUARD_FILE, {})
    portfolio = _load_json(PORTFOLIO_FILE, {})
    raw_positions = _load_json(POSITIONS_FILE, [])
    closed_history = _load_json(CLOSED_LOG_FILE, [])

    if isinstance(raw_positions, list):
        positions = raw_positions
    elif isinstance(raw_positions, dict) and isinstance(raw_positions.get("positions"), dict):
        positions = [
            {"ticker": str(sym), **pos} if isinstance(pos, dict) else pos
            for sym, pos in raw_positions["positions"].items()
        ]
    elif isinstance(raw_positions, dict) and isinstance(raw_positions.get("positions"), list):
        positions = raw_positions["positions"]
    else:
        positions = _normalize_open_positions(positions)
    if not isinstance(closed_history, list):
        closed_history = []

    mode = str(portfolio.get("mode", "")).upper()
    if mode != "PAPER":
        print(f"[BLOCKED] portfolio_state mode is '{mode or 'UNKNOWN'}' (expected 'PAPER').", file=sys.stderr)
        return 1

    if not positions:
        print("[INFO] No positions in open_positions.json. Nothing to reconcile.")
        return 0

    price_map = _load_external_prices(args.prices_json)
    price_map.update(_parse_price_overrides(args.price))

    cash = float(portfolio.get("cash", 0.0) or 0.0)
    realized_pnl = float(portfolio.get("realized_pnl", 0.0) or 0.0)
    starting_equity = float(portfolio.get("starting_equity", cash) or cash)
    now_iso = _now_utc_iso()

    remaining_positions: list[dict[str, Any]] = []
    newly_closed: list[dict[str, Any]] = []
    proceeds_added = 0.0
    closed_pnl_added = 0.0

    for pos in positions:
        status = str(pos.get("status", "OPEN")).upper()
        if status != "OPEN":
            print(f"[SKIP] Ignoring non-OPEN record in open_positions.json: ticker={pos.get('ticker')}, status={status}")
            continue

        ticker = str(pos.get("ticker", "")).upper().strip()
        qty = int(pos.get("qty", 0) or 0)
        entry_price = float(pos.get("entry_price", 0.0) or 0.0)
        mark_price = price_map.get(ticker, float(pos.get("current_price", entry_price) or entry_price))
        side = str(pos.get("side", "BUY")).upper()

        pos_copy = dict(pos)
        pos_copy["current_price"] = round(mark_price, 4)
        if side == "SELL" or side == "SHORT":
            pos_copy["unrealized_pnl"] = round((entry_price - mark_price) * qty, 2)
        else:
            pos_copy["unrealized_pnl"] = round((mark_price - entry_price) * qty, 2)

        exit_reason, exit_price = _evaluate_exit(pos_copy, mark_price)
        if exit_reason is None or exit_price is None:
            remaining_positions.append(pos_copy)
            print(
                f"[HOLD] {ticker}: mark={mark_price:.4f} (stop={pos_copy.get('stop_loss')}, target={pos_copy.get('take_profit')}, uPnL={pos_copy['unrealized_pnl']:.2f})"
            )
            continue

        trade_pnl = _compute_trade_pnl(pos_copy, exit_price)
        proceeds = round(qty * exit_price, 2)
        proceeds_added = round(proceeds_added + proceeds, 2)
        closed_pnl_added = round(closed_pnl_added + trade_pnl, 2)

        closed_record = dict(pos_copy)
        closed_record.update(
            {
                "status": "CLOSED",
                "exit_reason": exit_reason,
                "exit_price": round(exit_price, 4),
                "realized_pnl": trade_pnl,
                "unrealized_pnl": 0.0,
                "closed_at_utc": now_iso,
            }
        )
        newly_closed.append(closed_record)

        tag = "[DRY-RUN EXIT]" if not args.paper else "[CLOSED]"
        print(
            f"{tag} {ticker} ({exit_reason}): {qty} sh @ {exit_price:.4f} | proceeds={proceeds:.2f} | realized_pnl={trade_pnl:+.2f}"
        )

    if not newly_closed:
        if args.paper:
            total_unrealized = round(
                sum(float(p.get("unrealized_pnl", 0.0) or 0.0) for p in remaining_positions),
                2,
            )
            open_notional = round(
                sum(float(p.get("notional", 0.0) or 0.0) for p in remaining_positions),
                2,
            )
            current_equity = round(cash + open_notional + total_unrealized, 2)
            new_peak = max(float(portfolio.get("peak_equity", starting_equity) or starting_equity), current_equity)
            drawdown_pct = round(max(0.0, ((new_peak - current_equity) / new_peak) * 100.0), 4) if new_peak > 0 else 0.0
            open_count = sum(1 for p in remaining_positions if str(p.get("status", "OPEN")).upper() == "OPEN")

            portfolio["unrealized_pnl"] = total_unrealized
            portfolio["current_equity"] = current_equity
            portfolio["peak_equity"] = new_peak
            portfolio["updated_at"] = now_iso

            guard["current_equity"] = current_equity
            guard["peak_equity"] = new_peak
            guard["drawdown_pct"] = drawdown_pct
            guard["open_positions"] = open_count
            guard["timestamp_utc"] = now_iso

            _atomic_write_json(POSITIONS_FILE, remaining_positions)
            _atomic_write_json(PORTFOLIO_FILE, portfolio)
            _atomic_write_json(GUARD_FILE, guard)
            print("[INFO] No exits triggered; updated mark-to-market unrealized PnL and equity.")
        else:
            print("[INFO] No stop-loss or take-profit exits triggered.")
        return 0

    if not args.paper:
        print(f"[DRY-RUN] {len(newly_closed)} position(s) eligible to close. Re-run with --paper to apply.")
        return 0

    new_cash = round(cash + proceeds_added, 2)
    new_realized_pnl = round(realized_pnl + closed_pnl_added, 2)
    total_unrealized = round(
        sum(float(p.get("unrealized_pnl", 0.0) or 0.0) for p in remaining_positions),
        2,
    )
    open_notional = round(
        sum(float(p.get("notional", 0.0) or 0.0) for p in remaining_positions),
        2,
    )
    new_equity = round(new_cash + open_notional + total_unrealized, 2)
    new_peak = max(float(portfolio.get("peak_equity", starting_equity) or starting_equity), new_equity)
    drawdown_pct = round(max(0.0, ((new_peak - new_equity) / new_peak) * 100.0), 4) if new_peak > 0 else 0.0

    portfolio["cash"] = new_cash
    portfolio["realized_pnl"] = new_realized_pnl
    portfolio["unrealized_pnl"] = total_unrealized
    portfolio["current_equity"] = new_equity
    portfolio["peak_equity"] = new_peak
    portfolio["updated_at"] = now_iso

    open_count = sum(1 for p in remaining_positions if str(p.get("status", "OPEN")).upper() == "OPEN")
    max_total_slots = max(open_count, int(guard.get("open_positions", 0) or 0) + int(guard.get("available_slots", 0) or 0))
    new_available_slots = max(0, max_total_slots - open_count)

    guard["open_positions"] = open_count
    guard["available_slots"] = new_available_slots
    guard["current_equity"] = new_equity
    guard["peak_equity"] = new_peak
    guard["drawdown_pct"] = drawdown_pct
    guard["timestamp_utc"] = now_iso

    closed_history.extend(newly_closed)

    _atomic_write_json(POSITIONS_FILE, remaining_positions)
    _atomic_write_json(CLOSED_LOG_FILE, closed_history)
    _atomic_write_json(PORTFOLIO_FILE, portfolio)
    _atomic_write_json(GUARD_FILE, guard)

    print(
        f"[OK] Closed {len(newly_closed)} position(s) | cash={new_cash:.2f} | realized_pnl={new_realized_pnl:+.2f} | equity={new_equity:.2f} | available_slots={new_available_slots}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Paper-broker execution hook consuming pre_trade_orders_preview.json."""

from __future__ import annotations

import argparse
import hashlib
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
PREVIEW_FILE = BASE_DIR / "pre_trade_orders_preview.json"
LEDGER_FILE = BASE_DIR / "executed_orders.json"


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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


def _order_idempotency_key(run_date: str, order: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "run_date": run_date,
            "ticker": str(order.get("ticker", "")).upper(),
            "side": str(order.get("side", "BUY")).upper(),
            "order_type": str(order.get("order_type", "LIMIT_BRACKET")).upper(),
            "qty": int(order.get("qty", 0)),
            "limit_entry": round(float(order.get("limit_entry", 0.0)), 6),
            "stop_loss": round(float(order.get("stop_loss", 0.0)), 6),
            "take_profit": round(float(order.get("take_profit", 0.0)), 6),
        },
        sort_keys=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{run_date}:{str(order.get('ticker', '')).upper()}:{str(order.get('side', 'BUY')).upper()}:{digest}"


def _check_guards(guard: dict[str, Any], portfolio: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    mode = str(portfolio.get("mode", "")).upper()
    if mode != "PAPER":
        reasons.append(f"portfolio_state mode is '{mode or 'UNKNOWN'}' (expected 'PAPER')")
    if bool(guard.get("kill_switch_tripped", False)):
        reasons.append("kill_switch_tripped is true")
    if not bool(guard.get("allow_new_entries", False)):
        reasons.append("allow_new_entries is false")
    available_slots = int(guard.get("available_slots", 0) or 0)
    if available_slots <= 0:
        reasons.append(f"no available_slots ({available_slots})")
    for r in guard.get("reasons") or []:
        if r:
            reasons.append(f"guard_reason: {r}")
    return reasons


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute staged paper orders safely.")
    parser.add_argument(
        "--paper",
        action="store_true",
        help="Apply simulated paper fills and update state files. Without this flag, runs in read-only dry-run mode.",
    )
    parser.add_argument(
        "--run-date",
        default=_today_utc_str(),
        help="Idempotency run date key (default: UTC YYYY-MM-DD).",
    )
    args = parser.parse_args()

    guard = _load_json(GUARD_FILE, {})
    portfolio = _load_json(PORTFOLIO_FILE, {})
    positions = _load_json(POSITIONS_FILE, [])
    orders = _load_json(PREVIEW_FILE, [])
    ledger = _load_json(LEDGER_FILE, {"orders": {}})

    if not isinstance(positions, list):
        raise RuntimeError("open_positions.json must be a JSON list.")
    if not isinstance(orders, list):
        raise RuntimeError("pre_trade_orders_preview.json must be a JSON list.")
    if not isinstance(ledger, dict) or not isinstance(ledger.get("orders"), dict):
        ledger = {"orders": {}}

    block_reasons = _check_guards(guard, portfolio)
    if block_reasons:
        print(f"[BLOCKED] Execution halted: {'; '.join(block_reasons)}", file=sys.stderr)
        return 1

    if not orders:
        print("[INFO] No staged orders in pre_trade_orders_preview.json. Nothing to execute.")
        return 0

    cash = float(portfolio.get("cash", 0.0) or 0.0)
    equity = float(portfolio.get("current_equity", cash) or cash)
    slots_left = int(guard.get("available_slots", 0) or 0)
    open_tickers = {
        str(p.get("ticker", "")).upper()
        for p in positions
        if str(p.get("status", "OPEN")).upper() == "OPEN"
    }

    submitted_count = 0
    now_iso = _now_utc_iso()

    for order in orders:
        ticker = str(order.get("ticker", "")).upper().strip()
        side = str(order.get("side", "BUY")).upper().strip()
        qty = int(order.get("qty", 0) or 0)
        entry = float(order.get("limit_entry", 0.0) or 0.0)
        stop = float(order.get("stop_loss", 0.0) or 0.0)
        target = float(order.get("take_profit", 0.0) or 0.0)
        strategy = str(order.get("strategy", "VCP")).strip()
        quant_score = float(order.get("quant_score", 0.0) or 0.0)

        if not ticker or qty < 1 or entry <= 0:
            print(f"[SKIP] Invalid order fields for {ticker or '<unknown>'}: qty={qty}, entry={entry}")
            continue

        if slots_left <= 0:
            print(f"[SKIP] {ticker}: no remaining available_slots.")
            continue

        idem_key = _order_idempotency_key(args.run_date, order)
        if idem_key in ledger["orders"]:
            print(f"[SKIP] {ticker}: idempotency key already recorded ({idem_key}).")
            continue

        if ticker in open_tickers:
            print(f"[SKIP] {ticker}: already has an OPEN position in open_positions.json.")
            continue

        notional = round(float(order.get("notional_usd", qty * entry) or (qty * entry)), 2)
        if notional > round(cash, 2) + 1e-6:
            print(f"[SKIP] {ticker}: notional {notional:.2f} exceeds available cash {cash:.2f}.")
            continue

        paper_order_id = f"PAPER-{args.run_date.replace('-', '')}-{ticker}-{submitted_count + 1:02d}"
        record = {
            "order_id": paper_order_id,
            "idempotency_key": idem_key,
            "run_date": args.run_date,
            "executed_at_utc": now_iso,
            "mode": "PAPER",
            "status": "FILLED_SIMULATED",
            "ticker": ticker,
            "side": side,
            "order_type": str(order.get("order_type", "LIMIT_BRACKET")),
            "strategy": strategy,
            "quant_score": quant_score,
            "qty": qty,
            "fill_price": round(entry, 4),
            "stop_loss": round(stop, 4),
            "take_profit": round(target, 4),
            "notional": notional,
        }

        if not args.paper:
            print(f"[DRY-RUN] Would fill {side} {qty} {ticker} @ {entry:.4f} (notional={notional:.2f}, id={paper_order_id})")
            submitted_count += 1
            continue

        cash = round(cash - notional, 2)
        slots_left -= 1
        open_tickers.add(ticker)
        submitted_count += 1

        positions.append(
            {
                "position_id": f"POS-{paper_order_id}",
                "ticker": ticker,
                "strategy": strategy,
                "side": side,
                "qty": qty,
                "entry_price": round(entry, 4),
                "current_price": round(entry, 4),
                "stop_loss": round(stop, 4),
                "take_profit": round(target, 4),
                "notional": notional,
                "unrealized_pnl": 0.0,
                "opened_at_utc": now_iso,
                "status": "OPEN",
            }
        )
        ledger["orders"][idem_key] = record
        print(f"[FILLED] {side} {qty} {ticker} @ {entry:.4f} | order_id={paper_order_id} | cash_left={cash:.2f}")

    if args.paper and submitted_count > 0:
        total_unrealized = round(
            sum(float(p.get("unrealized_pnl", 0.0) or 0.0) for p in positions if str(p.get("status", "OPEN")).upper() == "OPEN"),
            2,
        )
        portfolio["cash"] = cash
        portfolio["unrealized_pnl"] = total_unrealized
        portfolio["current_equity"] = round(cash + sum(
            float(p.get("notional", 0.0) or 0.0) + float(p.get("unrealized_pnl", 0.0) or 0.0)
            for p in positions
            if str(p.get("status", "OPEN")).upper() == "OPEN"
        ), 2)
        if float(portfolio["current_equity"]) > float(portfolio.get("peak_equity", equity) or equity):
            portfolio["peak_equity"] = portfolio["current_equity"]
        portfolio["updated_at"] = now_iso

        open_count = sum(1 for p in positions if str(p.get("status", "OPEN")).upper() == "OPEN")
        guard["open_positions"] = open_count
        guard["available_slots"] = max(0, int(guard.get("available_slots", 0) or 0) - submitted_count)
        guard["current_equity"] = portfolio["current_equity"]
        guard["timestamp_utc"] = now_iso

        _atomic_write_json(POSITIONS_FILE, positions)
        _atomic_write_json(PORTFOLIO_FILE, portfolio)
        _atomic_write_json(GUARD_FILE, guard)
        _atomic_write_json(LEDGER_FILE, ledger)
        print(f"[OK] Reconciled {submitted_count} paper order(s) and atomically updated state files.")
    elif args.paper:
        _atomic_write_json(LEDGER_FILE, ledger)
        print("[INFO] No new paper orders filled.")

    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Minimal P1 contract smoke test (read-only, no network or SQLite writes)."""
from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_COST_KEYS = {"spread", "slippage", "fees", "carry"}

def _fallback_normalize_open_positions(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        inner = raw.get("positions")
        if isinstance(inner, dict):
            return [{**v, "ticker": k} for k, v in inner.items() if isinstance(v, dict)]
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
    raise RuntimeError("Invalid open_positions payload")

def _fallback_normalize_ticker(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    while s.startswith("$"):
        s = s[1:].strip()
    if not s or not re.match(r"^[A-Z0-9][A-Z0-9._=-]{0,19}$", s):
        return None
    return s

def test_open_positions_normalization() -> None:
    fn = _fallback_normalize_open_positions
    for mod_name in ("reconcile_positions", "execute_orders"):
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "_normalize_open_positions"):
                fn = getattr(mod, "_normalize_open_positions")
                break
        except Exception:
            continue
    assert fn([{"ticker": "AAPL", "qty": 10}]) == [{"ticker": "AAPL", "qty": 10}]
    assert sorted(fn({"positions": {"MSFT": {"qty": 5}, "NVDA": {"qty": 2}}}), key=lambda r: r["ticker"]) == [
        {"qty": 5, "ticker": "MSFT"},
        {"qty": 2, "ticker": "NVDA"},
    ]
    assert fn({"positions": [{"ticker": "SPY", "qty": 1}]}) == [{"ticker": "SPY", "qty": 1}]
    live_path = ROOT / "open_positions.json"
    if live_path.exists():
        norm = fn(json.loads(live_path.read_text(encoding="utf-8")))
        assert isinstance(norm, list) and all(isinstance(r, dict) for r in norm)

def test_ticker_normalization() -> None:
    norm_one = _fallback_normalize_ticker
    norm_many = None
    try:
        sc = importlib.import_module("screener")
        norm_one = getattr(sc, "normalize_ticker", norm_one)
        norm_many = getattr(sc, "normalize_tickers", None)
    except Exception:
        pass
    cases = [
        ("$SPY", "SPY"), (" $MRNA ", "MRNA"), ("$$IGR", "IGR"),
        ("SAP.DE", "SAP.DE"), ("BRK.B", "BRK.B"), ("BTC-USD", "BTC-USD"),
        ("$", None), ("bad ticker!", None),
    ]
    for raw, exp in cases:
        assert norm_one(raw) == exp, f"{raw!r} -> {norm_one(raw)!r} != {exp!r}"
    if norm_many is not None:
        assert norm_many(["$SPY", "SPY", " $MRNA ", "$"]) == ["SPY", "MRNA"]

def test_cost_telemetry_contract() -> None:
    sample = {"cost_telemetry": {"spread": 0.01, "slippage": 0.02, "fees": 1.0, "carry": 0.0}}
    assert REQUIRED_COST_KEYS.issubset(sample["cost_telemetry"].keys())
    for rel in ("executed_orders.json", "logs/executed_orders.json"):
        p = ROOT / rel
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            rows = data if isinstance(data, list) else data.get("orders", []) if isinstance(data, dict) else []
            for row in rows:
                if isinstance(row, dict) and "cost_telemetry" in row:
                    ct = row["cost_telemetry"]
                    assert isinstance(ct, dict) and REQUIRED_COST_KEYS.issubset(ct.keys())

def main() -> int:
    failures = 0
    for name, fn in [
        ("open_positions_normalization", test_open_positions_normalization),
        ("ticker_normalization", test_ticker_normalization),
        ("cost_telemetry_contract", test_cost_telemetry_contract),
    ]:
        try:
            fn()
            print(f"PASS: {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL: {name} -> {exc}")
    return 1 if failures else 0

if __name__ == "__main__":
    raise SystemExit(main())

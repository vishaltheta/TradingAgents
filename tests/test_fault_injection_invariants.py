from __future__ import annotations

import json
import math
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path
import pytest


# --- Adapter helpers (swap for your real broker_router / OMS / PIT imports) ---

def _load_tca_policy(report_path: Path) -> dict:
    """Best-effort adapter around TCA report loading."""
    try:
        raw = report_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("TCA report must be a JSON object")
        return data
    except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError):
        return {
            "quarantined_strategies": ["__ALL__"],
            "sizing_multiplier": 0.0,
            "fail_closed": True,
        }


def _apply_quarantine(orders: list[dict], quarantined: list[str]) -> list[dict]:
    q_set = {str(x).strip() for x in quarantined}
    block_all = "__ALL__" in q_set
    out = []
    for o in orders:
        strat = str(o.get("strategy", "")).strip()
        if block_all or strat in q_set:
            out.append({**o, "shares": 0, "routed": False, "skip_reason": "quarantined"})
        else:
            out.append({**o, "routed": True})
    return out


def _assert_pit_invariant(bars: list[dict], as_of_date: date) -> None:
    for b in bars:
        bar_dt = date.fromisoformat(b["bar_date"])
        assert bar_dt <= as_of_date, (
            f"Lookahead leak: {b['symbol']} bar_date={bar_dt} > as_of_date={as_of_date}"
        )


def _round_multi_leg_notional(legs: list[dict], target_notional: Decimal) -> list[dict]:
    """Integer-share rounding with bounded drift per leg."""
    total_raw = Decimal("0")
    rounded = []
    for leg in legs:
        price = Decimal(str(leg["price"]))
        weight = Decimal(str(leg["weight"]))
        exact = (target_notional * weight) / price
        floor_q = max(0, int(exact.to_integral_value(rounding="ROUND_FLOOR")))
        total_raw += exact
        rounded.append({**leg, "shares": floor_q, "leg_notional": Decimal(floor_q) * price})
    assert sum(r["shares"] for r in rounded) <= int(total_raw) + len(legs)
    return rounded


def _reconcile_eur_usd_journal(
    db_path: Path, fx_eur_usd: Decimal, tol: Decimal = Decimal("0.02")
) -> Decimal:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT currency, amount FROM journal_entries").fetchall()
    finally:
        con.close()

    total_usd = Decimal("0")
    for ccy, amt in rows:
        d_amt = Decimal(str(amt))
        if ccy == "USD":
            total_usd += d_amt
        elif ccy == "EUR":
            total_usd += d_amt * fx_eur_usd
        else:
            raise ValueError(f"Unsupported currency: {ccy}")

    assert abs(total_usd) <= tol, f"FX journal imbalance: {total_usd} USD (tol={tol})"
    return total_usd


# --- Tests ---

@pytest.mark.parametrize("mode", ["missing", "truncated_json", "wrong_type"])
def test_tca_feedback_fault_injection_fails_closed(tmp_path: Path, mode: str) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    report = logs_dir / "tca_feedback_report.json"

    if mode == "truncated_json":
        report.write_text('{"quarantined_strategies": ["momentum"', encoding="utf-8")
    elif mode == "wrong_type":
        report.write_text("[1, 2, 3]", encoding="utf-8")

    policy = _load_tca_policy(report)
    assert policy.get("fail_closed") is True
    assert Decimal(str(policy.get("sizing_multiplier", 1))) == Decimal("0")
    assert "__ALL__" in policy.get("quarantined_strategies", [])


def test_quarantined_strategies_all_blocks_every_order() -> None:
    orders = [
        {"id": "1", "symbol": "AAPL", "strategy": "trend_v1", "shares": 100},
        {"id": "2", "symbol": "MSFT", "strategy": "mean_rev", "shares": 50},
    ]
    routed = _apply_quarantine(orders, ["__ALL__"])
    assert all(o["shares"] == 0 and o["routed"] is False for o in routed)


def test_pit_invariant_rejects_future_bars() -> None:
    as_of = date(2026, 12, 22)
    valid_bars = [
        {"symbol": "NVDA", "bar_date": "2026-12-22"},
        {"symbol": "NVDA", "bar_date": "2026-12-19"},
    ]
    _assert_pit_invariant(valid_bars, as_of)

    leaky_bars = valid_bars + [{"symbol": "NVDA", "bar_date": "2026-12-23"}]
    with pytest.raises(AssertionError, match="Lookahead leak"):
        _assert_pit_invariant(leaky_bars, as_of)


def test_multi_leg_rounding_preserves_integer_lots_and_bounds() -> None:
    legs = [
        {"symbol": "LEG_A", "price": "101.33", "weight": "0.60"},
        {"symbol": "LEG_B", "price": "47.80", "weight": "0.40"},
    ]
    out = _round_multi_leg_notional(legs, target_notional=Decimal("10000"))
    assert len(out) == 2
    assert all(isinstance(r["shares"], int) and r["shares"] >= 0 for r in out)
    assert all(not math.isnan(float(r["leg_notional"])) for r in out)


def test_eur_usd_journal_reconciliation(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE journal_entries (id INTEGER PRIMARY KEY, currency TEXT, amount TEXT)")
    con.executemany(
        "INSERT INTO journal_entries (currency, amount) VALUES (?, ?)",
        [
            ("EUR", "1000.00"),
            ("USD", "-1080.00"),
        ],
    )
    con.commit()
    con.close()

    residual = _reconcile_eur_usd_journal(db, fx_eur_usd=Decimal("1.08"), tol=Decimal("0.01"))
    assert residual == Decimal("0.00")

    con = sqlite3.connect(db)
    con.execute("INSERT INTO journal_entries (currency, amount) VALUES ('USD', '5.00')")
    con.commit()
    con.close()

    with pytest.raises(AssertionError, match="FX journal imbalance"):
        _reconcile_eur_usd_journal(db, fx_eur_usd=Decimal("1.08"), tol=Decimal("0.01"))

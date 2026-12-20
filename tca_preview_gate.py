from __future__ import annotations

import dataclasses
from typing import Any

from execution_microstructure import OrderContext, estimate_microstructure
from tca_journal_bridge import attach_entry_tca, attach_exit_tca


def _as_float(val: Any, default: float) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def build_order_context(candidate: dict[str, Any], fx_rate: float = 0.92) -> OrderContext:
    """Build OrderContext matching execution_microstructure.py's dataclass fields."""
    fields = {f.name for f in dataclasses.fields(OrderContext)} if dataclasses.is_dataclass(OrderContext) else set()
    side_val = str(candidate.get("side", "BUY")).upper()

    arrival_price = _as_float(
        candidate.get("arrival_price_usd")
        or candidate.get("entry_price")
        or candidate.get("price_usd")
        or candidate.get("price"),
        0.0,
    )
    stop_raw = candidate.get("stop_price_usd") if candidate.get("stop_price_usd") is not None else candidate.get("stop_loss")
    target_raw = candidate.get("target_price_usd") if candidate.get("target_price_usd") is not None else candidate.get("take_profit")

    aliases: dict[str, Any] = {
        "ticker": str(candidate.get("ticker") or candidate.get("symbol") or ""),
        "side": side_val,
        "arrival_price_usd": arrival_price,
        "stop_price_usd": _as_float(stop_raw, 0.0) if stop_raw not in (None, "") else None,
        "target_price_usd": _as_float(target_raw, 0.0) if target_raw not in (None, "") else None,
        "shares": _as_float(candidate.get("shares") or candidate.get("qty"), 0.0),
        "bar_volume": _as_float(candidate.get("bar_volume") or candidate.get("avg_volume") or candidate.get("volume"), 1_000_000.0),
        "daily_vol": _as_float(candidate.get("daily_vol") or candidate.get("volatility"), 0.03),
        "expected_edge_bps": _as_float(candidate.get("expected_edge_bps"), 150.0),
        "usd_to_eur": _as_float(candidate.get("usd_to_eur") or fx_rate, 0.92),
        "venue": str(candidate.get("venue") or "TRADE_REPUBLIC_EUR"),
        "is_otc_or_foreign": bool(candidate.get("is_otc_or_foreign", False)),
    }
    kwargs = {k: v for k, v in aliases.items() if not fields or k in fields}
    return OrderContext(**kwargs)


def evaluate_candidate_tca(
    candidate: dict[str, Any],
    fx_rate: float = 0.92,
    max_total_bps: float = 120.0,
) -> tuple[bool, OrderContext, Any]:
    ctx = build_order_context(candidate, fx_rate=fx_rate)
    breakdown = estimate_microstructure(ctx)

    decision = getattr(breakdown, "decision", None)
    if decision is not None:
        decision_name = getattr(decision, "name", str(decision)).upper()
        if any(tok in decision_name for tok in ("REJECT", "BLOCK", "SKIP", "NO_TRADE")):
            return False, ctx, breakdown
        if any(tok in decision_name for tok in ("ALLOW", "APPROVE", "PASS", "TRADE", "EXECUTE")):
            return True, ctx, breakdown

    total_bps = getattr(breakdown, "total_cost_bps", None)
    if total_bps is not None:
        return _as_float(total_bps, max_total_bps + 1.0) <= max_total_bps, ctx, breakdown

    return True, ctx, breakdown


def persist_entry_tca(row: dict[str, Any], ctx: OrderContext) -> dict[str, Any]:
    return attach_entry_tca(row, ctx)


def persist_exit_tca(row: dict[str, Any], exit_price_usd: float) -> dict[str, Any]:
    return attach_exit_tca(row, float(exit_price_usd))

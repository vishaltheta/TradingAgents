from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ExecutionConfig:
    collar_bps: float = 25.0          # max price collar from reference/mid price
    spread_slice_threshold_bps: float = 20.0
    slices_for_wide_spread: int = 3
    default_slices: int = 1
    broker_hint: str = "ibkr_or_alpaca"


def plan_order_execution(
    order: dict[str, Any],
    cfg: ExecutionConfig | None = None,
) -> dict[str, Any]:
    """
    Broker-agnostic execution planner for graduating past ENABLE_PAPER_EXEC=0.
    Replaces naive market orders with collared limit orders or TWAP/time-sliced legs.
    """
    if cfg is None:
        cfg = ExecutionConfig()
    ticker = str(order.get("ticker", "")).upper()
    side = str(order.get("side", "BUY")).upper()
    shares = float(order.get("shares", 0.0) or 0.0)
    ref_price = float(order.get("ref_price") or order.get("entry_price") or 0.0)
    spread_bps = float(order.get("spread_bps", 0.0) or 0.0)

    if ref_price <= 0 or shares <= 0:
        return {"ticker": ticker, "status": "INVALID", "legs": []}

    collar = ref_price * (cfg.collar_bps / 10000.0)
    if side in ("BUY", "LONG"):
        limit_price = round(ref_price + collar, 4)
        tif = "DAY"
    else:
        limit_price = round(max(0.01, ref_price - collar), 4)
        tif = "DAY"

    slices = (
        cfg.slices_for_wide_spread
        if spread_bps >= cfg.spread_slice_threshold_bps
        else cfg.default_slices
    )
    base_qty = int(shares // slices)
    remainder = int(round(shares - base_qty * slices))

    legs = []
    for i in range(slices):
        qty = base_qty + (remainder if i == slices - 1 else 0)
        if qty <= 0:
            continue
        legs.append(
            {
                "leg": i + 1,
                "order_type": "COLLARED_LIMIT",
                "side": side,
                "shares": qty,
                "limit_price": limit_price,
                "time_in_force": tif,
                "cadence_seconds": 0 if slices == 1 else i * 60,
            }
        )

    return {
        "ticker": ticker,
        "broker_target": cfg.broker_hint,
        "style": "TIME_SLICED_COLLARED_LIMIT" if len(legs) > 1 else "COLLARED_LIMIT",
        "ref_price": ref_price,
        "spread_bps": spread_bps,
        "legs": legs,
    }

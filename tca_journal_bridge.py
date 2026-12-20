from __future__ import annotations

from dataclasses import asdict
from typing import Any

from execution_microstructure import OrderContext, estimate_microstructure


def build_tca_record(ctx: OrderContext) -> dict[str, Any]:
    breakdown = estimate_microstructure(ctx)
    payload = asdict(breakdown)
    payload["arrival_price_usd"] = ctx.arrival_price_usd
    payload["fx_rate"] = ctx.usd_to_eur
    payload["venue"] = ctx.venue
    return payload


def attach_entry_tca(row: dict[str, Any], ctx: OrderContext) -> dict[str, Any]:
    tca = row.setdefault("tca", {})
    if isinstance(tca, dict):
        tca["entry"] = build_tca_record(ctx)
    return row


def attach_exit_tca(row: dict[str, Any], exit_price_usd: float) -> dict[str, Any]:
    tca = row.setdefault("tca", {})
    if not isinstance(tca, dict):
        return row
    entry = tca.get("entry") or {}
    ref_px = float(entry.get("estimated_fill_price_usd") or entry.get("arrival_price_usd") or 0.0)
    side = str(row.get("side", "BUY")).upper()
    slip_bps = None
    if ref_px > 0 and exit_price_usd > 0:
        signed_move = (exit_price_usd - ref_px) / ref_px
        if side == "SELL":
            signed_move = -signed_move
        slip_bps = round(signed_move * 10_000.0, 2)
    tca["exit"] = {
        "exit_price_usd": exit_price_usd,
        "realized_slippage_bps": slip_bps,
    }
    return row

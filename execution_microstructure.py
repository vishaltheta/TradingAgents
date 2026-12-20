from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Literal

Side = Literal["BUY", "SELL"]
RouteDecision = Literal["ALLOW", "SHADOW_ONLY", "REJECT"]


@dataclass(frozen=True)
class OrderContext:
    ticker: str
    side: Side
    arrival_price_usd: float
    stop_price_usd: float | None
    target_price_usd: float | None
    shares: float
    bar_volume: float
    daily_vol: float          # e.g. ATR / price or std of daily returns
    expected_edge_bps: float  # model's pre-cost expected move in bps
    usd_to_eur: float = 0.92
    venue: str = "TRADE_REPUBLIC_EUR"
    is_otc_or_foreign: bool = False


@dataclass(frozen=True)
class TcaBreakdown:
    spread_bps: float
    adverse_selection_bps: float
    impact_bps: float
    fx_fee_bps: float
    total_cost_bps: float
    estimated_fill_price_usd: float
    fill_probability: float
    fillable_shares: float
    stop_distance_bps: float | None
    edge_to_cost_ratio: float
    decision: RouteDecision
    reasons: list[str]


def estimate_microstructure(ctx: OrderContext) -> TcaBreakdown:
    reasons: list[str] = []
    px = max(ctx.arrival_price_usd, 1e-6)
    vol_bar = max(ctx.bar_volume, 1.0)
    participation = min(1.0, max(0.0, ctx.shares / vol_bar))

    # 1. Spread proxy (wider for OTC/foreign or low-priced tickers)
    base_spread_bps = 35.0 if ctx.is_otc_or_foreign else 8.0
    if px < 5.0:
        base_spread_bps += 25.0
    elif px < 15.0:
        base_spread_bps += 10.0

    # 2. Adverse-selection model (permanent/toxic-fill haircut)
    sigma_bps = max(ctx.daily_vol, 0.0) * 10_000.0
    adverse_selection_bps = 0.35 * base_spread_bps + 0.25 * sigma_bps * math.sqrt(participation)

    # 3. Square-root impact proxy + venue/FX routing drag
    impact_bps = 0.50 * sigma_bps * (participation ** 0.5)
    if ctx.venue.upper() == "TRADE_REPUBLIC_EUR":
        fx_fee_bps = 45.0 if ctx.is_otc_or_foreign else 15.0
    else:
        fx_fee_bps = 5.0

    total_cost_bps = base_spread_bps + adverse_selection_bps + impact_bps + fx_fee_bps

    # 4. Queue / fill simulation (participation cap + adverse-fill slippage)
    max_participation = 0.02 if ctx.is_otc_or_foreign else 0.05
    fillable_shares = min(ctx.shares, vol_bar * max_participation)
    fill_probability = max(0.15, min(0.99, fillable_shares / max(ctx.shares, 1e-6)))

    sign = 1.0 if ctx.side == "BUY" else -1.0
    slip_frac = (0.5 * base_spread_bps + adverse_selection_bps + impact_bps) / 10_000.0
    est_fill_usd = px * (1.0 + sign * slip_frac)

    # 5. Stop-fragility & net-edge gates
    stop_bps: float | None = None
    if ctx.stop_price_usd is not None and ctx.stop_price_usd > 0:
        stop_bps = abs(px - ctx.stop_price_usd) / px * 10_000.0
        if stop_bps < max(75.0, 1.25 * (base_spread_bps + adverse_selection_bps)):
            reasons.append(f"stop_too_tight ({stop_bps:.0f} bps vs friction)")

    if ctx.is_otc_or_foreign and ctx.venue.upper() == "TRADE_REPUBLIC_EUR":
        reasons.append("otc_foreign_on_retail_eur_rail")

    if participation > max_participation:
        reasons.append(f"participation_cap ({participation:.1%} > {max_participation:.1%})")

    edge_to_cost = ctx.expected_edge_bps / max(total_cost_bps, 1.0)
    if edge_to_cost < 1.5:
        reasons.append(f"low_edge_to_cost ({edge_to_cost:.2f}x)")

    if edge_to_cost < 1.0 or (stop_bps is not None and stop_bps < 50.0):
        decision: RouteDecision = "REJECT"
    elif reasons:
        decision = "SHADOW_ONLY"
    else:
        decision = "ALLOW"

    return TcaBreakdown(
        spread_bps=round(base_spread_bps, 2),
        adverse_selection_bps=round(adverse_selection_bps, 2),
        impact_bps=round(impact_bps, 2),
        fx_fee_bps=round(fx_fee_bps, 2),
        total_cost_bps=round(total_cost_bps, 2),
        estimated_fill_price_usd=round(est_fill_usd, 4),
        fill_probability=round(fill_probability, 3),
        fillable_shares=round(fillable_shares, 2),
        stop_distance_bps=round(stop_bps, 1) if stop_bps is not None else None,
        edge_to_cost_ratio=round(edge_to_cost, 2),
        decision=decision,
        reasons=reasons,
    )

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RoutingDecision:
    allowed: bool
    route_mode: str          # "ALLOW" | "PASSIVE_ONLY" | "THROTTLED" | "VETO"
    size_mult: float         # 0.0 .. 1.0
    reasons: tuple[str, ...]


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def load_routing_policy(path: str | Path = "config/routing_guards.json") -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {"version": 1, "on_missing_telemetry": "veto"}
    return json.loads(p.read_text(encoding="utf-8"))


def evaluate_routing_guards(
    *,
    hypothesis_id: str,
    spread_bps: float | None,
    vol_bps: float | None,
    policy: dict[str, Any],
) -> RoutingDecision:
    overrides = (policy.get("hypothesis_overrides") or {}).get(hypothesis_id) or {}
    if overrides.get("force_veto"):
        return RoutingDecision(False, "VETO", 0.0, (str(overrides.get("reason") or "hypothesis_veto"),))

    on_missing = str(policy.get("on_missing_telemetry") or "veto").lower()
    reasons: list[str] = []
    size_mult = 1.0
    route_mode = "ALLOW"

    spread_cfg = policy.get("spread_bps") or {}
    spread_veto = float(spread_cfg.get("veto_above", 20.0))
    spread_passive = float(spread_cfg.get("passive_only_above", 8.0))

    if not _is_finite_number(spread_bps) or float(spread_bps) < 0:
        if on_missing == "veto":
            return RoutingDecision(False, "VETO", 0.0, ("missing_or_invalid_spread_bps",))
        reasons.append("missing_spread_bps_soft")
    else:
        s = float(spread_bps)
        if s > spread_veto:
            return RoutingDecision(False, "VETO", 0.0, (f"spread_veto:{s:.2f}>{spread_veto:.2f}",))
        if s > spread_passive:
            route_mode = "PASSIVE_ONLY"
            reasons.append(f"spread_passive_only:{s:.2f}>{spread_passive:.2f}")

    vol_cfg = policy.get("volatility_bps") or {}
    vol_veto = float(vol_cfg.get("veto_above", 250.0))
    vol_throttle = float(vol_cfg.get("throttle_above", 120.0))
    min_mult = float(vol_cfg.get("min_size_mult", 0.25))

    if not _is_finite_number(vol_bps) or float(vol_bps) < 0:
        if on_missing == "veto":
            return RoutingDecision(False, "VETO", 0.0, ("missing_or_invalid_vol_bps",))
        reasons.append("missing_vol_bps_soft")
    else:
        v = float(vol_bps)
        if v > vol_veto:
            return RoutingDecision(False, "VETO", 0.0, (f"vol_veto:{v:.2f}>{vol_veto:.2f}",))
        if v > vol_throttle:
            span = max(vol_veto - vol_throttle, 1e-9)
            frac = min(max((v - vol_throttle) / span, 0.0), 1.0)
            size_mult = max(min_mult, 1.0 - frac * (1.0 - min_mult))
            if route_mode == "ALLOW":
                route_mode = "THROTTLED"
            reasons.append(f"vol_throttle:{v:.2f}>{vol_throttle:.2f}->mult={size_mult:.2f}")

    return RoutingDecision(True, route_mode, size_mult, tuple(reasons))

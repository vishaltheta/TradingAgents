from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from risk.routing_guards import RoutingDecision, evaluate_routing_guards, load_routing_policy


def apply_routing_guard_to_sleeve(
    *,
    hypothesis_id: str,
    base_allocation_pct: float,
    spread_bps: float | None,
    vol_bps: float | None,
    policy_path: str | Path = "config/routing_guards.json",
) -> tuple[float, dict[str, Any]]:
    policy = load_routing_policy(policy_path)
    decision: RoutingDecision = evaluate_routing_guards(
        hypothesis_id=hypothesis_id,
        spread_bps=spread_bps,
        vol_bps=vol_bps,
        policy=policy,
    )

    guarded_allocation_pct = (
        round(base_allocation_pct * decision.size_mult, 6) if decision.allowed else 0.0
    )
    audit_record = {
        "allowed": decision.allowed,
        "route_mode": decision.route_mode,
        "size_mult": decision.size_mult,
        "reasons": list(decision.reasons),
        "telemetry_present": spread_bps is not None and vol_bps is not None,
        "base_allocation_pct": base_allocation_pct,
        "guarded_allocation_pct": guarded_allocation_pct,
    }
    return guarded_allocation_pct, audit_record


def build_ledger_guard_summary(guard_records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    canonical = json.dumps(guard_records, sort_keys=True, separators=(",", ":")).encode("utf-8")
    vetoed = sorted(k for k, v in guard_records.items() if not v["allowed"])
    modes = {k: v["route_mode"] for k, v in guard_records.items()}
    return {
        "routing_guard_digest": hashlib.sha256(canonical).hexdigest()[:16],
        "routing_guard_modes": modes,
        "routing_guard_vetoes": vetoed,
    }


def append_ledger_entry_raw(ledger_path: str | Path, entry: dict[str, Any]) -> None:
    """Append a single JSONL row without rewriting or re-sorting existing rows."""
    p = Path(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, separators=(",", ":"))
    with p.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")

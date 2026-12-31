#!/usr/bin/env python3
"""Evaluate shadow-mode promotion & demotion gates for LLM prompts and quant sleeves."""

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import time
import uuid

ROOT = pathlib.Path("/Users/vishalsharma/TradingAgents")


def atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path: pathlib.Path, default: dict, *, strict: bool = False) -> dict:
    if not path.exists():
        if strict:
            raise FileNotFoundError(f"missing required JSON input: {path}")
        return default
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        if strict:
            raise ValueError(f"corrupt JSON input in {path}: {exc}") from exc
        return default
    if not isinstance(obj, dict):
        if strict:
            raise ValueError(f"expected JSON object in {path}, got {type(obj).__name__}")
        return default
    return obj


def _parse_utc_ts(raw: object) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def check_freshness(payload: dict, label: str, max_age_hours: float | None, now_epoch: float) -> None:
    if max_age_hours is None or max_age_hours <= 0:
        return
    ts_raw = payload.get("generated_at_utc") or payload.get("ts_utc") or payload.get("updated_at_utc")
    parsed = _parse_utc_ts(ts_raw)
    if parsed is None:
        raise ValueError(f"{label} missing valid UTC timestamp for max_age_hours={max_age_hours}")
    age_hours = (now_epoch - parsed.timestamp()) / 3600.0
    if age_hours > max_age_hours:
        raise ValueError(f"{label} is stale ({age_hours:.1f}h old > {max_age_hours:.1f}h max)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--policy", default="risk/promotion_policy.json")
    parser.add_argument("--tca-report", default="logs/tca_feedback_report.json")
    parser.add_argument("--shadow-metrics", default="logs/shadow_sleeve_metrics.json")
    parser.add_argument("--out", default="logs/promotion_gates.json")
    parser.add_argument("--strict", action="store_true", help="Fail closed on missing/corrupt required inputs")
    parser.add_argument("--max-age-hours", type=float, default=None, help="Reject stale TCA/shadow inputs")
    parser.add_argument("--walk-forward-report", default="logs/walk_forward_report.json", help="Walk-forward OOS report JSON")
    args = parser.parse_args()

    root = pathlib.Path(args.root)
    try:
        policy = load_json(root / args.policy, {}, strict=args.strict)
        tca = load_json(root / args.tca_report, {}, strict=args.strict)
        shadow = load_json(root / args.shadow_metrics, {"candidates": {}}, strict=args.strict)
        wf_path = root / args.walk_forward_report
        wf = load_json(wf_path, {}, strict=args.strict) if wf_path.exists() else {}
        if args.strict and not policy:
            raise ValueError(f"empty promotion policy: {root / args.policy}")
        if args.strict and not isinstance(shadow.get("candidates"), dict):
            raise ValueError(f"shadow metrics missing candidates map: {root / args.shadow_metrics}")
        now_epoch = time.time()
        check_freshness(tca, "tca_report", args.max_age_hours, now_epoch)
        check_freshness(shadow, "shadow_metrics", args.max_age_hours, now_epoch)
        wf_hyps = wf.get("hypotheses") if isinstance(wf, dict) else None
        if isinstance(wf.get("passed_oos_gate"), bool):
            wf_oos_passed = wf["passed_oos_gate"]
        elif isinstance((wf.get("walk_forward") or {}), dict) and isinstance((wf.get("walk_forward") or {}).get("passed_oos_gate"), bool):
            wf_oos_passed = (wf.get("walk_forward") or {})["passed_oos_gate"]
        elif isinstance(wf_hyps, list) and wf_hyps:
            wf_oos_passed = any(bool((h or {}).get("promoted")) for h in wf_hyps)
        else:
            wf_oos_passed = False
    except Exception as exc:
        print(f"ERROR: fail-closed gate check failed: {exc}", file=sys.stderr)
        return 2
    prior = load_json(root / args.out, {}, strict=False)

    gate = policy.get("shadow_gate", {})
    tiers = policy.get("cap_tiers", [])
    tier_order = [t["tier"] for t in tiers] or ["SHADOW_ONLY", "CANARY_1", "CANARY_2", "STANDARD"]
    tier_cap = {t["tier"]: float(t["max_allocation_pct"]) for t in tiers}

    quarantined_hyps = set(tca.get("quarantined_hypothesis_ids") or [])
    hypotheses = tca.get("hypotheses") or {}

    now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    prior_candidates = prior.get("candidates") or {}
    candidates_in = shadow.get("candidates") or {}

    results = {}
    for name, metrics in sorted(candidates_in.items()):
        prev = prior_candidates.get(name) or {}
        prev_tier = prev.get("approved_tier", tier_order[0])
        prev_idx = tier_order.index(prev_tier) if prev_tier in tier_order else 0

        linked_hyps = metrics.get("hypothesis_ids") or []
        hit_quarantine = sorted(h for h in linked_hyps if h in quarantined_hyps)
        max_linked_slip = max(
            [float((hypotheses.get(h) or {}).get("rolling_slippage_bps", 0.0)) for h in linked_hyps] + [0.0]
        )
        min_mae_samples = int(gate.get("min_mae_samples", 5))
        mae_values = []
        for h in linked_hyps:
            h_row = hypotheses.get(h) or {}
            mae_val = h_row.get("mae_bps")
            if mae_val is None:
                continue
            n_fills = int(h_row.get("n_fills", 0) or 0)
            is_quarantined = bool(h_row.get("quarantined", False))
            if is_quarantined or n_fills >= min_mae_samples:
                mae_values.append(float(mae_val))
        min_linked_mae = min(mae_values + [0.0])

        failures = []
        if int(metrics.get("shadow_runs", 0)) < int(gate.get("min_shadow_runs", 10)):
            failures.append("min_shadow_runs")
        if int(metrics.get("shadow_fills", 0)) < int(gate.get("min_shadow_fills", 25)):
            failures.append("min_shadow_fills")
        if float(metrics.get("attribution_coverage", 0.0)) < float(gate.get("min_attribution_coverage", 0.9)):
            failures.append("attribution_coverage")
        if int(metrics.get("json_schema_errors", 0)) > int(gate.get("max_json_schema_errors", 0)):
            failures.append("json_schema_errors")
        if float(metrics.get("latency_p95_ms", 1e9)) > float(gate.get("max_latency_p95_ms", 8000)):
            failures.append("latency_p95_ms")
        if gate.get("require_zero_quarantined_hypotheses", True) and hit_quarantine:
            failures.append("quarantined_hypothesis")
        if max_linked_slip > float(gate.get("max_mean_slippage_bps", 25.0)):
            failures.append("slippage_bps")
        if abs(min_linked_mae) > float(gate.get("max_abs_mae_bps", 150.0)):
            failures.append("mae_bps")
        if gate.get("require_walk_forward_oos_gate", True) and not wf_oos_passed:
            failures.append("walk_forward_oos_gate")

        prompt_hash = str(metrics.get("prompt_hash") or "").strip()
        prev_prompt_hash = str(prev.get("prompt_hash") or "").strip()
        prev_approved_tier = prev.get("approved_tier")

        prompt_hash_changed = bool(
            prev_approved_tier
            and prev_prompt_hash
            and prompt_hash
            and prev_prompt_hash != "unpinned"
            and prompt_hash != prev_prompt_hash
        )
        if prompt_hash_changed:
            failures.append("prompt_hash_changed")

        days_in_tier = float(metrics.get("days_in_current_tier", 0.0))
        required_days = float(tiers[min(prev_idx + 1, len(tiers) - 1)].get("min_days_in_prior_tier", 0)) if tiers else 0.0

        if hit_quarantine and policy.get("demotion", {}).get("quarantined_hypothesis_forces_tier") in tier_order:
            next_idx = tier_order.index(policy["demotion"]["quarantined_hypothesis_forces_tier"])
            decision = "DEMOTED_QUARANTINE"
        elif prompt_hash_changed:
            if policy.get("demotion", {}).get("prompt_change_steps_down", False) and prev_idx > 0:
                next_idx = max(0, prev_idx - 1)
                decision = "DEMOTED_PROMPT_CHANGE"
            else:
                next_idx = prev_idx
                decision = "HOLD_PROMPT_HASH_CHANGED"
        elif failures:
            # Step down on severe slippage/schema failures, otherwise hold current tier
            severe = {"quarantined_hypothesis", "json_schema_errors", "slippage_bps"} & set(failures)
            if severe and prev_idx > 0:
                step = int(policy.get("demotion", {}).get("slippage_breach_steps_down", 1))
                next_idx = max(0, prev_idx - step)
                decision = "DEMOTED_BREACH"
            else:
                next_idx = prev_idx
                decision = "HOLD_SHADOW_GATE"
        elif prev_idx + 1 < len(tier_order) and days_in_tier >= required_days:
            next_idx = prev_idx + 1
            decision = "PROMOTED"
        else:
            next_idx = prev_idx
            decision = "HOLD_SOAK_PERIOD"

        next_tier = tier_order[next_idx]
        results[name] = {
            "model_tag": metrics.get("model_tag", policy.get("model_tag", "llama3.2:latest")),
            "prompt_hash": metrics.get("prompt_hash"),
            "previous_tier": prev_tier,
            "approved_tier": next_tier,
            "max_allocation_pct": tier_cap.get(next_tier, 0.0),
            "decision": decision,
            "failures": failures,
            "prompt_hash_changed": prompt_hash_changed,
            "previous_prompt_hash": prev_prompt_hash or None,
            "quarantined_hypotheses": hit_quarantine,
            "evaluated_at_utc": now_utc,
        }

    out_payload = {
        "updated_at_utc": now_utc,
        "policy_version": policy.get("version", 1),
        "candidates": results,
    }
    atomic_write_json(root / args.out, out_payload)
    print(f"Wrote {root / args.out}: candidates={len(results)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

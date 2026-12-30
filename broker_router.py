from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
from typing import Any

from execution_policy import ExecutionConfig, plan_order_execution


def load_quarantine_state(
    report_path: str | Path = "logs/tca_feedback_report.json",
    fail_closed_if_missing: bool = True,
) -> tuple[set[str], dict[str, float]]:
    path = Path(report_path)
    if not path.exists():
        if fail_closed_if_missing:
            return {"__ALL__"}, {}
        return set(), {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        if fail_closed_if_missing:
            return {"__ALL__"}, {}
        return set(), {}

    quarantined = {
        str(s)
        for s in (
            list(doc.get("quarantined_strategies") or [])
            + list(doc.get("quarantined_hypothesis_ids") or [])
        )
    }
    multipliers: dict[str, float] = {}
    for section_key in ("hypotheses", "strategies"):
        section = doc.get(section_key) or {}
        if isinstance(section, dict):
            for key, meta in section.items():
                if isinstance(meta, dict) and "sizing_multiplier" in meta:
                    with contextlib.suppress(TypeError, ValueError):
                        multipliers.setdefault(str(key), float(meta["sizing_multiplier"]))
    return quarantined, multipliers


def route_approved_orders(
    orders: list[dict[str, Any]],
    tca_report_path: str | Path = "logs/tca_feedback_report.json",
    exec_cfg: ExecutionConfig | None = None,
    fail_closed_if_missing_tca: bool = True,
) -> dict[str, Any]:
    if exec_cfg is None:
        exec_cfg = ExecutionConfig()
    quarantined, multipliers = load_quarantine_state(
        tca_report_path,
        fail_closed_if_missing=fail_closed_if_missing_tca,
    )
    paper_exec_enabled = os.getenv("ENABLE_PAPER_EXEC", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    skipped: list[dict[str, Any]] = []
    routed: list[dict[str, Any]] = []

    for order in orders:
        hypothesis_id = str(order.get("hypothesis_id") or "").strip()
        strategy = str(order.get("strategy") or order.get("setup") or "default")
        lookup_key = hypothesis_id or strategy
        ticker = str(order.get("ticker", "")).upper()

        matched_keys = {k for k in (hypothesis_id, strategy) if k and k in quarantined}
        if "__ALL__" in quarantined or matched_keys:
            skipped.append(
                {
                    "ticker": ticker,
                    "strategy": strategy,
                    "hypothesis_id": hypothesis_id or None,
                    "reason": "tca_report_missing_or_corrupt"
                    if "__ALL__" in quarantined
                    else "quarantined_strategy",
                }
            )
            continue

        mult = multipliers.get(hypothesis_id, multipliers.get(strategy, 1.0))
        if mult <= 0.0:
            skipped.append(
                {"ticker": ticker, "strategy": strategy, "reason": "sizing_multiplier_zero"}
            )
            continue

        adjusted = dict(order)
        raw_shares = float(order.get("shares", 0.0) or 0.0)
        adjusted["shares"] = max(0, int(raw_shares * mult))
        if adjusted["shares"] <= 0:
            skipped.append(
                {"ticker": ticker, "strategy": strategy, "reason": "adjusted_shares_zero"}
            )
            continue

        plan = plan_order_execution(adjusted, cfg=exec_cfg)
        routed.append(
            {
                "ticker": ticker,
                "strategy": strategy,
                "hypothesis_id": hypothesis_id or None,
                "lookup_key": lookup_key,
                "sizing_multiplier": mult,
                "broker_target": exec_cfg.broker_hint,
                "execution_mode": "BROKER_STAGED" if paper_exec_enabled else "DRY_RUN_BLOCKED",
                "plan": plan,
            }
        )

    return {
        "enable_paper_exec": paper_exec_enabled,
        "quarantined_strategies": sorted(quarantined),
        "routed_count": len(routed),
        "skipped_count": len(skipped),
        "routed": routed,
        "skipped": skipped,
    }


def evaluate_and_route(
    candidates: list[dict[str, Any]],
    portfolio_equity_usd: float,
    daily_pnl_pct: float,
    weekly_pnl_pct: float,
    regime_posture: str = "RISK_ON",
    journal_path: str | Path = "trade_journal.json",
    tca_report_path: str | Path = "logs/tca_feedback_report.json",
    out_plan_path: str | Path = "logs/broker_routing_plan.json",
    exec_cfg: ExecutionConfig | None = None,
    fail_closed_if_missing_tca: bool = True,
) -> dict[str, Any]:
    if exec_cfg is None:
        exec_cfg = ExecutionConfig()
    import risk_gate

    decision = risk_gate.evaluate_orders(
        candidates=candidates,
        portfolio_equity_usd=portfolio_equity_usd,
        daily_pnl_pct=daily_pnl_pct,
        weekly_pnl_pct=weekly_pnl_pct,
        regime_posture=regime_posture,
        journal_path=journal_path,
    )
    routing = route_approved_orders(
        orders=decision.approved,
        tca_report_path=tca_report_path,
        exec_cfg=exec_cfg,
        fail_closed_if_missing_tca=fail_closed_if_missing_tca,
    )
    payload = {
        "circuit_breaker_tripped": decision.circuit_breaker_tripped,
        "risk_reasons": list(decision.reasons),
        "risk_approved_count": len(decision.approved),
        "risk_rejected_count": len(decision.rejected),
        "routing": routing,
    }
    out = Path(out_plan_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Route risk-gate approved orders after TCA quarantine filter"
    )
    parser.add_argument(
        "--orders-json", required=True, help="JSON list of approved orders or {'orders': [...]}"
    )
    parser.add_argument("--tca-report", default="logs/tca_feedback_report.json")
    parser.add_argument("--broker", default="ibkr", choices=["ibkr", "alpaca", "ibkr_or_alpaca"])
    parser.add_argument("--collar-bps", type=float, default=25.0)
    parser.add_argument("--allow-missing-tca", action="store_true")
    parser.add_argument("--out-json", default="logs/broker_routing_plan.json")
    args = parser.parse_args()

    raw = json.loads(Path(args.orders_json).read_text(encoding="utf-8"))
    orders = raw.get("orders", raw) if isinstance(raw, dict) else raw
    if not isinstance(orders, list):
        orders = []

    result = route_approved_orders(
        orders=orders,
        tca_report_path=args.tca_report,
        exec_cfg=ExecutionConfig(collar_bps=args.collar_bps, broker_hint=args.broker),
        fail_closed_if_missing_tca=not args.allow_missing_tca,
    )

    out = Path(args.out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(
        f"BROKER_ROUTER mode={result['enable_paper_exec']} "
        f"routed={result['routed_count']} skipped={result['skipped_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

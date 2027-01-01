from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RiskLimits:
    max_daily_drawdown_pct: float = 2.5
    max_weekly_drawdown_pct: float = 6.0
    max_gross_exposure_pct: float = 100.0
    max_single_position_pct: float = 15.0
    max_spread_bps: float = 50.0
    max_realized_vol_pct: float = 85.0
    max_open_positions: int = 8
    halt_on_risk_off_new_entries: bool = True


@dataclass
class RiskDecision:
    approved: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def circuit_breaker_tripped(self) -> bool:
        return any(r.startswith("CIRCUIT_BREAKER:") for r in self.reasons)


def _load_journal_state(journal_path: Path) -> dict[str, Any]:
    if not journal_path.exists():
        return {"trades": [], "meta": {}}
    data = json.loads(journal_path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {"trades": data, "meta": {}}
    return data if isinstance(data, dict) else {"trades": [], "meta": {}}


def evaluate_orders(
    candidates: list[dict[str, Any]],
    portfolio_equity_usd: float,
    daily_pnl_pct: float,
    weekly_pnl_pct: float,
    regime_posture: str = "RISK_ON",
    journal_path: str | Path = "trade_journal.json",
    limits: RiskLimits | None = None,
) -> RiskDecision:
    if limits is None:
        limits = RiskLimits()
    decision = RiskDecision()
    state = _load_journal_state(Path(journal_path))
    trades = state.get("trades") or []

    open_trades = [t for t in trades if t.get("status") == "OPEN_PAPER"]
    open_tickers = {str(t.get("ticker", "")).upper() for t in open_trades}
    open_notional = sum(
        float(t.get("notional_usd") or (float(t.get("shares", 0) or 0) * float(t.get("entry_price", 0) or 0)))
        for t in open_trades
    )

    if portfolio_equity_usd <= 0:
        decision.reasons.append("CIRCUIT_BREAKER:invalid_equity")
        decision.rejected = [dict(c, reject_reason="invalid_equity") for c in candidates]
        return decision

    if daily_pnl_pct <= -abs(limits.max_daily_drawdown_pct):
        decision.reasons.append(f"CIRCUIT_BREAKER:daily_dd={daily_pnl_pct:.2f}%")
    if weekly_pnl_pct <= -abs(limits.max_weekly_drawdown_pct):
        decision.reasons.append(f"CIRCUIT_BREAKER:weekly_dd={weekly_pnl_pct:.2f}%")

    if decision.circuit_breaker_tripped:
        decision.rejected = [
            dict(c, reject_reason=";".join(decision.reasons)) for c in candidates
        ]
        return decision

    if limits.halt_on_risk_off_new_entries and str(regime_posture).upper() == "RISK_OFF":
        decision.reasons.append("GATE:regime_risk_off")
        decision.rejected = [
            dict(c, reject_reason="regime_risk_off") for c in candidates
        ]
        return decision

    running_notional = open_notional
    running_open_count = len(open_trades)

    for cand in candidates:
        ticker = str(cand.get("ticker", "")).upper()
        notional = float(cand.get("notional_usd", 0.0) or 0.0)
        spread_bps = float(cand.get("spread_bps", 0.0) or 0.0)
        vol_pct = float(cand.get("realized_vol_pct", 0.0) or 0.0)

        reasons: list[str] = []
        if not ticker or notional <= 0:
            reasons.append("invalid_order")
        if ticker in open_tickers:
            reasons.append("duplicate_open_position")
        if running_open_count >= limits.max_open_positions:
            reasons.append("max_open_positions")

        pos_pct = (notional / portfolio_equity_usd) * 100.0
        gross_pct = ((running_notional + notional) / portfolio_equity_usd) * 100.0
        if pos_pct > limits.max_single_position_pct:
            reasons.append(f"single_pos_pct={pos_pct:.1f}>{limits.max_single_position_pct}")
        if gross_pct > limits.max_gross_exposure_pct:
            reasons.append(f"gross_pct={gross_pct:.1f}>{limits.max_gross_exposure_pct}")
        if spread_bps > limits.max_spread_bps:
            reasons.append(f"spread_bps={spread_bps:.1f}>{limits.max_spread_bps}")
        if vol_pct > limits.max_realized_vol_pct:
            reasons.append(f"vol_pct={vol_pct:.1f}>{limits.max_realized_vol_pct}")

        if reasons:
            decision.rejected.append(dict(cand, reject_reason=",".join(reasons)))
        else:
            decision.approved.append(cand)
            open_tickers.add(ticker)
            running_notional += notional
            running_open_count += 1

    return decision


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Standalone pre-trade risk gate")
    parser.add_argument("--candidates-json", required=True, help="Path to JSON list of candidate orders")
    parser.add_argument("--equity", type=float, required=True)
    parser.add_argument("--daily-pnl-pct", type=float, default=0.0)
    parser.add_argument("--weekly-pnl-pct", type=float, default=0.0)
    parser.add_argument("--regime", default="RISK_ON")
    parser.add_argument("--journal", default="trade_journal.json")
    parser.add_argument("--out-json", default="logs/risk_gate_decision.json")
    args = parser.parse_args()

    candidates = json.loads(Path(args.candidates_json).read_text(encoding="utf-8"))
    decision = evaluate_orders(
        candidates=candidates,
        portfolio_equity_usd=args.equity,
        daily_pnl_pct=args.daily_pnl_pct,
        weekly_pnl_pct=args.weekly_pnl_pct,
        regime_posture=args.regime,
        journal_path=args.journal,
    )
    payload = {
        "circuit_breaker_tripped": decision.circuit_breaker_tripped,
        "reasons": decision.reasons,
        "approved": decision.approved,
        "rejected": decision.rejected,
    }
    out = Path(args.out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(
        f"RISK_GATE approved={len(decision.approved)} rejected={len(decision.rejected)} "
        f"breaker={decision.circuit_breaker_tripped} reasons={decision.reasons}"
    )
    return 2 if decision.circuit_breaker_tripped else 0


if __name__ == "__main__":
    raise SystemExit(main())

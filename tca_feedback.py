from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class QuarantineThresholds:
    min_trades: int = 5
    max_slippage_to_edge_ratio: float = 0.60
    max_mean_shortfall_bps: float = 35.0
    quarantine_on_negative_net_expectancy: bool = True


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None


def _extract_trade_shortfall(trade: dict[str, Any]) -> dict[str, Any]:
    strategy = str(trade.get("strategy") or trade.get("setup") or trade.get("signal_type") or "default")
    side = str(trade.get("side") or "LONG").upper()
    sign = -1.0 if side in ("SHORT", "SELL") else 1.0

    entry_price = _safe_float(trade.get("entry_price"))
    exit_price = _safe_float(trade.get("exit_price"))
    decision_price = (
        _safe_float(trade.get("decision_price"))
        or _safe_float(trade.get("signal_price"))
        or entry_price
    )
    shares = _safe_float(trade.get("shares")) or 0.0
    notional = _safe_float(trade.get("notional_usd"))
    if notional is None and entry_price is not None:
        notional = abs(shares * entry_price)

    tca = trade.get("tca") if isinstance(trade.get("tca"), dict) else {}
    entry_tca = tca.get("entry") if isinstance(tca.get("entry"), dict) else {}
    exit_tca = tca.get("exit") if isinstance(tca.get("exit"), dict) else {}

    # Explicit TCA fields if present, else derive from decision vs entry/exit prices
    spread_bps = _safe_float(entry_tca.get("spread_bps")) or _safe_float(tca.get("spread_bps")) or 0.0
    impact_bps = (
        _safe_float(entry_tca.get("slippage_bps"))
        or _safe_float(entry_tca.get("impact_bps"))
        or _safe_float(tca.get("slippage_bps"))
    )
    if impact_bps is None and decision_price and entry_price and decision_price > 0:
        impact_bps = sign * ((entry_price - decision_price) / decision_price) * 10000.0
    impact_bps = impact_bps or 0.0

    timing_bps = _safe_float(tca.get("timing_bps")) or 0.0

    gross_pnl_usd = _safe_float(trade.get("gross_pnl_usd"))
    net_pnl_usd = _safe_float(trade.get("pnl_usd"))
    if gross_pnl_usd is None and entry_price and exit_price and shares:
        gross_pnl_usd = sign * (exit_price - entry_price) * shares

    fees_usd = (_safe_float(entry_tca.get("fees_usd")) or 0.0) + (_safe_float(exit_tca.get("fees_usd")) or 0.0)
    if net_pnl_usd is None and gross_pnl_usd is not None:
        net_pnl_usd = gross_pnl_usd - fees_usd

    slippage_usd = _safe_float(tca.get("slippage_cost_usd"))
    if slippage_usd is None and notional:
        slippage_usd = (abs(impact_bps) + abs(spread_bps) * 0.5) / 10000.0 * notional

    shortfall_bps = (
        _safe_float(tca.get("implementation_shortfall_bps"))
        or (abs(spread_bps) + abs(impact_bps) + abs(timing_bps))
    )

    return {
        "ticker": trade.get("ticker"),
        "strategy": strategy,
        "status": trade.get("status"),
        "notional_usd": notional or 0.0,
        "gross_pnl_usd": gross_pnl_usd or 0.0,
        "net_pnl_usd": net_pnl_usd or 0.0,
        "slippage_usd": slippage_usd or 0.0,
        "spread_bps": spread_bps,
        "impact_bps": impact_bps,
        "timing_bps": timing_bps,
        "shortfall_bps": shortfall_bps,
    }


def analyze_journal(
    journal_path: str | Path = "trade_journal.json",
    thresholds: QuarantineThresholds = QuarantineThresholds(),
) -> dict[str, Any]:
    raw = json.loads(Path(journal_path).read_text(encoding="utf-8"))
    trades = raw.get("trades") if isinstance(raw, dict) else raw
    if not isinstance(trades, list):
        trades = []

    closed = [t for t in trades if t.get("status") == "CLOSED_PAPER"]
    rows = [_extract_trade_shortfall(t) for t in closed]

    by_strategy: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_strategy.setdefault(row["strategy"], []).append(row)

    strategies: dict[str, Any] = {}
    quarantined: list[str] = []

    for strat, items in sorted(by_strategy.items()):
        n = len(items)
        gross_sum = sum(x["gross_pnl_usd"] for x in items)
        net_sum = sum(x["net_pnl_usd"] for x in items)
        slip_sum = sum(x["slippage_usd"] for x in items)
        mean_shortfall_bps = sum(x["shortfall_bps"] for x in items) / n
        mean_impact_bps = sum(x["impact_bps"] for x in items) / n
        mean_spread_bps = sum(x["spread_bps"] for x in items) / n

        edge_denominator = max(abs(gross_sum), 1e-9)
        slip_to_edge = slip_sum / edge_denominator if gross_sum > 0 else float("inf")

        reasons: list[str] = []
        if n >= thresholds.min_trades:
            if thresholds.quarantine_on_negative_net_expectancy and net_sum < 0:
                reasons.append(f"negative_net_pnl={net_sum:.2f}")
            if slip_to_edge > thresholds.max_slippage_to_edge_ratio:
                reasons.append(f"slip_to_edge={slip_to_edge:.2f}>{thresholds.max_slippage_to_edge_ratio}")
            if mean_shortfall_bps > thresholds.max_mean_shortfall_bps:
                reasons.append(f"shortfall_bps={mean_shortfall_bps:.1f}>{thresholds.max_mean_shortfall_bps}")

        is_quarantined = len(reasons) > 0
        if is_quarantined:
            quarantined.append(strat)

        # Suggest adaptive sizing multiplier (floor at 0.25x when not quarantined, 0.0x when quarantined)
        if is_quarantined:
            sizing_multiplier = 0.0
        elif mean_shortfall_bps > thresholds.max_mean_shortfall_bps * 0.75:
            sizing_multiplier = 0.5
        else:
            sizing_multiplier = 1.0

        strategies[strat] = {
            "closed_trades": n,
            "gross_pnl_usd": round(gross_sum, 2),
            "net_pnl_usd": round(net_sum, 2),
            "slippage_cost_usd": round(slip_sum, 2),
            "mean_spread_bps": round(mean_spread_bps, 2),
            "mean_impact_bps": round(mean_impact_bps, 2),
            "mean_shortfall_bps": round(mean_shortfall_bps, 2),
            "slippage_to_edge_ratio": None if slip_to_edge == float("inf") else round(slip_to_edge, 3),
            "sizing_multiplier": sizing_multiplier,
            "quarantined": is_quarantined,
            "reasons": reasons,
        }

    return {
        "closed_trades_analyzed": len(closed),
        "quarantined_strategies": quarantined,
        "strategies": strategies,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze TCA implementation shortfall and strategy quarantine")
    parser.add_argument("--journal", default="trade_journal.json")
    parser.add_argument("--min-trades", type=int, default=5)
    parser.add_argument("--max-shortfall-bps", type=float, default=35.0)
    parser.add_argument("--out-json", default="logs/tca_feedback_report.json")
    args = parser.parse_args()

    report = analyze_journal(
        journal_path=args.journal,
        thresholds=QuarantineThresholds(
            min_trades=args.min_trades,
            max_mean_shortfall_bps=args.max_shortfall_bps,
        ),
    )
    out = Path(args.out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"TCA_FEEDBACK closed={report['closed_trades_analyzed']} "
        f"quarantined={report['quarantined_strategies']}"
    )
    for strat, stats in report["strategies"].items():
        print(
            f"  - {strat}: n={stats['closed_trades']} gross={stats['gross_pnl_usd']} "
            f"net={stats['net_pnl_usd']} shortfall_bps={stats['mean_shortfall_bps']} "
            f"mult={stats['sizing_multiplier']} quarantined={stats['quarantined']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

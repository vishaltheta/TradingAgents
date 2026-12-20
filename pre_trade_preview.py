from __future__ import annotations
from tca_preview_gate import build_order_context, evaluate_candidate_tca, persist_entry_tca, persist_exit_tca

import json
import math
import os
from pathlib import Path
import re
import sys


GUARD_FILE = Path("live_guard_status.json")
STATE_FILE = Path("portfolio_state.json")
REC_FILE = Path("buy_recommendations.md")
PREVIEW_JSON_FILE = Path("pre_trade_orders_preview.json")

# Micro-capital sizing parameters (read-only dry run; never submits orders)
RISK_PER_TRADE_PCT = 0.50       # 0.50% account risk per position
MAX_POSITION_NOTIONAL_PCT = 15.0  # Cap single position at 15% of equity
MIN_QUANT_SCORE = float(os.getenv("MIN_QUANT_SCORE", "78.0"))


def parse_report_risk_caps(text: str, eq: float) -> dict:
    posture = "RISK_OFF" if re.search(r"\bRISK_OFF\b", text, re.IGNORECASE) else "RISK_ON"
    m_scale = re.search(r"Exposure Scaling[^0-9]*([0-9]+(?:\.[0-9]+)?)\s*%", text, re.IGNORECASE)
    exposure_scaling = (
        float(m_scale.group(1)) / 100.0
        if m_scale
        else (0.5 if posture == "RISK_OFF" else 1.0)
    )

    def _extract_amount(label: str):
        m = re.search(rf"{label}[^0-9]*([0-9,]+(?:\.[0-9]+)?)", text, re.IGNORECASE)
        return float(m.group(1).replace(",", "")) if m else None

    max_risk = _extract_amount("Max Risk Per Trade")
    max_outlay = _extract_amount("Max Outlay Per Trade")

    return {
        'posture': posture,
        'exposure_scaling': exposure_scaling,
        'raw_max_outlay': max_outlay,
        'raw_max_risk': max_risk,
        'effective_max_outlay': max_outlay * exposure_scaling if max_outlay is not None else eq * 0.10 * exposure_scaling,
        'effective_max_risk': max_risk * exposure_scaling if max_risk is not None else None,
    }

def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Failed parsing {path}: {exc}") from exc


def _extract_float(text: str, patterns: list[str]) -> float | None:
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


def _parse_recommendations(md_text: str) -> list[dict]:
    """Parses markdown tables or sectioned trade blocks from buy_recommendations.md."""
    candidates: list[dict] = []

    # 1. Try Markdown pipe-table rows first
    lines = [ln.strip() for ln in md_text.splitlines() if ln.strip()]
    table_rows = [ln for ln in lines if ln.startswith("|") and ln.endswith("|")]
    if len(table_rows) >= 3:
        headers = [h.strip().lower() for h in table_rows[0].strip("|").split("|")]
        for row_ln in table_rows[2:]:
            cells = [c.strip() for c in row_ln.strip("|").split("|")]
            if len(cells) != len(headers):
                continue
            row = dict(zip(headers, cells, strict=True))
            ticker = re.sub(r"[^A-Z0-9.\-]", "", (row.get("ticker") or row.get("symbol") or "").upper())
            if not ticker:
                continue
            entry = _extract_float(
                row.get("entry") or row.get("entry_price") or row.get("price") or "",
                [r"([0-9]+(?:\.[0-9]+)?)"],
            )
            stop = _extract_float(
                row.get("stop") or row.get("stop_loss") or row.get("stop_price") or "",
                [r"([0-9]+(?:\.[0-9]+)?)"],
            )
            target = _extract_float(
                row.get("target") or row.get("take_profit") or row.get("target_price") or "",
                [r"([0-9]+(?:\.[0-9]+)?)"],
            )
            score = _extract_float(
                row.get("quant_score") or row.get("score") or "",
                [r"([0-9]+(?:\.[0-9]+)?)"],
            )
            strategy = (row.get("strategy") or row.get("setup") or row.get("mode") or "VCP").strip()
            if entry and stop and entry > stop > 0:
                candidates.append(
                    {
                        "ticker": ticker,
                        "strategy": strategy,
                        "quant_score": score if score is not None else 0.0,
                        "entry": entry,
                        "stop": stop,
                        "target": target if (target and target > entry) else round(entry + 2.0 * (entry - stop), 4),
                    }
                )
        if candidates:
            return candidates

    # 2. Fallback: parse heading/bullet blocks (e.g., "## AAPL" or "- **AAPL**")
    blocks = re.split(r"(?=^#{2,3}\s+[A-Z0-9.\-]+|^\*\s+\*\*[A-Z0-9.\-]+\*\*)", md_text, flags=re.MULTILINE)
    for blk in blocks:
        m_tkr = re.search(r"(?:^#{2,3}\s+|\*\*)([A-Z]{1,6}(?:\.[A-Z])?)(?:\*\*|\b)", blk.strip())
        if not m_tkr:
            continue
        ticker = m_tkr.group(1).upper()
        entry = _extract_float(blk, [r"entry[^0-9\n]*\$?([0-9]+(?:\.[0-9]+)?)", r"buy[^0-9\n]*\$?([0-9]+(?:\.[0-9]+)?)"])
        stop = _extract_float(blk, [r"stop[^0-9\n]*\$?([0-9]+(?:\.[0-9]+)?)"])
        target = _extract_float(blk, [r"target[^0-9\n]*\$?([0-9]+(?:\.[0-9]+)?)", r"tp[^0-9\n]*\$?([0-9]+(?:\.[0-9]+)?)"])
        score = _extract_float(
            blk,
            [r"(?:quant\s*/\s*alpha\s+score|quant[_\s]*score|alpha[_\s]*score|score)\s*\**\s*:\s*\**\s*([0-9]+(?:\.[0-9]+)?)"],
        )
        m_strat = re.search(r"(?:strategy|setup|mode)\s*[:\-]\s*([A-Za-z0-9_]+)", blk, flags=re.IGNORECASE)
        strategy = m_strat.group(1).upper() if m_strat else "VCP"
        if entry and stop and entry > stop > 0:
            candidates.append(
                {
                    "ticker": ticker,
                    "strategy": strategy,
                    "quant_score": score if score is not None else 0.0,
                    "entry": entry,
                    "stop": stop,
                    "target": target if (target and target > entry) else round(entry + 2.0 * (entry - stop), 4),
                }
            )

    return candidates


def _apply_tca_gate(candidates: list[dict], fx_rate: float = 0.92, max_total_bps: float = 120.0) -> list[dict]:
    gated: list[dict] = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        eligible, _ctx, breakdown = evaluate_candidate_tca(cand, fx_rate=fx_rate, max_total_bps=max_total_bps)
        decision = getattr(breakdown, "decision", None)
        decision_name = getattr(decision, "name", str(decision)) if decision is not None else ("ALLOW" if eligible else "BLOCK")
        total_bps = getattr(breakdown, "total_cost_bps", None) if not isinstance(breakdown, dict) else breakdown.get("total_cost_bps")
        enriched = dict(cand)
        enriched["tca_eligible"] = bool(eligible)
        enriched["tca_decision"] = decision_name
        enriched["tca_total_cost_bps"] = total_bps
        enriched["execution_status"] = "ELIGIBLE" if eligible else "BLOCKED_TCA"
        gated.append(enriched)
    return gated

def main() -> int:
    guard = _load_json(GUARD_FILE, {})
    if not guard:
        print(f"[BLOCKED] {GUARD_FILE} missing or empty. Run live_kill_switch.py first.", file=sys.stderr)
        _fx_rate = float(globals().get('USD_TO_EUR', 0.92) or 0.92)
        for _key in ('candidates', 'orders', 'preview_orders', 'recommendations'):
            if isinstance(locals().get(_key), list):
                locals()[_key][:] = _apply_tca_gate(locals()[_key], fx_rate=_fx_rate)
        return 1

    if guard.get("kill_switch_tripped", True) or not guard.get("allow_new_entries", False):
        reasons = ", ".join(guard.get("reasons", [])) or "guard halted"
        print(f"[BLOCKED] Kill switch active ({reasons}). Zero orders staged.", file=sys.stderr)
        return 1

    slots = int(guard.get("available_slots", 0) or 0)
    if slots <= 0:
        print("[INFO] 0 available position slots; no orders to preview.")
        return 0

    state = _load_json(STATE_FILE, {})
    equity = float(
        guard.get("current_equity")
        or state.get("current_equity")
        or state.get("equity")
        or state.get("cash")
        or 10000.0
    )
    available_cash = float(state.get("available_cash") or state.get("cash") or equity)

    # Step down risk 0.5x if drawdown >= 3.0%
    dd_pct = float(guard.get("drawdown_pct", 0.0) or 0.0)
    risk_scale = 0.5 if dd_pct >= 3.0 else 1.0
    effective_risk_pct = RISK_PER_TRADE_PCT * risk_scale

    if not REC_FILE.exists():
        print(f"[WARN] {REC_FILE} not found. Run run_pipeline.py first.")
        return 1

    candidates = _parse_recommendations(REC_FILE.read_text(encoding="utf-8"))
    if not candidates:
        print(f"[INFO] No actionable setups parsed from {REC_FILE}.")
        PREVIEW_JSON_FILE.write_text("[]\n", encoding="utf-8")
        return 0

    staged_orders: list[dict] = []
    remaining_cash = available_cash

    for cand in candidates:
        if len(staged_orders) >= slots:
            break
        if cand["quant_score"] > 0 and cand["quant_score"] < MIN_QUANT_SCORE:
            print(f"[SKIP] {cand['ticker']}: quant_score {cand['quant_score']:.2f} < {MIN_QUANT_SCORE}")
            continue

        entry = cand["entry"]
        stop = cand["stop"]
        target = cand["target"]
        risk_per_share = entry - stop
        if risk_per_share <= 0:
            continue

        _report_md = REC_FILE.read_text(encoding="utf-8", errors="replace") if REC_FILE.exists() else ""
        _caps = parse_report_risk_caps(_report_md, equity)
        dollar_risk_budget = equity * (effective_risk_pct / 100.0)
        _unscaled_risk = _caps.get("raw_max_risk") if _caps.get("raw_max_risk") is not None else _caps["effective_max_risk"]
        if _unscaled_risk is not None:
            dollar_risk_budget = min(dollar_risk_budget, _unscaled_risk)
        max_notional = min((_caps.get("raw_max_outlay") if _caps.get("raw_max_outlay") is not None else _caps["effective_max_outlay"]), equity * (MAX_POSITION_NOTIONAL_PCT / 100.0), remaining_cash)
        shares_by_risk = math.floor(dollar_risk_budget / risk_per_share)
        shares_by_cap = math.floor(max_notional / entry) if entry > 0 else 0
        shares = max(0, min(shares_by_risk, shares_by_cap))
        if shares < 1:
            print(f"[SKIP] {cand['ticker']}: capped to 0 shares under {_caps['posture']} notional limit ({max_notional:.2f})")
            continue

        notional = round(shares * entry, 2)
        dollar_risk = round(shares * risk_per_share, 2)
        rr_ratio = round((target - entry) / risk_per_share, 2)
        remaining_cash = round(remaining_cash - notional, 2)

        staged_orders.append(
            {
                "mode": "DRY_RUN_PREVIEW_ONLY",
                "ticker": cand["ticker"],
                "strategy": cand["strategy"],
                "quant_score": cand["quant_score"],
                "side": "BUY",
                "order_type": "LIMIT_BRACKET",
                "qty": shares,
                "limit_entry": round(entry, 4),
                "stop_loss": round(stop, 4),
                "take_profit": round(target, 4),
                "notional_usd": notional,
                "dollar_risk_usd": dollar_risk,
                "risk_pct_equity": round((dollar_risk / equity) * 100.0, 3),
                "reward_to_risk": rr_ratio,
            }
        )

    PREVIEW_JSON_FILE.write_text(json.dumps(staged_orders, indent=2) + "\n", encoding="utf-8")

    print(
        f"=== Micro-Capital Pre-Trade Bracket Preview (DRY RUN) ===\n"
        f"Equity: ${equity:,.2f} | Available Cash: ${available_cash:,.2f} | "
        f"DD: {dd_pct:.2f}% (Risk Scale: {risk_scale:.2f}x -> {effective_risk_pct:.2f}%/trade) | "
        f"Open Slots: {slots}\n"
    )
    if not staged_orders:
        print("No orders passed micro-capital sizing and score filters.")
        return 0

    header = f"{'TICKER':<8} {'STRAT':<10} {'QTY':>5} {'ENTRY':>10} {'STOP':>10} {'TARGET':>10} {'NOTIONAL':>11} {'RISK $':>9} {'R:R':>6}"
    print(header)
    print("-" * len(header))
    for o in staged_orders:
        print(
            f"{o['ticker']:<8} {o['strategy']:<10} {o['qty']:>5d} "
            f"{o['limit_entry']:>10.2f} {o['stop_loss']:>10.2f} {o['take_profit']:>10.2f} "
            f"{o['notional_usd']:>11.2f} {o['dollar_risk_usd']:>9.2f} {o['reward_to_risk']:>6.2f}"
        )
    print(f"\nSaved dry-run bracket payload to {PREVIEW_JSON_FILE} (no broker orders submitted).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

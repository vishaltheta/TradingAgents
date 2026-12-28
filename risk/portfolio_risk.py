import json
import os
import math
import pathlib
import sys
import time
import uuid
from typing import Any



def write_json_atomic(path: pathlib.Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

def load_json_strict(path: pathlib.Path) -> tuple[Any, str | None]:
    if not path.exists():
        return None, f"MISSING:{path.name}"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:
        return None, f"CORRUPT:{path.name}:{exc}"


def extract_positions(raw: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw, dict) and isinstance(raw.get("positions"), dict):
        return {str(k).upper(): v for k, v in raw["positions"].items() if isinstance(v, dict)}
    if isinstance(raw, list):
        out = {}
        for item in raw:
            if isinstance(item, dict) and item.get("ticker"):
                out[str(item["ticker"]).upper()] = item
        return out
    return {}


def position_notional_eur(pos: dict[str, Any], fx_usd_to_eur: float) -> float:
    qty = float(pos.get("qty") if pos.get("qty") is not None else pos.get("shares") or 0.0)
    price = float(
        pos.get("current_price")
        if pos.get("current_price") is not None
        else pos.get("entry_price")
        or pos.get("price_ref")
        or 0.0
    )
    ccy = str(pos.get("currency") or "USD").upper()
    fx = 1.0 if ccy == "EUR" else fx_usd_to_eur
    signed_qty = qty if str(pos.get("side", "BUY")).upper() != "SELL" else -qty
    return signed_qty * price * fx


def evaluate_pre_trade(root: pathlib.Path, order: dict[str, Any], now_ts: float) -> dict[str, Any]:
    # TRADINGAGENTS_BAR_CONTRACT_CALL
    _bar_contract = _run_bar_contract_guard(
        order.get("bars") if isinstance(order, dict) else None,
        hypothesis_id=(order.get("hypothesis_id") or order.get("hypothesisId")) if isinstance(order, dict) else None,
    )
    reasons: list[str] = []
    warnings: list[str] = []

    policy, err = load_json_strict(root / "risk" / "policy.json")
    if err or not isinstance(policy, dict):
        return {"decision": "BLOCK", "phase": "PRE_TRADE", "reasons": [err or "INVALID_POLICY"], "warnings": []}

    guard, g_err = load_json_strict(root / "live_guard_status.json")
    if g_err or not isinstance(guard, dict):
        return {"decision": "BLOCK", "phase": "PRE_TRADE", "reasons": [g_err or "INVALID_GUARD"], "warnings": []}

    if guard.get("kill_switch_tripped") is True:
        reasons.append("KILL_SWITCH_TRIPPED")

    guard_ts = float(guard.get("updated_at_ts") or guard.get("ts") or 0.0)
    max_guard_age = float(policy.get("max_guard_age_s", 1800))
    if guard_ts <= 0 or (now_ts - guard_ts) > max_guard_age:
        reasons.append("STALE_GUARD_STATUS")

    dd_pct = float(guard.get("drawdown_pct") or 0.0)
    equity_eur = float(guard.get("portfolio_equity_eur") or policy.get("equity_eur") or 10000.0)
    fx_usd_to_eur = float(guard.get("fx_usd_to_eur") or policy.get("fx_usd_to_eur") or 0.92)

    if fx_usd_to_eur <= 0 or not math.isfinite(fx_usd_to_eur):
        return {"decision": "BLOCK", "phase": "PRE_TRADE", "reasons": ["INVALID_FX_RATE"], "warnings": []}

    mode = str(order.get("mode", "PAPER")).upper()
    if mode != "PAPER":
        reasons.append(f"NON_PAPER_MODE:{mode}")

    ticker = str(order.get("ticker", "")).upper()
    side = str(order.get("side", "BUY")).upper()
    shares = float(order.get("shares") or order.get("qty") or 0.0)
    price_ref = float(order.get("price_ref") or 0.0)
    limit_price = float(order.get("limit_price") or price_ref or 0.0)
    quote_ts = float(order.get("quote_ts") or 0.0)
    sector = str(order.get("sector") or "UNKNOWN").upper()
    currency = str(order.get("currency") or "USD").upper()
    beta = float(order.get("beta") if order.get("beta") is not None else 1.0)

    if not ticker or shares <= 0 or price_ref <= 0 or limit_price <= 0:
        reasons.append("INVALID_ORDER_FIELDS")

    max_quote_age = float(policy.get("max_quote_age_s", 900))
    if quote_ts <= 0 or (now_ts - quote_ts) > max_quote_age:
        reasons.append("STALE_QUOTE")

    limits = policy.get("limits", {})
    collar_bps = abs(limit_price - price_ref) / price_ref * 10000.0 if price_ref > 0 else 9999.0
    if collar_bps > float(limits.get("max_price_collar_bps", 250)):
        reasons.append(f"PRICE_COLLAR_BREACH:{collar_bps:.1f}bps")

    fx_rate = 1.0 if currency == "EUR" else fx_usd_to_eur
    order_notional_eur = shares * limit_price * fx_rate
    if order_notional_eur > float(limits.get("max_order_notional_eur", 2500.0)):
        reasons.append(f"MAX_ORDER_NOTIONAL_EUR:{order_notional_eur:.2f}")

    # Drawdown throttle
    multiplier = 1.0
    block_buys = False
    for tier in sorted([t for t in policy.get("drawdown_throttles", []) if isinstance(t, dict)], key=lambda x: float(x.get("min_dd_pct", 0.0))):
        if dd_pct >= float(tier.get("min_dd_pct", 0.0)):
            multiplier = float(tier.get("sizing_multiplier", 1.0))
            block_buys = bool(tier.get("block_new_buys", False))
    if side == "BUY" and block_buys:
        reasons.append(f"DRAWDOWN_BUY_FREEZE:{dd_pct:.2%}")

    pos_raw, p_err = load_json_strict(root / "open_positions.json")
    if p_err:
        return {"decision": "BLOCK", "phase": "PRE_TRADE", "reasons": [p_err], "warnings": []}
    positions = extract_positions(pos_raw)

    if guard.get("allow_new_entries") is False and side == "BUY" and ticker not in positions:
        reasons.append("GUARD_NEW_ENTRIES_DISABLED")

    max_slots = int(limits.get("max_slots", 5))
    if side == "BUY" and ticker not in positions and len(positions) >= max_slots:
        reasons.append(f"SLOT_CAP_5_5:{len(positions)}/{max_slots}")

    # Portfolio-level exposures (existing + candidate)
    gross_eur = abs(order_notional_eur)
    net_eur = order_notional_eur if side == "BUY" else -order_notional_eur
    fx_eur = order_notional_eur if currency == "USD" else 0.0
    sector_eur = order_notional_eur if side == "BUY" else 0.0
    ticker_eur = order_notional_eur if (ticker in positions and side == "BUY") else (order_notional_eur if side == "BUY" else 0.0)
    beta_weighted_eur = (order_notional_eur if side == "BUY" else -order_notional_eur) * beta

    for sym, p in positions.items():
        p_notional = position_notional_eur(p, fx_usd_to_eur)
        gross_eur += abs(p_notional)
        net_eur += p_notional
        p_ccy = str(p.get("currency") or "USD").upper()
        if p_ccy == "USD":
            fx_eur += abs(p_notional)
        if str(p.get("sector") or "UNKNOWN").upper() == sector and side == "BUY":
            sector_eur += max(0.0, p_notional)
        if sym == ticker and side == "BUY":
            ticker_eur += max(0.0, p_notional)
        p_beta = float(p.get("beta") if p.get("beta") is not None else 1.0)
        beta_weighted_eur += p_notional * p_beta

    if equity_eur <= 0:
        reasons.append("INVALID_EQUITY")
    else:
        if ticker_eur / equity_eur > float(limits.get("max_single_name_pct", 0.25)):
            reasons.append("MAX_SINGLE_NAME_PCT")
        if gross_eur / equity_eur > float(limits.get("max_gross_exposure_pct", 1.00)):
            reasons.append("MAX_GROSS_EXPOSURE_PCT")
        if abs(net_eur) / equity_eur > float(limits.get("max_net_exposure_pct", 0.85)):
            reasons.append("MAX_NET_EXPOSURE_PCT")
        usd_cap = float(limits.get("max_fx_exposure_pct", {}).get("USD", 1.00))
        if fx_eur / equity_eur > usd_cap:
            reasons.append("MAX_FX_USD_PCT")
        if side == "BUY" and (sector_eur / equity_eur) > float(limits.get("max_sector_pct", 0.50)):
            reasons.append("MAX_SECTOR_PCT")
        if abs(beta_weighted_eur) / equity_eur > float(limits.get("max_factor_beta_pct", 0.60)):
            reasons.append("MAX_FACTOR_BETA_PCT")

    # Optional correlation matrix check if present
    corr_doc, _ = load_json_strict(root / "risk" / "correlations.json")
    max_corr_cap = float(limits.get("max_pair_correlation", 0.75))
    if isinstance(corr_doc, dict) and side == "BUY":
        pairs = corr_doc.get("pairs")
        sym_a = str(ticker).upper()
        for held in positions:
            sym_b = str(held).upper()
            rho = None
            if isinstance(pairs, dict):
                entry = pairs.get(f"{sym_a}__{sym_b}") or pairs.get(f"{sym_b}__{sym_a}")
                if isinstance(entry, dict) and isinstance(entry.get("corr"), (int, float)):
                    rho = float(entry["corr"])
                else:
                    for v in pairs.values():
                        if not isinstance(v, dict):
                            continue
                        ta = str(v.get("ticker_a", "")).upper()
                        tb = str(v.get("ticker_b", "")).upper()
                        if {ta, tb} == {sym_a, sym_b} and isinstance(v.get("corr"), (int, float)):
                            rho = float(v["corr"])
                            break
            if rho is None:
                row = corr_doc.get(ticker, {})
                if isinstance(row, dict) and isinstance(row.get(held), (int, float)):
                    rho = float(row[held])
            if isinstance(rho, (int, float)) and abs(rho) > max_corr_cap:
                reasons.append(f"CORRELATION_CAP:{ticker}~{held}={rho:.2f}")

    adjusted_shares = int(math.floor(shares * multiplier)) if not reasons else 0
    if not reasons and multiplier < 1.0:
        warnings.append(f"DRAWDOWN_THROTTLED:multiplier={multiplier:.2f}")

    return {
        "decision": "ALLOW" if not reasons else "BLOCK",
        "phase": "PRE_TRADE",
        "ticker": ticker,
        "adjusted_shares": adjusted_shares,
        "order_notional_eur": round(order_notional_eur, 2),
        "reasons": reasons,
        "warnings": warnings,
    }


def evaluate_post_trade(root: pathlib.Path, fill_price: float, ref_price: float, journal_ok: bool) -> dict[str, Any]:
    policy, err = load_json_strict(root / "risk" / "policy.json")
    post = (policy or {}).get("post_trade", {}) if not err else {}
    max_slip = float(post.get("max_slippage_drift_bps", 75))
    trip_on_mismatch = bool(post.get("trip_kill_switch_on_mismatch", True))

    slip_bps = abs(fill_price - ref_price) / ref_price * 10000.0 if ref_price > 0 else 0.0
    breach = (slip_bps > max_slip) or (not journal_ok)

    if breach and trip_on_mismatch:
        guard_path = root / "live_guard_status.json"
        guard, g_err = load_json_strict(guard_path)
        if isinstance(guard, dict) and not g_err:
            now = time.time()
            guard["kill_switch_tripped"] = True
            guard["kill_switch_reason"] = f"POST_TRADE_BREACH:slip={slip_bps:.1f}bps,journal_ok={journal_ok}"
            guard["updated_at_ts"] = now
            guard["ts"] = now
            write_json_atomic(guard_path, guard)

    return {
        "phase": "POST_TRADE",
        "ok": not breach,
        "slippage_bps": round(slip_bps, 2),
        "max_slippage_bps": max_slip,
        "journal_ok": journal_ok,
        "kill_switch_tripped_now": breach and trip_on_mismatch,
    }


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("Usage: portfolio_risk.py <pre|post> <root> [args...]")
    mode = sys.argv[1]
    root = pathlib.Path(sys.argv[2])
    now_ts = time.time()

    if mode == "pre":
        order = json.loads(sys.argv[3])
        res = evaluate_pre_trade(root, order, now_ts)
    elif mode == "post":
        fill_price = float(sys.argv[3])
        ref_price = float(sys.argv[4])
        journal_ok = sys.argv[5].lower() in ("1", "true", "yes", "ok")
        res = evaluate_post_trade(root, fill_price, ref_price, journal_ok)
    else:
        raise SystemExit(f"Unknown mode: {mode}")

    print(json.dumps(res, sort_keys=True))
    if mode == "pre" and res.get("decision") != "ALLOW":
        sys.exit(2)
    if mode == "post" and not res.get("ok"):
        sys.exit(3)


if __name__ == "__main__":
    main()

# --- Contract helper: pre-ingest bar check, hypothesis_id tagging & 0/1/2 codes ---
# TRADINGAGENTS_BAR_CONTRACT_HOOK
def _run_bar_contract_guard(
    bars,
    *,
    hypothesis_id=None,
    min_bars=2,
    context=None,
    strict=False,
):
    meta = dict(context or {})
    if hypothesis_id:
        meta["hypothesis_id"] = hypothesis_id

    if not hypothesis_id or not isinstance(bars, list):
        meta["bar_contract_status"] = "skipped"
        return meta

    code, details = evaluate_bar_contract(bars, hypothesis_id=str(hypothesis_id), min_bars=min_bars)
    meta["bar_contract_code"] = code
    meta["bar_contract_details"] = details
    ok = code == 0
    meta["bar_contract_status"] = "passed" if ok else "failed"
    if not ok and strict:
        raise ValueError(f"Bar contract failed ({code}) for hypothesis_id={hypothesis_id}: {details}")
    return meta

def evaluate_bar_contract(bars: list[dict], *, hypothesis_id: str, min_bars: int = 2) -> tuple[int, dict]:
    if not hypothesis_id or not isinstance(bars, list):
        return 2, {"status": "invalid_input", "hypothesis_id": hypothesis_id}
    if len(bars) == 0:
        return 2, {"status": "missing_bars", "hypothesis_id": hypothesis_id}
    valid = [b for b in bars if isinstance(b, dict) and b.get("close") is not None]
    if len(valid) < min_bars:
        return 1, {"status": "quarantined_insufficient_bars", "hypothesis_id": hypothesis_id, "valid_count": len(valid)}
    tagged = [{**b, "hypothesis_id": hypothesis_id} for b in valid]
    return 0, {"status": "ok", "hypothesis_id": hypothesis_id, "count": len(tagged), "rows": tagged}


class BarContractError(RuntimeError):
    """Raised when bars fail evaluate_bar_contract or hypothesis_id is missing."""


def enforce_bar_contracts(
    bars_by_symbol: dict,
    *,
    hypothesis_id: str,
    min_bars: int = 2,
) -> dict:
    """Fail-closed gate around evaluate_bar_contract before correlation/sizing."""
    if not hypothesis_id or not str(hypothesis_id).strip() or hypothesis_id == "default":
        raise BarContractError("Explicit non-default hypothesis_id is required")
    if not bars_by_symbol:
        raise BarContractError("bars_by_symbol is empty")

    reports = {}
    failures = []
    for symbol, bars in sorted(bars_by_symbol.items()):
        if not bars:
            failures.append(f"{symbol}: empty bars")
            continue
        rc, report = evaluate_bar_contract(bars, hypothesis_id=hypothesis_id, min_bars=min_bars)
        reports[symbol] = report
        if rc != 0:
            failures.append(f"{symbol}: rc={rc} report={report}")

    if failures:
        raise BarContractError("Bar contract check failed: " + " | ".join(failures))
    return reports


def validate_and_prepare_risk_inputs(
    bars_by_symbol: dict,
    *,
    hypothesis_id: str,
    min_bars: int = 2,
) -> dict:
    """Enforce bar contracts and hypothesis_id before correlation or sizing."""
    return enforce_bar_contracts(
        bars_by_symbol,
        hypothesis_id=hypothesis_id,
        min_bars=min_bars,
    )

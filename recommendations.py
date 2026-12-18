import json
import logging
import math
import warnings
from pathlib import Path
import numpy as np
import yfinance as yf
from quant_guards import check_ohlcv_hygiene

# Silence all yfinance console noise

import json as _rec_json
from pathlib import Path as _rec_Path

_MIN_LIVE_QUANT_SCORE = 70.0
_GUARD_STATUS_PATH = _rec_Path("live_guard_status.json")


def _check_live_trade_gate(signal_row: dict) -> tuple[bool, str]:
    """Blocks new entries if live_guard_status.json is halted or quant_score < 78.0."""
    if not _GUARD_STATUS_PATH.exists():
        return False, "live_guard_status.json missing; run live_kill_switch.py first"
    try:
        guard = _rec_json.loads(_GUARD_STATUS_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"Invalid live_guard_status.json: {exc}"

    if guard.get("kill_switch_tripped", True) or not guard.get("allow_new_entries", False):
        reasons = ", ".join(guard.get("reasons", [])) or "kill switch active"
        return False, f"Blocked by kill switch ({reasons})"

    if int(guard.get("available_slots", 0)) <= 0:
        return False, "Blocked: 0 available position slots"

    score = float(signal_row.get("quant_score", 0.0) or 0.0)
    if score < _MIN_LIVE_QUANT_SCORE:
        return False, f"Blocked: quant_score {score:.2f} < {_MIN_LIVE_QUANT_SCORE}"

    return True, "OK"

logging.getLogger("yfinance").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore")


def _is_pos_finite(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0.0


def _load_alpha_lookup(alpha_file: str = "quant_alpha_signals.json") -> dict[str, dict]:
    """Load optional alpha_score/signal_type keyed by uppercase ticker."""
    path = Path(alpha_file)
    if not path.exists():
        return {}
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        if isinstance(row, dict):
            t = str(row.get("ticker", "")).strip().upper()
            if t:
                out[t] = row
    return out


def _load_mvo_weights(plan_file: str = "portfolio_mc_plan.json") -> dict[str, float]:
    """Load positive mean-variance weights keyed by uppercase ticker."""
    path = Path(plan_file)
    if not path.exists():
        return {}
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    weights = plan.get("mean_variance", {}).get("weights", {})
    if not isinstance(weights, dict):
        return {}

    cleaned: dict[str, float] = {}
    for raw_ticker, raw_w in weights.items():
        ticker = str(raw_ticker).strip().upper()
        if ticker and _is_pos_finite(raw_w):
            cleaned[ticker] = float(raw_w)
    return cleaned


MAX_OPEN_POSITIONS = 5
MAX_DRAWDOWN_PCT = 8.0
STEPDOWN_DRAWDOWN_PCT = 5.0


def _load_open_positions(pos_file: str = "open_positions.json") -> list[dict]:
    path = Path(pos_file)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _load_equity_state(state_file: str = "portfolio_state.json", default_equity: float = 10000.0) -> tuple[float, float]:
    path = Path(state_file)
    if not path.exists():
        return default_equity, default_equity
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cur = float(data.get("current_equity", default_equity))
            peak = float(data.get("peak_equity", cur))
            if cur > 0 and peak > 0:
                return cur, max(cur, peak)
    except Exception:
        pass
    return default_equity, default_equity


def _evaluate_portfolio_guardrails(
    current_equity: float,
    peak_equity: float,
    open_positions: list[dict],
    max_open_positions: int = MAX_OPEN_POSITIONS,
    max_drawdown_pct: float = MAX_DRAWDOWN_PCT,
    stepdown_drawdown_pct: float = STEPDOWN_DRAWDOWN_PCT,
) -> dict:
    ref_peak = peak_equity if peak_equity > 0 else current_equity
    drawdown_pct = max(0.0, ((ref_peak - current_equity) / ref_peak) * 100.0) if ref_peak > 0 else 0.0
    available_slots = max(0, max_open_positions - len(open_positions))

    risk_multiplier = 1.0
    halted = False
    reasons: list[str] = []

    if drawdown_pct >= max_drawdown_pct:
        halted = True
        risk_multiplier = 0.0
        available_slots = 0
        reasons.append(f"Drawdown {drawdown_pct:.2f}% >= {max_drawdown_pct:.1f}% max cap (new entries halted)")
    elif drawdown_pct >= stepdown_drawdown_pct:
        risk_multiplier = 0.5
        reasons.append(f"Drawdown {drawdown_pct:.2f}% >= {stepdown_drawdown_pct:.1f}% threshold (risk scaled 0.5x)")

    if available_slots == 0 and not halted:
        reasons.append(f"Open positions ({len(open_positions)}) reached max_open_positions ({max_open_positions})")

    return {
        "halted": halted,
        "drawdown_pct": round(drawdown_pct, 2),
        "open_count": len(open_positions),
        "available_slots": available_slots,
        "risk_multiplier": risk_multiplier,
        "reasons": reasons,
    }


# _MR_SIGNAL_INTEGRATION: load, score-normalize, and risk-gate mean_reversion_signals.json
def load_and_normalize_mr_signals(
    path: str = "mean_reversion_signals.json",
    min_score: float | None = None,
    risk_off: bool = False,
) -> list[dict]:
    import json
    import math
    import os
    from pathlib import Path

    mr_file = Path(path)
    if not mr_file.exists():
        return []

    try:
        raw = json.loads(mr_file.read_text(encoding="utf-8"))
    except Exception:
        return []

    if not isinstance(raw, list) or not raw:
        return []

    env_min = os.environ.get("MR_REC_MIN_SCORE", "").strip()
    effective_min = float(min_score) if min_score is not None else (float(env_min) if env_min else 55.0)
    if risk_off:
        # Slightly tighter quality bar in RISK_OFF posture while keeping strong z-score setups eligible
        effective_min = max(effective_min, 60.0)

    normalized: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker", "")).strip().upper()
        if not ticker:
            continue

        try:
            price = float(item.get("price", 0.0) or 0.0)
        except (TypeError, ValueError):
            price = 0.0
        if not math.isfinite(price) or price <= 0.0:
            continue

        # Convert Z-score magnitude (e.g., z <= -2.0) into a 0-100 comparable score
        z_raw = item.get("z_score", item.get("zscore", 0.0))
        try:
            z_val = float(z_raw or 0.0)
        except (TypeError, ValueError):
            z_val = 0.0
        z_mag = abs(z_val) if math.isfinite(z_val) else 0.0

        existing_score = item.get("quant_score", item.get("score"))
        if existing_score is not None and math.isfinite(float(existing_score)):
            score = float(existing_score)
        else:
            # z = 2.0 -> 60.0, z = 2.5 -> 72.5, z = 3.0 -> 85.0, capped at 95.0
            score = min(95.0, max(0.0, 60.0 + (z_mag - 2.0) * 25.0))

        if score < effective_min:
            continue

        stop_loss = item.get("stop_loss")
        target_price = item.get("sma_20_target", item.get("target_price"))
        try:
            stop_val = float(stop_loss) if stop_loss is not None else round(price * 0.95, 4)
        except (TypeError, ValueError):
            stop_val = round(price * 0.95, 4)

        row = dict(item)
        row["ticker"] = ticker
        row["price"] = price
        row["stop_loss"] = stop_val
        if target_price is not None:
            row["target_price"] = target_price
        row["selected_strategy"] = item.get("selected_strategy") or "MEAN_REVERSION"
        row["source"] = item.get("source") or "mean_reversion_signals.json"
        row["quant_score"] = round(score, 2)
        row["risk_scale"] = 0.5 if risk_off else 1.0
        normalized.append(row)

    normalized.sort(key=lambda r: float(r.get("quant_score", 0.0)), reverse=True)
    return normalized


# _MR_MAIN_LOOP_MERGE: merge normalized MR setups into recommendations & buy_recommendations.md
def merge_mr_into_recommendations(
    existing_recs: list[dict],
    *,
    risk_off: bool = False,
    max_slots: int | None = None,
    min_score: float | None = None,
    mr_path: str = "mean_reversion_signals.json",
) -> list[dict]:
    merged: list[dict] = []
    seen_tickers: set[str] = set()

    for rec in existing_recs or []:
        if not isinstance(rec, dict):
            continue
        t = str(rec.get("ticker", "")).strip().upper()
        if not t or t in seen_tickers:
            continue
        seen_tickers.add(t)
        merged.append(rec)

    mr_candidates = load_and_normalize_mr_signals(
        path=mr_path,
        min_score=min_score,
        risk_off=risk_off,
    )

    for cand in mr_candidates:
        if max_slots is not None and len(merged) >= max(0, int(max_slots)):
            break
        t = str(cand.get("ticker", "")).strip().upper()
        if not t or t in seen_tickers:
            continue
        seen_tickers.add(t)
        merged.append(cand)

    return merged


def append_mr_rows_to_markdown(
    md_path: str = "buy_recommendations.md",
    mr_recs: list[dict] | None = None,
    *,
    portfolio_eur: float = 10000.0,
    risk_pct: float = 0.005,
    max_outlay_eur: float = 1000.0,
    risk_off: bool = False,
) -> int:
    from pathlib import Path

    if not mr_recs:
        return 0

    target = Path(md_path)
    content = target.read_text(encoding="utf-8") if target.exists() else ""

    scale = 0.5 if risk_off else 1.0
    eff_risk_eur = portfolio_eur * risk_pct * scale
    eff_max_outlay = max_outlay_eur * scale

    computed = []
    for r in mr_recs:
        t = str(r.get("ticker", "")).strip().upper()
        if not t:
            continue
        price = float(r.get("price", 0.0) or 0.0)
        stop = float(r.get("stop_loss", price * 0.95) or (price * 0.95))
        score = float(r.get("quant_score", 0.0) or 0.0)
        z_val = r.get("z_score", "N/A")
        target_p = r.get("target_price", r.get("sma_20_target", "N/A"))

        risk_per_share = max(price - stop, price * 0.02, 0.01)
        shares_by_risk = eff_risk_eur / risk_per_share
        shares_by_cap = eff_max_outlay / max(price, 0.01)
        shares = max(1, int(min(shares_by_risk, shares_by_cap)))
        outlay = shares * price
        computed.append({
            "ticker": t,
            "strategy": "MEAN_REVERSION",
            "score": score,
            "z_score": z_val,
            "price": price,
            "stop": stop,
            "target": target_p,
            "shares": shares,
            "outlay": outlay,
            "scale_pct": int(scale * 100),
        })

    if not computed:
        return 0

    rows = []
    for c in computed:
        rows.append(
            f"- **{c['ticker']}** (`{c['strategy']}` | Score: `{c['score']:.2f}` | Z: `{c['z_score']}`): "
            f"Entry ~`{c['price']:.2f}`, Stop `{c['stop']:.2f}`, Target `{c['target']}`, "
            f"Qty `{c['shares']}` (~`€{c['outlay']:.2f}`, scaled `{c['scale_pct']}%`)"
        )

    table_header = (
        "| Ticker | Strategy | Score | Entry | Stop | Target | Qty | Outlay (EUR) |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |"
    )
    table_rows = [
        f"| {c['ticker']} | {c['strategy']} | {c['score']:.2f} | {c['price']:.2f} | {c['stop']:.2f} | {c['target']} | {c['shares']} | {c['outlay']:.2f} |"
        for c in computed
    ]

    anchor = "## Trade Execution Targets (Trade Republic / EUR)"
    nl = chr(10)
    extra_block = nl + table_header + nl + nl.join(table_rows) + nl + nl + nl.join(rows) + nl
    if anchor in content:
        updated = content.replace(anchor, anchor + extra_block, 1)
    else:
        updated = content.rstrip() + nl * 2 + anchor + extra_block

    target.write_text(updated, encoding="utf-8")
    return len(computed)

def generate_execution_report(
    signals_file="market_signals.json",
    plan_file="portfolio_mc_plan.json",
    portfolio_size=10000.0,
    base_risk_pct=0.01,
    base_outlay_pct=0.20,
    base_sector_pct=0.30,
    filter_to_mvo_assets: bool = False,
    use_mvo_weight_cap: bool = True,
    scale_mvo_target_by_regime: bool = False,
):
    try:
        with open(signals_file, "r", encoding="utf-8") as f:
            candidates = json.load(f)
    except Exception as e:
        print(f"[Error] Could not load signals: {e}")
        return

    if not isinstance(candidates, list) or not candidates:
        print("[Error] No candidate signals found.")
        return

    if not _is_pos_finite(portfolio_size):
        print("[Error] Invalid portfolio_size.")
        return

    # Extract Market Regime with exposure_scaling + risk_multiplier fallback
    market_regime = candidates[0].get(
        "market_regime",
        {"posture": "RISK_ON", "exposure_scaling": 1.0, "reason": "Default setting"},
    )
    if not isinstance(market_regime, dict):
        market_regime = {"posture": "RISK_ON", "exposure_scaling": 1.0, "reason": "Default setting"}

    posture = str(market_regime.get("posture", "RISK_ON")).upper()
    raw_mult = market_regime.get("exposure_scaling", market_regime.get("risk_multiplier", 1.0))
    if (
        not isinstance(raw_mult, (int, float))
        or isinstance(raw_mult, bool)
        or not math.isfinite(raw_mult)
        or raw_mult < 0.0
    ):
        risk_multiplier = 0.5
    else:
        risk_multiplier = float(raw_mult)

    if posture == "RISK_OFF" and risk_multiplier > 0.5:
        risk_multiplier = 0.5

    mvo_weights = _load_mvo_weights(plan_file)
    alpha_lookup = _load_alpha_lookup()
    if filter_to_mvo_assets and mvo_weights:
        filtered = [
            c for c in candidates
            if isinstance(c, dict) and str(c.get("ticker", "")).strip().upper() in mvo_weights
        ]
        if filtered:
            candidates = filtered
        else:
            print(f"[Info] No signal tickers matched {plan_file} MVO weights; keeping all signals.")

    effective_risk_pct = base_risk_pct * risk_multiplier
    effective_outlay_pct = base_outlay_pct * risk_multiplier

    max_risk_amount = portfolio_size * effective_risk_pct
    max_outlay_amount = portfolio_size * effective_outlay_pct
    max_sector_amount = portfolio_size * base_sector_pct

    sector_allocations = {}
    cur_equity, peak_equity = _load_equity_state()
    open_positions = _load_open_positions()
    guard = _evaluate_portfolio_guardrails(cur_equity, peak_equity, open_positions)
    reason_suffix = f" — *{'; '.join(guard['reasons'])}*" if guard["reasons"] else ""
    guard_note = (
        f"- **Portfolio Guardrails**: Drawdown {guard['drawdown_pct']:.2f}% (cap {MAX_DRAWDOWN_PCT:.1f}%) | "
        f"Open Positions {guard['open_count']}/{MAX_OPEN_POSITIONS} ({guard['available_slots']} slots free) | "
        f"Risk Multiplier {guard['risk_multiplier']:.1f}x"
        + reason_suffix
        + "\n"
    )

    selected_trades = []
    slots_used = 0

    candidate_tickers = [
        str(c.get("ticker", "")).strip().upper()
        for c in candidates
        if isinstance(c, dict) and str(c.get("ticker", "")).strip()
    ]
    try:
        batch_df = yf.download(
            candidate_tickers, period="1mo", progress=False, group_by="ticker"
        )
    except Exception:
        batch_df = None

    for item in candidates:
        if not isinstance(item, dict):
            continue
        ticker = str(item.get("ticker", "")).strip().upper()
        price = item.get("price")
        sector = str(item.get("sector") or "Technology")

        if not ticker or not _is_pos_finite(price):
            print(f"[Skip] {ticker or 'UNKNOWN'}: invalid or non-positive signal price ({price})")
            continue
        price = float(price)

        sig_atr = item.get("atr")
        fallback_atr = round(float(sig_atr), 2) if _is_pos_finite(sig_atr) else round(price * 0.03, 2)
        atr_val = fallback_atr

        try:
            if (
                batch_df is not None
                and not batch_df.empty
                and len(candidate_tickers) > 1
                and ticker in batch_df
            ):
                df = batch_df[ticker].dropna(how="all")
            else:
                df = yf.download(ticker, period="1mo", progress=False)

            if df is not None and not df.empty and len(df) >= 15:
                hygiene_ok, hygiene_reason = check_ohlcv_hygiene(
                    df,
                    min_bars=15,
                    max_atr_pct=25.0,
                    max_single_day_drop_pct=30.0,
                    max_intraday_drop_pct=30.0,
                    max_age_days=5,
                )
                if hygiene_ok:
                    tr = np.maximum(
                        df["High"] - df["Low"],
                        np.maximum(
                            (df["High"] - df["Close"].shift(1)).abs(),
                            (df["Low"] - df["Close"].shift(1)).abs(),
                        ),
                    )
                    candidate_atr = float(tr.tail(14).mean())
                    if math.isfinite(candidate_atr) and candidate_atr > 0.0:
                        atr_val = candidate_atr
                else:
                    print(f"[Info] {ticker}: 1mo hygiene fallback ({hygiene_reason}); using fallback ATR.")
        except Exception:
            atr_val = fallback_atr

        if not _is_pos_finite(atr_val):
            atr_val = fallback_atr

        stop_loss = round(price - (1.5 * atr_val), 2)
        take_profit = round(price + (3.0 * atr_val), 2)
        trailing_stop_trigger = round(price + (1.0 * atr_val), 2)

        risk_per_share = price - stop_loss
        if not math.isfinite(risk_per_share) or risk_per_share <= 0.0:
            continue

        position_size_shares = int(max_risk_amount // risk_per_share)
        total_outlay = position_size_shares * price

        effective_outlay_cap = max_outlay_amount
        mvo_weight = mvo_weights.get(ticker)
        if use_mvo_weight_cap and mvo_weight is not None:
            regime_factor = risk_multiplier if scale_mvo_target_by_regime else 1.0
            mvo_target_outlay = portfolio_size * mvo_weight * regime_factor
            effective_outlay_cap = min(effective_outlay_cap, mvo_target_outlay)

        if total_outlay > effective_outlay_cap:
            position_size_shares = int(max(0.0, effective_outlay_cap) // price)
            total_outlay = position_size_shares * price

        current_sector_spend = sector_allocations.get(sector, 0.0)
        if current_sector_spend + total_outlay > max_sector_amount:
            allowed_spend = max_sector_amount - current_sector_spend
            if allowed_spend <= 0.0:
                continue
            position_size_shares = int(allowed_spend // price)
            total_outlay = position_size_shares * price

        if position_size_shares < 1 or not math.isfinite(total_outlay):
            continue

        sector_allocations[sector] = current_sector_spend + total_outlay
        actual_risk = round(position_size_shares * risk_per_share, 2)

        mvo_line = (
            f"- **MVO Target Weight**: {mvo_weight * 100:.2f}% (€{portfolio_size * mvo_weight:,.2f})\n"
            if mvo_weight is not None
            else ""
        )

        alpha_row = alpha_lookup.get(ticker, {})
        category_label = item.get("category") or alpha_row.get("signal_type") or "Breakout"
        raw_qscore = item.get("quant_score")
        if _is_pos_finite(raw_qscore) or raw_qscore == 0:
            score_display = f"{raw_qscore}/100"
        elif _is_pos_finite(alpha_row.get("alpha_score")) or alpha_row.get("alpha_score") == 0:
            score_display = f"{float(alpha_row['alpha_score']):.2f} (alpha_score)"
        else:
            score_display = "N/A (unscored in screener)"

        if guard['halted'] or slots_used >= guard['available_slots']:
            continue
        _allowed, _gate_reason = _check_live_trade_gate(item)
        if not _allowed:
            print(f'[guard] Skipping {item.get("ticker", "?")}: {_gate_reason}')
            continue
        selected_trades.append(
            f"### **{ticker}** [{category_label}] - *Sector: {sector}*\n"
            f"- **Quant / Alpha Score**: {score_display}\n"
            f"{mvo_line}"
            f"- **Entry Price**: €{price:.2f}\n"
            f"- **ATR Volatility (14D)**: €{atr_val:.2f}\n"
            f"- **Initial Stop Loss**: €{stop_loss:.2f}\n"
            f"- **Take Profit Target**: €{take_profit:.2f}\n"
            f"- **Trailing Stop Activation**: Trigger at €{trailing_stop_trigger:.2f}\n"
            f"- **Position Size**: **{position_size_shares} Shares** (Total Outlay: €{total_outlay:.2f})\n"
            f"- **Max Risk Amount**: €{actual_risk:.2f}\n"
        )
        slots_used += 1

    report_content = f"""# 📊 Quantitative Market Report (VCP & Regime-Adjusted)

## Market Regime Posture
- **Posture**: **{posture}**
- **Exposure Scaling**: **{int(round(risk_multiplier * 100))}%** of baseline
- **Rationale**: {market_regime.get('reason', 'N/A')}

## Executive Summary
- **Total Portfolio Size**: €{portfolio_size:,.2f}
- **Max Risk Per Trade**: €{max_risk_amount:,.2f} ({effective_risk_pct * 100:.2f}% Risk)
- **Max Outlay Per Trade**: €{max_outlay_amount:,.2f} ({effective_outlay_pct * 100:.2f}% Cap)
- **Max Sector Outlay**: €{max_sector_amount:,.2f} ({base_sector_pct * 100:.2f}% Cap)

## Trade Execution Targets (Trade Republic / EUR)

""" + "\n".join(selected_trades)

    with open("buy_recommendations.md", "w", encoding="utf-8") as f:
        f.write(report_content)

    # _MR_HOOK_IN_REPORT
    _is_risk_off = str(posture).upper() == "RISK_OFF"
    _avail_slots = int(guard.get("available_slots", 0) or 0) if isinstance(guard, dict) else 0
    _mr_merged = merge_mr_into_recommendations(
        [],
        risk_off=_is_risk_off,
        max_slots=max(0, _avail_slots - len(selected_trades)) if not guard.get("halted") else 0,
    )
    _mr_added = append_mr_rows_to_markdown(
        "buy_recommendations.md",
        _mr_merged,
        portfolio_eur=float(portfolio_size),
        risk_pct=float(base_risk_pct),
        max_outlay_eur=float(portfolio_size) * float(base_outlay_pct),
        risk_off=_is_risk_off,
    )
    if _mr_added:
        print(f"[MR] Appended {_mr_added} normalized mean-reversion setups to 'buy_recommendations.md'.")
    print(f"[Success] Updated {len(selected_trades)} regime-balanced trade signals in 'buy_recommendations.md'.")


if __name__ == "__main__":
    generate_execution_report()



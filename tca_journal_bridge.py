from __future__ import annotations

import pathlib
from dataclasses import asdict
from typing import Any

from execution_microstructure import OrderContext, estimate_microstructure


def build_tca_record(ctx: OrderContext) -> dict[str, Any]:
    breakdown = estimate_microstructure(ctx)
    payload = asdict(breakdown)
    payload["arrival_price_usd"] = ctx.arrival_price_usd
    payload["fx_rate"] = ctx.usd_to_eur
    payload["venue"] = ctx.venue
    return payload


def attach_entry_tca(row: dict[str, Any], ctx: OrderContext) -> dict[str, Any]:
    tca = row.setdefault("tca", {})
    if isinstance(tca, dict):
        tca["entry"] = build_tca_record(ctx)
    hyp = _ta_clean_hypothesis_id(getattr(ctx, "hypothesis_id", None))
    if hyp and not _ta_clean_hypothesis_id(row.get("hypothesis_id")):
        row["hypothesis_id"] = hyp
    return row


def attach_exit_tca(row: dict[str, Any], exit_price_usd: float) -> dict[str, Any]:
    tca = row.setdefault("tca", {})
    if not isinstance(tca, dict):
        return row
    entry = tca.get("entry") or {}
    ref_px = float(entry.get("estimated_fill_price_usd") or entry.get("arrival_price_usd") or 0.0)
    side = str(row.get("side", "BUY")).upper()
    slip_bps = None
    if ref_px > 0 and exit_price_usd > 0:
        signed_move = (exit_price_usd - ref_px) / ref_px
        if side == "SELL":
            signed_move = -signed_move
        slip_bps = round(signed_move * 10_000.0, 2)
    borrow_rate_bps = row.get("borrow_rate_bps_annual")
    borrow_cost_eur = row.get("borrow_cost_eur")
    financing_cost_eur = row.get("financing_cost_eur")
    venue_fee_eur = row.get("venue_fee_eur")
    holding_days = row.get("holding_days")
    gross_pnl_eur = row.get("gross_pnl_eur")
    cost_parts = [x for x in (borrow_cost_eur, financing_cost_eur, venue_fee_eur) if isinstance(x, (int, float))]
    cost_data_complete = len(cost_parts) == 3
    total_carry_eur = round(sum(cost_parts), 4) if cost_parts else None
    net_pnl_after_carry_eur = (
        round(float(gross_pnl_eur) - float(total_carry_eur), 4)
        if isinstance(gross_pnl_eur, (int, float)) and total_carry_eur is not None
        else None
    )
    tca["exit"] = {
        "exit_price_usd": exit_price_usd,
        "realized_slippage_bps": slip_bps,
        "borrow_rate_bps_annual": borrow_rate_bps,
        "borrow_cost_eur": borrow_cost_eur,
        "financing_cost_eur": financing_cost_eur,
        "venue_fee_eur": venue_fee_eur,
        "holding_days": holding_days,
        "total_carry_eur": total_carry_eur,
        "cost_data_complete": cost_data_complete,
        "net_pnl_after_carry_eur": net_pnl_after_carry_eur,
    }
    return row

# --- TA_HYPOTHESIS_BRIDGE ---

def _ta_clean_hypothesis_id(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.upper() in {"NONE", "NULL", "DEFAULT", "UNATTRIBUTED"}:
        return None
    return s


def _ta_extract_journal_hypothesis(entry):
    if not isinstance(entry, dict):
        return None
    for key in ("hypothesis_id", "hypothesisId"):
        h = _ta_clean_hypothesis_id(entry.get(key))
        if h:
            return h
    for container_key in ("meta", "metadata", "signal", "context"):
        container = entry.get(container_key)
        if isinstance(container, dict):
            for key in ("hypothesis_id", "hypothesisId"):
                h = _ta_clean_hypothesis_id(container.get(key))
                if h:
                    return h
    return None


def ta_build_journal_hypothesis_index(journal_path="trade_journal.json"):
    import json
    path = pathlib.Path(journal_path)
    if not path.exists():
        return {}, {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("trades", raw.get("entries", raw)) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return {}, {}

    by_id = {}
    by_ticker = {}
    for entry in entries:
        hyp = _ta_extract_journal_hypothesis(entry)
        if not hyp:
            continue
        for id_key in ("trade_id", "order_id", "client_order_id", "fill_id", "id"):
            ident = str(entry.get(id_key) or "").strip()
            if ident:
                by_id.setdefault(ident, hyp)
        ticker = str(entry.get("ticker") or entry.get("symbol") or "").strip().upper()
        if ticker:
            prev = by_ticker.get(ticker)
            by_ticker[ticker] = hyp if prev in (None, hyp) else ""
    by_ticker = {k: v for k, v in by_ticker.items() if v}
    return by_id, by_ticker


def ta_attach_hypothesis_id(fill_row, by_id, by_ticker):
    if not isinstance(fill_row, dict):
        return fill_row
    existing = _ta_clean_hypothesis_id(fill_row.get("hypothesis_id"))
    if existing:
        fill_row["hypothesis_id"] = existing
        return fill_row
    for id_key in ("trade_id", "order_id", "client_order_id", "fill_id", "parent_order_id"):
        ident = str(fill_row.get(id_key) or "").strip()
        if ident and ident in by_id:
            fill_row["hypothesis_id"] = by_id[ident]
            return fill_row
    ticker = str(fill_row.get("ticker") or fill_row.get("symbol") or "").strip().upper()
    if ticker and ticker in by_ticker:
        fill_row["hypothesis_id"] = by_ticker[ticker]
        return fill_row
    fill_row["hypothesis_id"] = None
    return fill_row

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0.0 else None


def _compute_source_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_order_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_strategy = row.get("strategy_id") or row.get("strategy") or row.get("setup") or "default"
    strategy_id = str(raw_strategy).strip() or "default"
    hypothesis_id = str(row.get("hypothesis_id") or row.get("hypothesis") or "").strip()

    price_ref = None
    for key in ("price_ref", "ref_price", "signal_price", "limit_price"):
        price_ref = _positive_float(row.get(key))
        if price_ref is not None:
            break

    shares = _positive_float(row.get("shares")) or _positive_float(row.get("qty")) or 0.0
    fill_price = _positive_float(row.get("fill_price")) or _positive_float(
        row.get("avg_fill_price")
    )
    collar_bps = _positive_float(row.get("collar_bps"))
    slippage_bps = _positive_float(row.get("slippage_bps"))

    ticker = str(row.get("ticker", "")).strip().upper()
    run_date = str(row.get("run_date") or row.get("date") or "").strip()

    raw_side = str(row.get("side") or row.get("action") or "BUY").strip().upper()
    if raw_side in {"LONG", "COVER", "BUY_TO_COVER"}:
        side = "BUY"
    elif raw_side in {"SHORT", "SELL_SHORT"}:
        side = "SELL"
    else:
        side = raw_side or "BUY"

    order_type = str(row.get("order_type") or "LIMIT_BRACKET").strip().upper()
    mode = str(row.get("mode") or "PAPER").strip().upper()

    status = str(row.get("status") or row.get("state") or "UNKNOWN").strip().upper()
    explicit_key = str(row.get("idempotency_key") or row.get("order_id") or "").strip()
    if status == "FILLED" and not explicit_key:
        status = "UNKNOWN"

    raw_json = json.dumps(row, sort_keys=True, default=str)
    idempotency_key = explicit_key or _compute_source_hash(
        {
            "run_date": run_date,
            "ticker": ticker,
            "side": side,
            "shares": shares,
            "price_ref": price_ref,
            "fill_price": fill_price,
            "strategy_id": strategy_id,
            "status": status,
        }
    )

    now_utc = _utc_now_iso()
    created_at_utc = str(row.get("created_at_utc") or now_utc).strip() or now_utc
    updated_at_utc = str(row.get("updated_at_utc") or now_utc).strip() or now_utc

    return {
        "idempotency_key": idempotency_key,
        "run_date": run_date,
        "ticker": ticker,
        "side": side,
        "order_type": order_type,
        "status": status,
        "mode": mode,
        "shares": shares,
        "price_ref": price_ref,
        "fill_price": fill_price,
        "collar_bps": collar_bps,
        "slippage_bps": slippage_bps,
        "strategy_id": strategy_id,
        "hypothesis_id": hypothesis_id,
        "raw_json": raw_json,
        "created_at_utc": created_at_utc,
        "updated_at_utc": updated_at_utc,
    }


def upsert_order(con: sqlite3.Connection, row: dict[str, Any]) -> None:
    norm = normalize_order_row(row)
    con.execute(
        """
        INSERT INTO orders (
            idempotency_key, run_date, ticker, side, order_type, status, mode,
            shares, price_ref, fill_price, collar_bps, slippage_bps,
            strategy_id, hypothesis_id, raw_json, created_at_utc, updated_at_utc
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(idempotency_key) DO UPDATE SET
            status = CASE
                WHEN orders.status = 'FILLED_SIMULATED' AND excluded.status = 'UNKNOWN'
                    THEN orders.status
                ELSE excluded.status
            END,
            shares = CASE
                WHEN excluded.shares > 0 THEN excluded.shares
                ELSE orders.shares
            END,
            price_ref = COALESCE(orders.price_ref, excluded.price_ref),
            fill_price = COALESCE(excluded.fill_price, orders.fill_price),
            collar_bps = COALESCE(excluded.collar_bps, orders.collar_bps),
            slippage_bps = COALESCE(excluded.slippage_bps, orders.slippage_bps),
            strategy_id = CASE WHEN UPPER(TRIM(COALESCE(excluded.strategy_id, ''))) IN ('', 'DEFAULT', 'UNATTRIBUTED') THEN orders.strategy_id ELSE excluded.strategy_id END,
            hypothesis_id = CASE
                WHEN excluded.hypothesis_id != '' THEN excluded.hypothesis_id
                ELSE orders.hypothesis_id
            END,
            updated_at_utc = excluded.updated_at_utc
        """,
        (
            norm["idempotency_key"],
            norm["run_date"],
            norm["ticker"],
            norm["side"],
            norm["order_type"],
            norm["status"],
            norm["mode"],
            norm["shares"],
            norm["price_ref"],
            norm["fill_price"],
            norm["collar_bps"],
            norm["slippage_bps"],
            norm["strategy_id"],
            norm["hypothesis_id"],
            norm["raw_json"],
            norm["created_at_utc"],
            norm["updated_at_utc"],
        ),
    )


def upsert_position(con: sqlite3.Connection, pos: dict[str, Any]) -> None:
    ticker = str(pos.get("ticker", "")).strip().upper()
    currency = str(pos.get("currency") or "USD").strip().upper() or "USD"
    sector = str(pos.get("sector") or "default").strip() or "default"

    shares = _positive_float(pos.get("shares")) or _positive_float(pos.get("qty")) or 0.0
    qty = _positive_float(pos.get("qty"))
    if qty is None:
        qty = shares

    avg_cost_ccy = (
        _positive_float(pos.get("avg_cost_ccy")) or _positive_float(pos.get("entry_price")) or 0.0
    )
    entry_price = _positive_float(pos.get("entry_price")) or avg_cost_ccy
    avg_cost_eur = _positive_float(pos.get("avg_cost_eur"))
    market_price_ccy = _positive_float(pos.get("market_price_ccy")) or _positive_float(
        pos.get("current_price")
    )
    market_value_eur = _positive_float(pos.get("market_value_eur"))
    current_price = market_price_ccy if market_price_ccy is not None else 0.0

    strategy_id = (
        str(pos.get("strategy_id") or pos.get("strategy") or "default").strip() or "default"
    )
    hypothesis_id = str(pos.get("hypothesis_id") or "").strip()
    status = str(pos.get("status") or ("OPEN" if shares > 0 else "")).strip()

    now_utc = _utc_now_iso()
    updated_at_utc = str(pos.get("updated_at_utc") or now_utc).strip() or now_utc
    raw_json = json.dumps(pos, sort_keys=True, default=str)
    source_hash = str(pos.get("source_hash") or "").strip() or _compute_source_hash(pos)

    con.execute(
        """
        INSERT INTO positions (
            ticker, currency, sector, shares, avg_cost_ccy, avg_cost_eur,
            market_price_ccy, market_value_eur, strategy_id, hypothesis_id,
            updated_at_utc, source_hash, qty, entry_price, current_price,
            status, raw_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ticker) DO UPDATE SET
            currency = CASE WHEN excluded.currency != '' THEN excluded.currency ELSE positions.currency END,
            sector = CASE WHEN excluded.sector != 'default' THEN excluded.sector ELSE positions.sector END,
            shares = CASE WHEN excluded.shares > 0 THEN excluded.shares ELSE positions.shares END,
            avg_cost_ccy = CASE WHEN excluded.avg_cost_ccy > 0 THEN excluded.avg_cost_ccy ELSE positions.avg_cost_ccy END,
            avg_cost_eur = COALESCE(excluded.avg_cost_eur, positions.avg_cost_eur),
            market_price_ccy = COALESCE(excluded.market_price_ccy, positions.market_price_ccy),
            market_value_eur = COALESCE(excluded.market_value_eur, positions.market_value_eur),
            strategy_id = CASE WHEN UPPER(TRIM(COALESCE(excluded.strategy_id, ''))) IN ('', 'DEFAULT', 'UNATTRIBUTED') THEN positions.strategy_id ELSE excluded.strategy_id END,
            hypothesis_id = CASE
                WHEN excluded.hypothesis_id != '' THEN excluded.hypothesis_id
                ELSE positions.hypothesis_id
            END,
            updated_at_utc = excluded.updated_at_utc,
            source_hash = excluded.source_hash,
            qty = CASE WHEN excluded.qty > 0 THEN excluded.qty ELSE positions.qty END,
            entry_price = CASE WHEN excluded.entry_price > 0 THEN excluded.entry_price ELSE positions.entry_price END,
            current_price = CASE WHEN excluded.current_price > 0 THEN excluded.current_price ELSE positions.current_price END,
            status = CASE WHEN excluded.status != '' THEN excluded.status ELSE positions.status END,
            raw_json = excluded.raw_json
        """,
        (
            ticker,
            currency,
            sector,
            shares,
            avg_cost_ccy,
            avg_cost_eur,
            market_price_ccy,
            market_value_eur,
            strategy_id,
            hypothesis_id,
            updated_at_utc,
            source_hash,
            qty,
            entry_price,
            current_price,
            status,
            raw_json,
        ),
    )

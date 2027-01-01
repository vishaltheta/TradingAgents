import argparse
import json

# --- BEGIN TCA_EXECUTED_ORDERS_ENRICHMENT ---
import json as _tca_json
import os
import pathlib
import pathlib as _tca_pathlib
import sqlite3
import sys
import uuid
from pathlib import Path

import duckdb


def _tca_to_float(val):
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if out == out else None
    except (TypeError, ValueError):
        return None

def _tca_load_order_index(root_dir):
    """Index executed_orders.json by idempotency_key and (run_date, ticker, side)."""
    root = _tca_pathlib.Path(root_dir)
    orders_path = root / "executed_orders.json"
    by_key = {}
    by_tuple = {}
    if not orders_path.exists():
        return by_key, by_tuple
    try:
        data = _tca_json.loads(orders_path.read_text(encoding="utf-8"))
    except Exception:
        return by_key, by_tuple

    if isinstance(data, dict):
        ord_obj = data.get("orders") or data.get("executed_orders") or []
        if isinstance(ord_obj, dict):
            records = [
                {"idempotency_key": k, **(v if isinstance(v, dict) else {})}
                for k, v in ord_obj.items()
            ]
        else:
            records = ord_obj
    elif isinstance(data, list):
        records = data
    else:
        records = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        idem = str(rec.get("idempotency_key") or "").strip()
        ticker = str(rec.get("ticker") or rec.get("symbol") or "").strip().upper()
        side = str(rec.get("side") or "").strip().upper()
        run_date = str(rec.get("run_date") or (idem.split(":")[0] if ":" in idem else "")).strip()
        if idem and idem not in by_key:
            by_key[idem] = rec
        tup = (run_date, ticker, side)
        if ticker and tup not in by_tuple:
            by_tuple[tup] = rec
    return by_key, by_tuple

from urllib.parse import quote


def _resolve_oms_sqlite_path(db_or_root: "Path") -> "Path":
    p = Path(db_or_root)
    if p.is_dir():
        candidate = p / "warehouse" / "oms.sqlite"
        if candidate.exists():
            return candidate
    return p


def _sqlite_ro_uri(db_path: "Path") -> str:
    resolved = _resolve_oms_sqlite_path(db_path).resolve()
    return f"file:{quote(str(resolved), safe='/')}?mode=ro"


def _tca_load_quarantined_keys(db_path: pathlib.Path | str = "warehouse/oms.sqlite") -> dict[str, set]:
    """Load quarantined/archived OMS identifiers and fail closed on SQLite errors.

    Returns:
        {
            "keys": set[str],                 # idempotency_key values from orders if present
            "archive_tuples": set[tuple],    # (run_date, ticker, hypothesis_id, strategy_id)
        }
    """
    p = pathlib.Path(db_path)
    if not p.exists():
        raise RuntimeError(f"fail-closed: OMS database missing at {p}")

    keys: set[str] = set()
    archive_tuples: set[tuple[str, str, str, str]] = set()

    try:
        p = _resolve_oms_sqlite_path(p)
        con = sqlite3.connect(_sqlite_ro_uri(p), uri=True)
        try:
            tables = {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }

            if "orders" in tables:
                order_cols = {
                    r[1] for r in con.execute("PRAGMA table_info(orders)").fetchall()
                }
                if "idempotency_key" in order_cols and "quarantine_reason" in order_cols:
                    rows = con.execute(
                        """
                        SELECT idempotency_key
                        FROM orders
                        WHERE quarantine_reason IS NOT NULL
                          AND TRIM(quarantine_reason) != ''
                          AND TRIM(idempotency_key) != ''
                        """
                    ).fetchall()
                    keys.update(str(r[0]).strip() for r in rows if r and r[0])

            if "oms_quarantine_archive" in tables:
                arch_cols = {
                    r[1]
                    for r in con.execute(
                        "PRAGMA table_info(oms_quarantine_archive)"
                    ).fetchall()
                }
                required = {"run_date", "ticker", "hypothesis_id", "strategy_id"}
                if not required.issubset(arch_cols):
                    missing = sorted(required - arch_cols)
                    raise RuntimeError(
                        f"fail-closed: oms_quarantine_archive missing columns {missing}"
                    )
                rows = con.execute(
                    """
                    SELECT
                        COALESCE(run_date, ''),
                        UPPER(COALESCE(ticker, '')),
                        COALESCE(hypothesis_id, ''),
                        COALESCE(strategy_id, '')
                    FROM oms_quarantine_archive
                    """
                ).fetchall()
                for run_date, ticker, hyp_id, strategy_id in rows:
                    archive_tuples.add(
                        (
                            str(run_date).strip(),
                            str(ticker).strip(),
                            str(hyp_id).strip(),
                            str(strategy_id).strip(),
                        )
                    )
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"fail-closed: SQLite error reading quarantine state from {p}: {exc}") from exc

    return {"keys": keys, "archive_tuples": archive_tuples}


def _tca_enrich_fill_row(row, root_dir, order_index=None):
    """Backfill shares, price_ref, fill_price, hypothesis_id, and slippage_bps."""
    if not isinstance(row, dict):
        return row
    if order_index is None:
        order_index = _tca_load_order_index(root_dir)
    by_key, by_tuple = order_index

    idem = str(row.get("idempotency_key") or "").strip()
    ticker = str(row.get("ticker") or row.get("symbol") or "").strip().upper()
    side = str(row.get("side") or "").strip().upper()
    run_date = str(row.get("run_date") or (idem.split(":")[0] if ":" in idem else "")).strip()

    order = by_key.get(idem) or by_tuple.get((run_date, ticker, side)) or {}

    if _tca_to_float(row.get("shares")) is None:
        sh = _tca_to_float(order.get("shares") or order.get("qty") or order.get("filled_qty"))
        if sh is not None:
            row["shares"] = sh

    if _tca_to_float(row.get("price_ref")) is None:
        pr = _tca_to_float(order.get("price_ref") or order.get("ref_price") or order.get("limit_price"))
        if pr is not None:
            row["price_ref"] = pr

    if _tca_to_float(row.get("fill_price")) is None:
        fp = _tca_to_float(order.get("fill_price") or order.get("avg_fill_price") or order.get("price"))
        if fp is not None:
            row["fill_price"] = fp

    hyp = str(row.get("hypothesis_id") or "").strip()
    if not hyp:
        hyp = str(order.get("hypothesis_id") or order.get("hypothesis") or "").strip()
        if hyp:
            row["hypothesis_id"] = hyp

    # Compute signed slippage_bps ONLY when both prices are positive; never fake 0.0
    slip = _tca_to_float(row.get("slippage_bps"))
    price_ref = _tca_to_float(row.get("price_ref"))
    fill_price = _tca_to_float(row.get("fill_price"))
    if slip is None and price_ref and price_ref > 0 and fill_price and fill_price > 0:
        raw_bps = ((fill_price - price_ref) / price_ref) * 10000.0
        row["slippage_bps"] = -raw_bps if side == "SELL" else raw_bps

    return row
# --- END TCA_EXECUTED_ORDERS_ENRICHMENT ---

def _tca_enrich_rows_in_place(obj, root_dir):
    idx = _tca_load_order_index(root_dir)
    if isinstance(obj, list):
        for r in obj:
            if isinstance(r, dict):
                _tca_enrich_fill_row(r, root_dir, idx)
    elif isinstance(obj, dict):
        for k in ("rows", "records", "fills", "data"):
            if isinstance(obj.get(k), list):
                for r in obj[k]:
                    if isinstance(r, dict):
                        _tca_enrich_fill_row(r, root_dir, idx)


ROOT = pathlib.Path("/Users/vishalsharma/TradingAgents")


def _extract_rows(journal_path: pathlib.Path, run_date: str) -> list[dict]:
    rows: list[dict] = []
    if not journal_path.exists():
        return rows

    with journal_path.open("r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                print(f"WARN: skipping malformed JSON at {journal_path}:{line_no}", file=sys.stderr)
                continue

            event_type = str(ev.get("event_type") or ev.get("type") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            status = str(payload.get("status") or "")

            # Match OMS fill / reconciliation events without pulling GUARD_EVALUATED or ORDER_BLOCKED
            if event_type not in {"RECONCILED", "ORDER_FILLED", "FILL"} and status != "FILLED":
                continue

            idem_key = str(ev.get("idempotency_key") or payload.get("idempotency_key") or "")
            ticker = str(payload.get("ticker") or ev.get("ticker") or "")
            side = str(payload.get("side") or ev.get("side") or "")

            # Fallback: parse YYYY-MM-DD:TICKER:SIDE:HASH if payload omits ticker/side
            if (not ticker or not side) and ":" in idem_key:
                parts = idem_key.split(":")
                if len(parts) >= 3:
                    ticker = ticker or parts[1]
                    side = side or parts[2]

            def _to_float(val):
                try:
                    return float(val) if val is not None and val != "" else None
                except (TypeError, ValueError):
                    return None

            price_ref = _to_float(payload.get("price_ref"))
            fill_price = _to_float(payload.get("fill_price") or payload.get("price"))
            slippage_bps = _to_float(payload.get("slippage_bps"))
            if slippage_bps is None and price_ref and fill_price:
                slippage_bps = round(((fill_price - price_ref) / price_ref) * 10000.0, 4)

            rows.append(
                {
                    "run_date": str(ev.get("run_date") or run_date),
                    "ts_utc": str(ev.get("ts") or ev.get("ts_utc") or ""),
                    "event_type": event_type,
                    "idempotency_key": idem_key,
                    "ticker": ticker,
                    "side": side,
                    "shares": _to_float(payload.get("shares")),
                    "price_ref": price_ref,
                    "fill_price": fill_price,
                    "slippage_bps": slippage_bps,
                    "mode": str(payload.get("mode") or "PAPER"),
                    "strategy_id": str(payload.get("strategy_id") or "default"),
                    "hypothesis_id": str(payload.get("hypothesis_id") or ""),
                    "status": status or "FILLED",
                }
            )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Export JSONL journal fills to Parquet partition.")
    parser.add_argument("run_date", nargs="?", default="2026-12-22", help="Run date YYYY-MM-DD")
    parser.add_argument("--root", default=str(ROOT), help="Repo root path")
    args = parser.parse_args()

    root = pathlib.Path(args.root)
    journal_path = root / "logs" / f"events_{args.run_date}.jsonl"
    out_dir = root / "warehouse" / "tca_fills" / f"run_date={args.run_date}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "fills.parquet"

    rows = _extract_rows(journal_path, args.run_date)
    _tca_enrich_rows_in_place(rows, root)
    quarantine_state = _tca_load_quarantined_keys(root / "warehouse" / "oms.sqlite")
    q_keys = quarantine_state.get("keys") or set()
    q_archives = quarantine_state.get("archive_tuples") or set()
    if q_keys or q_archives:
        before = len(rows)
        def _is_quarantined(row: dict) -> bool:
            idem = str(row.get("idempotency_key") or "").strip()
            if idem and idem in q_keys:
                return True
            run_date = str(row.get("run_date") or "").strip()
            ticker = str(row.get("ticker") or "").strip().upper()
            hyp = str(row.get("hypothesis_id") or "").strip()
            strategy = str(row.get("strategy_id") or "default").strip()
            return (run_date, ticker, hyp, strategy) in q_archives
        rows = [r for r in rows if not _is_quarantined(r)]
        skipped = before - len(rows)
        if skipped:
            print(f"FILTER: skipped {skipped} quarantined fill row(s) for {args.run_date}")
    if not rows:
        print(f"SKIP: no fill records in {journal_path}")
        return 0

    tmp_jsonl = out_dir / f".fills.{uuid.uuid4().hex}.jsonl"
    tmp_parquet = out_dir / f".fills.{uuid.uuid4().hex}.parquet"

    try:
        with tmp_jsonl.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

        con = duckdb.connect(":memory:")
        con.execute(
            f"""
            COPY (
                SELECT
                    CAST(run_date AS DATE) AS run_date,
                    ts_utc,
                    event_type,
                    idempotency_key,
                    ticker,
                    side,
                    CAST(shares AS DOUBLE) AS shares,
                    CAST(price_ref AS DOUBLE) AS price_ref,
                    CAST(fill_price AS DOUBLE) AS fill_price,
                    CAST(slippage_bps AS DOUBLE) AS slippage_bps,
                    mode,
                    strategy_id,
                    hypothesis_id,
                    status
                FROM read_json_auto('{tmp_jsonl}')
            ) TO '{tmp_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD);
            """
        )

        # fsync the resulting parquet file before atomic replace
        with tmp_parquet.open("rb") as pf:
            os.fsync(pf.fileno())
        os.replace(tmp_parquet, out_file)
    finally:
        for p in (tmp_jsonl, tmp_parquet):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    print(f"Wrote {len(rows)} fill rows -> {out_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

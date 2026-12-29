import json
import os
import pathlib
import shutil
import sys
import time
import uuid


def acquire_lock(target: pathlib.Path, timeout_s: float = 5.0) -> pathlib.Path:
    lock_dir = pathlib.Path(f"{target}.lock")
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            lock_dir.mkdir(mode=0o700, exist_ok=False)
            return lock_dir
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Ledger lock timeout: {lock_dir}") from None
            time.sleep(0.05)


def atomic_write_json(target: pathlib.Path, data: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_dir = acquire_lock(target)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
        with tmp_path.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
        backup = target.with_name(f"{target.stem}.last_good.json")
        shutil.copy2(target, backup)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        shutil.rmtree(lock_dir, ignore_errors=True)


def load_json(target: pathlib.Path, default: dict) -> dict:
    if not target.exists():
        return json.loads(json.dumps(default))
    return json.loads(target.read_text(encoding="utf-8"))



def normalize_positions_doc(raw) -> dict:
    if isinstance(raw, dict):
        pos = raw.get("positions")
        if isinstance(pos, dict):
            doc = dict(raw)
            doc["positions"] = dict(pos)
            return doc
        if isinstance(pos, list):
            converted = {}
            for item in pos:
                if isinstance(item, dict) and item.get("ticker"):
                    t = str(item["ticker"]).upper()
                    converted[t] = dict(item)
            doc = dict(raw)
            doc["positions"] = converted
            return doc
    if isinstance(raw, list):
        converted = {}
        for item in raw:
            if isinstance(item, dict) and item.get("ticker"):
                t = str(item["ticker"]).upper()
                converted[t] = dict(item)
        return {"positions": converted}
    return {"positions": {}}


def normalize_orders_doc(raw) -> dict:
    if isinstance(raw, dict):
        orders = raw.get("orders")
        if isinstance(orders, dict):
            doc = dict(raw)
            doc["orders"] = dict(orders)
            return doc
        if isinstance(orders, list):
            converted = {}
            for idx, item in enumerate(orders):
                if isinstance(item, dict):
                    k = item.get("idempotency_key") or item.get("order_id") or f"row_{idx}"
                    converted[str(k)] = dict(item)
            doc = dict(raw)
            doc["orders"] = converted
            return doc
    if isinstance(raw, list):
        converted = {}
        for idx, item in enumerate(raw):
            if isinstance(item, dict):
                k = item.get("idempotency_key") or item.get("order_id") or f"row_{idx}"
                converted[str(k)] = dict(item)
        return {"orders": converted}
    return {"orders": {}}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] != "apply_fill":
        raise SystemExit("Usage: ledger_apply.py apply_fill <root> <run_date> <idem_key> <ticker> <side> <shares> <fill_price> <mode> <max_slots>")

    root = pathlib.Path(sys.argv[2])
    run_date = sys.argv[3]
    idem_key = sys.argv[4]
    ticker = sys.argv[5].upper()
    side = sys.argv[6].upper()
    shares = int(sys.argv[7])
    fill_price = float(sys.argv[8])
    mode = sys.argv[9]
    max_slots = int(sys.argv[10])

    if mode != "PAPER":
        raise SystemExit(f"Refusing non-PAPER ledger mutation: {mode}")

    positions_path = root / "open_positions.json"
    orders_path = root / "executed_orders.json"

    positions_doc = normalize_positions_doc(load_json(positions_path, {"positions": {}}))
    orders_doc = normalize_orders_doc(load_json(orders_path, {"orders": {}}))

    orders = orders_doc["orders"]
    if idem_key in orders and orders[idem_key].get("state") == "FILLED":
        print(json.dumps({"status": "IDEMPOTENT_SKIP", "idempotency_key": idem_key}))
        return

    positions = positions_doc["positions"]
    if side == "BUY" and ticker not in positions and len(positions) >= max_slots:
        print(json.dumps({"status": "BLOCKED_CAPACITY", "slots_used": len(positions), "max_slots": max_slots}))
        return

    if side == "BUY":
        cur = positions.get(ticker, {})
        cur_shares = int(
            cur.get("shares")
            if cur.get("shares") is not None
            else cur.get("quantity")
            if cur.get("quantity") is not None
            else cur.get("qty")
            or 0
        )
        cur_avg = float(
            cur.get("avg_cost")
            if cur.get("avg_cost") is not None
            else cur.get("avg_price")
            if cur.get("avg_price") is not None
            else cur.get("entry_price")
            or 0.0
        )
        new_shares = cur_shares + shares
        new_avg = (
            ((cur_shares * cur_avg) + (shares * fill_price)) / new_shares
            if new_shares > 0
            else 0.0
        )
        positions[ticker] = {
            "shares": new_shares,
            "avg_cost": round(new_avg, 6),
            "updated_run_date": run_date,
            "mode": mode,
        }
    elif side == "SELL" and ticker in positions:
        cur = positions[ticker]
        cur_shares = int(
            cur.get("shares")
            if cur.get("shares") is not None
            else cur.get("quantity")
            if cur.get("quantity") is not None
            else cur.get("qty")
            or 0
        )
        rem = cur_shares - shares
        if rem <= 0:
            positions.pop(ticker)
        else:
            cur["shares"] = rem
            cur["updated_run_date"] = run_date

    orders[idem_key] = {
        "idempotency_key": idem_key,
        "run_date": run_date,
        "ticker": ticker,
        "side": side,
        "shares": shares,
        "fill_price": fill_price,
        "state": "FILLED",
        "mode": mode,
    }

    positions_doc["as_of_run_date"] = run_date
    orders_doc["as_of_run_date"] = run_date

    atomic_write_json(positions_path, positions_doc)
    atomic_write_json(orders_path, orders_doc)

    print(json.dumps({"status": "FILLED", "idempotency_key": idem_key, "open_slots": len(positions)}))


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
set -euo pipefail

ROOT="${LEDGER_ROOT:-/Users/vishalsharma/TradingAgents}"
PYTHON_BIN="${LEDGER_PYTHON:-/opt/anaconda3/bin/python}"
RUN_DATE="${1:-$(TZ=Europe/Berlin date +%F)}"
MAX_SLOTS="${2:-5}"

"$PYTHON_BIN" - "$ROOT" "$RUN_DATE" "$MAX_SLOTS" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
run_date = sys.argv[2]
max_slots = int(sys.argv[3])

pos_path = root / "open_positions.json"
ord_path = root / "executed_orders.json"
guard_path = root / "live_guard_status.json"
journal_path = root / "logs" / f"events_{run_date}.jsonl"

def load_json(p: pathlib.Path):
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))

pos_doc = load_json(pos_path)
ord_doc = load_json(ord_path)
guard_doc = load_json(guard_path)

errors = []
warnings = []

if pos_doc is None:
    errors.append("MISSING open_positions.json")
    open_count = 0
else:
    if isinstance(pos_doc, dict) and isinstance(pos_doc.get("positions"), dict):
        open_count = len(pos_doc["positions"])
    elif isinstance(pos_doc, list):
        open_count = len(pos_doc)
        warnings.append("open_positions.json is still a root list (expected normalized positions dict)")
    else:
        errors.append("INVALID open_positions.json structure")
        open_count = 0

if ord_doc is None:
    warnings.append("MISSING executed_orders.json")
    order_count = 0
elif isinstance(ord_doc, dict) and isinstance(ord_doc.get("orders"), dict):
    order_count = len(ord_doc["orders"])
elif isinstance(ord_doc, dict):
    order_count = len(ord_doc)
else:
    errors.append("INVALID executed_orders.json structure")
    order_count = 0

if open_count > max_slots:
    errors.append(f"SLOT_CAP_EXCEEDED: {open_count}/{max_slots}")

if isinstance(guard_doc, dict):
    if guard_doc.get("kill_switch_tripped") is True:
        errors.append("KILL_SWITCH_TRIPPED in live_guard_status.json")
else:
    warnings.append("live_guard_status.json missing or non-dict")

journal_events = 0
if journal_path.exists():
    journal_events = sum(1 for ln in journal_path.read_text(encoding="utf-8").splitlines() if ln.strip())
else:
    warnings.append(f"No journal file yet for {run_date}")

print(f"RUN_DATE={run_date} OPEN_SLOTS={open_count}/{max_slots} ORDERS={order_count} JOURNAL_EVENTS={journal_events}")
for w in warnings:
    print(f"WARN: {w}")
for e in errors:
    print(f"ERR:  {e}", file=sys.stderr)

sys.exit(1 if errors else 0)
PY

if [ -f "${ROOT}/logs/events_${RUN_DATE}.jsonl" ]; then
  "${ROOT}/logs/verify_journal.sh" "$RUN_DATE"
fi

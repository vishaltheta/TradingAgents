#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${REPO_DIR:-/Users/vishalsharma/TradingAgents}"
POSITIONS_FILE="${POSITIONS_FILE:-open_positions.json}"
OMS_DB="${OMS_DB:-warehouse/oms.sqlite}"
HEARTBEAT_LOG="${HEARTBEAT_LOG:-logs/pipeline.log}"
MAX_DEADMAN_HOURS="${MAX_DEADMAN_HOURS:-30}"
SEND_OK_DIGEST="${SEND_OK_DIGEST:-1}"

cd "$REPO_DIR"

REPORT="$("${PYTHON_BIN:-/opt/anaconda3/bin/python}" - "$POSITIONS_FILE" "$OMS_DB" "$HEARTBEAT_LOG" "$MAX_DEADMAN_HOURS" <<'PY'
import datetime as dt
import json
import math
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

pos_path, db_path, hb_path, max_h_str = sys.argv[1:5]
max_hours = float(max_h_str)
issues = []
lines = []

# 1. Dead-man check on heartbeat log
hb = Path(hb_path)
if not hb.exists():
    issues.append(f"DEADMAN: missing heartbeat log {hb_path}")
else:
    age_h = (dt.datetime.now(dt.timezone.utc).timestamp() - os.path.getmtime(hb)) / 3600.0
    lines.append(f"heartbeat_age_h={age_h:.1f} (max={max_hours:.0f})")
    if age_h > max_hours:
        issues.append(f"DEADMAN: {hb_path} stale ({age_h:.1f}h > {max_hours:.0f}h)")

# 2. Load JSON positions
with open(pos_path, "r", encoding="utf-8") as f:
    doc = json.load(f)
json_pos = doc.get("positions", {}) if isinstance(doc, dict) else {}
json_syms = {str(k).upper() for k in json_pos.keys()}

# 3. Load SQLite positions (read-only)
uri = f"file:{quote(db_path)}?mode=ro"
con = sqlite3.connect(uri, uri=True)
try:
    cur = con.cursor()
    cols = [r[1] for r in cur.execute("PRAGMA table_info(positions)").fetchall()]
    key_col = "ticker" if "ticker" in cols else ("symbol" if "symbol" in cols else cols[0])
    mark_col = next((c for c in ("current_price", "mark_price", "last_price") if c in cols), None)
    sel = f"{key_col}, {mark_col}" if mark_col else key_col
    rows = cur.execute(f"SELECT {sel} FROM positions").fetchall()
finally:
    con.close()

db_marks = {str(r[0]).upper(): (r[1] if mark_col else None) for r in rows}
db_syms = set(db_marks.keys())

only_json = sorted(json_syms - db_syms)
only_db = sorted(db_syms - json_syms)
lines.append(f"positions json={len(json_syms)} sqlite={len(db_syms)}")

if only_json:
    issues.append(f"ONLY_IN_JSON: {','.join(only_json)}")
if only_db:
    issues.append(f"ONLY_IN_SQLITE: {','.join(only_db)}")

# 4. Mark drift / null checks
mark_diffs = []
for sym in sorted(json_syms & db_syms):
    jm = json_pos[sym].get("current_price")
    dm = db_marks[sym]
    try:
        jf = float(jm) if jm is not None else None
        df = float(dm) if dm is not None else None
    except (TypeError, ValueError):
        mark_diffs.append(f"{sym}: json={jm} db={dm}")
        continue
    if jf is None or df is None or not (math.isfinite(jf) and math.isfinite(df)) or jf <= 0 or df <= 0:
        mark_diffs.append(f"{sym}: INVALID json={jm} db={dm}")
    elif abs(jf - df) > 1e-4:
        mark_diffs.append(f"{sym}: json={jf:.4f} db={df:.4f}")

if mark_diffs:
    issues.append("MARK_DRIFT: " + "; ".join(mark_diffs))

if issues:
    print("STATUS=WARN")
    for item in issues:
        print(item)
else:
    print("STATUS=OK")
for line in lines:
    print(line)
PY
)"

STATUS="$(printf '%s\n' "$REPORT" | head -n1)"
BODY="$(printf '%s\n' "$REPORT" | tail -n +2)"

if [[ "$STATUS" == "STATUS=WARN" ]]; then
  if printf '%s\n' "$BODY" | grep -q '^DEADMAN:'; then
    bash scripts/notify_alert.sh "DEADMAN" "TradingAgents Daily Recon / Heartbeat Alert" "$BODY"
  else
    bash scripts/notify_alert.sh "WARN" "TradingAgents Daily Reconciliation Diff" "$BODY"
  fi
elif [[ "$SEND_OK_DIGEST" == "1" ]]; then
  bash scripts/notify_alert.sh "INFO" "TradingAgents Daily Recon OK" "$BODY"
fi

#!/bin/bash
set -u
LIVE_GUARD_MAX_AGE_HOURS="${LIVE_GUARD_MAX_AGE_HOURS:-72}"

ROOT="/Users/vishalsharma/TradingAgents"
cd "$ROOT" || exit 1

RETENTION_DAYS="${EVENTS_RETENTION_DAYS:-30}"
ARCHIVE_DIR="logs/archive"
mkdir -p "$ARCHIVE_DIR"

# 1. Rotate old events_*.jsonl files by age (compress to logs/archive, prune old archives)
rotated_count=0
while IFS= read -r -d '' f; do
  base="$(basename "$f")"
  gz="${ARCHIVE_DIR}/${base}.gz"
  if gzip -c "$f" > "${gz}.tmp" && mv "${gz}.tmp" "$gz"; then
    rm -f "$f"
    rotated_count=$((rotated_count + 1))
  else
    rm -f "${gz}.tmp"
  fi
done < <(find logs -maxdepth 1 -name 'events_*.jsonl' -type f -mtime +"$RETENTION_DAYS" -print0 2>/dev/null || true)

find "$ARCHIVE_DIR" -name 'events_*.jsonl.gz' -type f -mtime +"$((RETENTION_DAYS * 3))" -delete 2>/dev/null || true

# 2. Emit unified logs/run_summary.json + human-readable healthcheck lines
/opt/anaconda3/bin/python - "$ROOT" "$rotated_count" <<'PY'
import glob
import hashlib
import json
import os
import pathlib
import sqlite3
import sys
import time

root = pathlib.Path(sys.argv[1])
rotated_count = int(sys.argv[2])
now = time.time()

def file_age_hours(path: pathlib.Path):
    if not path.exists():
        return None
    return round((now - path.stat().st_mtime) / 3600.0, 2)

def load_json(path: pathlib.Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None

def sha256_file(path: pathlib.Path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

failures = 0
warnings = 0

# Pipeline RC (preserve existing summary values if present)
summary_path = root / "logs" / "run_summary.json"
prev = load_json(summary_path)
prev = prev if isinstance(prev, dict) else {}

wrapper_rc = os.environ.get("WRAPPER_RC")
if wrapper_rc is not None and wrapper_rc != "":
    try:
        pipeline_rc = int(wrapper_rc)
    except ValueError:
        pipeline_rc = prev.get("pipeline_rc", prev.get("wrapper_rc", 1))
else:
    pipeline_rc = prev.get("pipeline_rc", prev.get("wrapper_rc", 0))

# Journal hash status (latest events_*.jsonl + manifest check if present)
event_files = sorted(root.glob("logs/events_*.jsonl"))
latest_journal = event_files[-1] if event_files else None
journal_info = {
    "path": str(latest_journal.relative_to(root)) if latest_journal else None,
    "exists": bool(latest_journal),
    "sha256": sha256_file(latest_journal) if latest_journal else None,
    "status": "OK" if latest_journal else "MISSING",
    "rotated_files": rotated_count,
    "retention_days": int(os.environ.get("EVENTS_RETENTION_DAYS", "30")),
}
manifest_path = root / "logs" / "journal_hashes.json"
manifest = load_json(manifest_path)
if latest_journal and isinstance(manifest, dict):
    expected = manifest.get(latest_journal.name)
    if expected and expected != journal_info["sha256"]:
        journal_info["status"] = "MISMATCH"
        failures += 1
        print(f"[FAIL] journal hash mismatch for {latest_journal.name}")
    else:
        print(f"[OK]   journal {latest_journal.name} sha256={journal_info['sha256'][:12]}...")
elif latest_journal:
    print(f"[OK]   journal {latest_journal.name} sha256={journal_info['sha256'][:12]}...")
else:
    warnings += 1
    print("[WARN] no logs/events_*.jsonl found")

# Guard state
guard_path = root / "live_guard_status.json"
guard = load_json(guard_path)
try:
    guard_max_age_hours = float(os.environ.get("LIVE_GUARD_MAX_AGE_HOURS", "72"))
except (TypeError, ValueError):
    guard_max_age_hours = 72.0
guard_age = file_age_hours(guard_path)
guard_stale = (
    isinstance(guard, dict)
    and guard_age is not None
    and guard_age > guard_max_age_hours
)
guard_state = {
    "exists": isinstance(guard, dict),
    "age_hours": guard_age,
    "max_age_hours": guard_max_age_hours,
    "stale": guard_stale,
    "kill_switch_tripped": guard.get("kill_switch_tripped") if isinstance(guard, dict) else None,
    "allow_new_entries": guard.get("allow_new_entries") if isinstance(guard, dict) else None,
}
if not guard_state["exists"]:
    failures += 1
    print("[FAIL] live_guard_status.json missing/invalid")
else:
    print(
        f"[OK]   live_guard_status.json (age={guard_state['age_hours']}h) "
        f"kill_switch_tripped={guard_state['kill_switch_tripped']} allow_new_entries={guard_state['allow_new_entries']}"
    )
    if guard_stale:
        warnings += 1
        print(
            f"[WARN] live_guard_status.json age={guard_age}h exceeds "
            f"LIVE_GUARD_MAX_AGE_HOURS={guard_max_age_hours:g}h"
        )

# Correlations age & ticker count
corr_path = root / "risk" / "correlations.json"
corr = load_json(corr_path)
tickers = []
if isinstance(corr, dict):
    if isinstance(corr.get("tickers"), list):
        tickers = corr["tickers"]
    elif isinstance(corr.get("matrix"), dict):
        tickers = list(corr["matrix"].keys())
    elif isinstance(corr.get("correlations"), dict):
        tickers = list(corr["correlations"].keys())
    elif isinstance(corr.get("pairs"), dict):
        seen = set()
        for pair_key, entry in corr["pairs"].items():
            parts = str(pair_key).split("__", 1)
            if len(parts) == 2 and all(parts):
                seen.update(parts)
            elif isinstance(entry, dict):
                for k in ("ticker_a", "ticker_b"):
                    if entry.get(k):
                        seen.add(str(entry[k]))
        tickers = sorted(seen)
corr_state = {
    "exists": isinstance(corr, dict),
    "age_hours": file_age_hours(corr_path),
    "ticker_count": len(tickers),
}
if not corr_state["exists"]:
    warnings += 1
    print("[WARN] risk/correlations.json missing/invalid")
elif corr_state["ticker_count"] == 0:
    warnings += 1
    print(f"[OK]   risk/correlations.json (age={corr_state['age_hours']}h)")
    print("[WARN] correlations pairs ticker_count=0")
else:
    print(f"[OK]   risk/correlations.json (age={corr_state['age_hours']}h) ticker_count={corr_state['ticker_count']}")

# TCA fills row count (DuckDB if installed, else 0 fallback)
parquet_files = sorted(glob.glob(str(root / "warehouse" / "tca_fills" / "run_date=*" / "fills.parquet")))
tca_rows = 0
if parquet_files:
    try:
        import duckdb
        con = duckdb.connect(":memory:")
        tca_rows = con.execute(
            "SELECT COUNT(*) FROM read_parquet(?)", [parquet_files]
        ).fetchone()[0]
        con.close()
    except Exception:
        tca_rows = -1
print(f"[OK]   warehouse/tca_fills partitions={len(parquet_files)} total_rows={tca_rows}")

# SQLite WAL counts (best-effort)
oms_path = root / "warehouse" / "oms.sqlite"
oms_info = {"exists": oms_path.exists(), "journal_mode": None, "counts": {}}
if oms_path.exists():
    try:
        con = sqlite3.connect(f"file:{oms_path}?mode=ro", uri=True, timeout=5.0)
        oms_info["journal_mode"] = con.execute("PRAGMA journal_mode;").fetchone()[0]
        for tbl in ("positions", "orders", "guard_snapshots", "migration_audit"):
            try:
                oms_info["counts"][tbl] = con.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()[0]
            except sqlite3.Error:
                pass
        con.close()
        print(f"[OK]   warehouse/oms.sqlite journal_mode={oms_info['journal_mode']} counts={oms_info['counts']}")
    except sqlite3.Error as exc:
        warnings += 1
        print(f"[WARN] oms.sqlite read error: {exc}")

summary = {
    "updated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "pipeline_rc": pipeline_rc,
    "wrapper_rc": pipeline_rc,
    "exit_taxonomy": {0: "OK", 1: "ERROR_OR_BLOCK", 2: "CAPACITY_SKIP"}.get(pipeline_rc, "ERROR_OR_BLOCK"),
    "journal": journal_info,
    "guard": guard_state,
    "correlations": corr_state,
    "tca_fills": {
        "partitions": len(parquet_files),
        "total_rows": tca_rows,
    },
    "oms_sqlite": oms_info,
    "healthcheck": {
        "failures": failures,
        "warnings": warnings,
        "status": "FAIL" if failures else ("WARN" if warnings else "OK"),
    },
}

tmp = summary_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, summary_path)

status = summary["healthcheck"]["status"]
print(f"SUMMARY: {status} (failures={failures}, warnings={warnings})")
sys.exit(1 if failures else 0)
PY

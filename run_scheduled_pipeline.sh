#!/bin/bash

rotate_launchd_logs() {
  local log_dir="${1:-/Users/vishalsharma/TradingAgents/logs}"
  local max_bytes="${2:-10485760}"   # 10 MiB
  local keep="${3:-7}"
  local stamp src archive size removed_count old_archive

  stamp="$(date -u +%Y%m%dT%H%M%SZ)"

  for src in \
    "${log_dir}/pipeline.launchd.out.log" \
    "${log_dir}/pipeline.launchd.err.log" \
    "${log_dir}/phase3.launchd.out.log" \
    "${log_dir}/phase3.launchd.err.log"
  do
    [ -f "$src" ] || continue
    size="$(stat -f%z "$src" 2>/dev/null || echo 0)"
    [ "$size" -ge "$max_bytes" ] || continue

    archive="${src}.${stamp}"
    cp -p "$src" "$archive" && : > "$src"
    gzip -f "$archive" 2>/dev/null || true

    removed_count=0
    while IFS= read -r old_archive; do
      [ -n "$old_archive" ] || continue
      removed_count=$((removed_count + 1))
      if [ "$removed_count" -gt "$keep" ]; then
        rm -f -- "$old_archive"
      fi
    done < <(ls -1t "${src}".*.gz 2>/dev/null || true)
  done
}

rotate_launchd_logs "/Users/vishalsharma/TradingAgents/logs" 10485760 7

set -u

ROOT="/Users/vishalsharma/TradingAgents"
cd "$ROOT" || exit 1

# --- LAUNCHD_P2_PREFLIGHT_GATE ---
_PREFLIGHT_TS="$(date +%Y%m%d_%H%M%S)"
_PREFLIGHT_BAK_DIR="backups/launchd"
mkdir -p "${_PREFLIGHT_BAK_DIR}"
for _pl in \
  "${HOME}/Library/LaunchAgents/com.tradingagents.phase3.pipeline.plist" \
  "${HOME}/Library/LaunchAgents/com.tradingagents.pipeline.plist" \
  "${HOME}/Library/LaunchAgents/com.tradingagents.watchdog.plist" \
  "${HOME}/Library/LaunchAgents/com.vishalsharma.tradingagents.plist"; do
  if [ -f "${_pl}" ]; then
    cp -p "${_pl}" "${_PREFLIGHT_BAK_DIR}/$(basename "${_pl}").bak.${_PREFLIGHT_TS}"
    plutil -lint "${_pl}" >/dev/null
  fi
done
export ENABLE_PAPER_EXEC="${ENABLE_PAPER_EXEC:-0}"
if [ -f "scripts/smoke_p1_contracts.py" ]; then
  python3 "scripts/smoke_p1_contracts.py"
fi
# --- END LAUNCHD_P2_PREFLIGHT_GATE ---

RC_OK=0
RC_ERROR=1
RC_CAPACITY_SKIP=2

ta_classify_capacity_skip() {
  local summary_file="${1:-logs/run_summary.json}"
  local plan_file="${2:-logs/broker_routing_plan.json}"
  /opt/anaconda3/bin/python - "$summary_file" "$plan_file" <<'PY'
import json, pathlib, sys

def load_json(path_str):
    p = pathlib.Path(path_str)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None

summary = load_json(sys.argv[1])
plan = load_json(sys.argv[2])

if isinstance(summary, dict):
    reason = str(summary.get("reason_code") or summary.get("skip_reason") or "").upper()
    if reason in {"CAPACITY_SKIP", "ADJUSTED_SHARES_ZERO", "NO_CAPACITY"}:
        sys.exit(0)
    if str(summary.get("status") or "").upper() == "SKIP_CAPACITY":
        sys.exit(0)

import time

plan_path = pathlib.Path(sys.argv[2])
max_plan_age_sec = 3600  # reject routing plans older than 1 hour relative to now/summary

plan_is_fresh = False
if plan_path.exists():
    plan_mtime = plan_path.stat().st_mtime
    summary_ts = None
    if isinstance(summary, dict) and summary.get("timestamp_utc") is not None:
        try:
            summary_ts = float(summary["timestamp_utc"])
        except (TypeError, ValueError):
            summary_ts = None

    if summary_ts is not None:
        # Must be written during/after the current run summary window (60s clock/write skew tolerance)
        plan_is_fresh = plan_mtime >= (summary_ts - 60.0)
    else:
        plan_is_fresh = (time.time() - plan_mtime) <= max_plan_age_sec

if plan_is_fresh and isinstance(plan, dict):
    routed = plan.get("routed_count")
    skipped = plan.get("skipped_count")
    reasons = json.dumps(plan).lower()
    if routed == 0 and isinstance(skipped, int) and skipped > 0 and "adjusted_shares_zero" in reasons:
        sys.exit(0)

sys.exit(1)
PY
}

ta_finalize_rc() {
  local raw_rc="${1:-0}"
  local final_rc="$RC_ERROR"

  if [ "$raw_rc" -eq 2 ]; then
    final_rc="$RC_CAPACITY_SKIP"
  elif [ "$raw_rc" -eq 0 ] && ta_classify_capacity_skip "logs/run_summary.json" "logs/broker_routing_plan.json"; then
    final_rc="$RC_CAPACITY_SKIP"
  elif [ "$raw_rc" -eq 0 ]; then
    final_rc="$RC_OK"
  else
    final_rc="$RC_ERROR"
  fi

  export WRAPPER_RC="$final_rc"
  if [ -d logs ]; then
    /opt/anaconda3/bin/python - "$final_rc" "$raw_rc" <<'PY'
import json, pathlib, sys, time

final_rc = int(sys.argv[1])
raw_rc = int(sys.argv[2])
p = pathlib.Path("logs/run_summary.json")
data = {}
if p.exists():
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        data = {}

data["wrapper_rc"] = final_rc
data["raw_rc"] = raw_rc
data["exit_taxonomy"] = {0: "OK", 1: "ERROR_OR_BLOCK", 2: "CAPACITY_SKIP"}.get(final_rc, "ERROR_OR_BLOCK")
data["updated_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

tmp = pathlib.Path("logs/.run_summary.json.tmp")
tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
tmp.replace(p)
PY
  fi

  return "$final_rc"
}

# Refresh pairwise correlations (non-blocking; atomic write inside script)
if [ -f risk/build_correlations.py ]; then
  if ! python3 risk/build_correlations.py --root "$PWD" --out risk/correlations.json --min-overlap-obs 20; then
    echo "[WARN] build_correlations.py failed (continuing scheduled pipeline)" >&2
  fi
fi
./logs/healthcheck.sh
HC_RC=$?
if [ "$HC_RC" -ne 0 ]; then
  ta_finalize_rc "$RC_ERROR"
  exit $?
fi

ta_finalize_rc "$RC_OK"
exit $?

# --- Hardened run_summary.json & 0/1/2 exit contract ---
_write_run_summary() {
  local rc="${1:-0}"
  mkdir -p logs
  /opt/anaconda3/bin/python - "$rc" <<'PY'
import json, os, sys, time
from pathlib import Path

rc = int(sys.argv[1])
logs = Path("logs")
def age_h(name: str):
    p = logs / name
    return round((time.time() - p.stat().st_mtime) / 3600.0, 2) if p.exists() else None

fail_log = logs / "alert_guard_failures.log"
fail_lines = sum(1 for _ in fail_log.open(encoding="utf-8", errors="replace")) if fail_log.exists() else 0

out_path = logs / "run_summary.json"
summary = {}
if out_path.exists():
    try:
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            summary = loaded
    except Exception:
        summary = {}

summary.update({
    "ts_epoch": int(time.time()),
    "rc": rc,
    "wrapper_rc": rc,
    "exit_taxonomy": {0: "OK", 1: "ERROR_OR_BLOCK", 2: "CAPACITY_SKIP"}.get(rc, "ERROR_OR_BLOCK"),
    "updated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "tz": os.environ.get("TZ", "unset"),
    "enable_paper_exec": os.environ.get("ENABLE_PAPER_EXEC", "0"),
    "broker_routing_plan_age_h": age_h("broker_routing_plan.json"),
    "tca_feedback_report_age_h": age_h("tca_feedback_report.json"),
    "alert_guard_failure_lines": fail_lines,
})
tmp = logs / ".run_summary.json.tmp"
tmp.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
os.replace(tmp, out_path)
PY
}
_RUN_SUMMARY_WRITTEN=0
_on_exit() {
  local _rc=$?
  if [ "${_RUN_SUMMARY_WRITTEN:-0}" -eq 0 ]; then
    _RUN_SUMMARY_WRITTEN=1
    _write_run_summary "$_rc" || true
  fi
  case "$_rc" in
    0|1|2) exit "$_rc" ;;
    *)     exit 1 ;;
  esac
}
trap _on_exit EXIT

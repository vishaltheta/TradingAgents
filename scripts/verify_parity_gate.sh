#!/usr/bin/env bash
set -euo pipefail

MODE="pipeline"
PREVIEW_FILE="pre_trade_orders_preview.json"
POSITIONS_FILE="open_positions.json"
ROUTER_LOG="logs/broker_router.log"
LLM_SHADOW_LOG="logs/llm_shadow_events.jsonl"
CUTOFF_TS=""
EXPECTED_USED="5"
EXPECTED_CAP="5"
MAX_ROUTER_AGE_HOURS="48"
MAX_LLM_AGE_HOURS="48"

usage() {
  cat >&2 <<'USAGE'
Usage:
  scripts/verify_parity_gate.sh <cutoff_ts_iso_utc> [expected_used] [expected_cap] [max_router_age_hours]
  scripts/verify_parity_gate.sh --llm-only [max_llm_age_hours] [llm_shadow_log]
  scripts/verify_parity_gate.sh --all <cutoff_ts_iso_utc> [expected_used] [expected_cap] [max_router_age_hours] [max_llm_age_hours]

Env overrides:
  PREVIEW_FILE, ROUTER_LOG, LLM_SHADOW_LOG
USAGE
  exit 2
}

if [[ "${1:-}" == "--llm-only" ]]; then
  MODE="llm"
  MAX_LLM_AGE_HOURS="${2:-48}"
  LLM_SHADOW_LOG="${3:-$LLM_SHADOW_LOG}"
elif [[ "${1:-}" == "--all" ]]; then
  MODE="all"
  CUTOFF_TS="${2:-}"
  EXPECTED_USED="${3:-5}"
  EXPECTED_CAP="${4:-5}"
  MAX_ROUTER_AGE_HOURS="${5:-48}"
  MAX_LLM_AGE_HOURS="${6:-48}"
  [[ -n "$CUTOFF_TS" ]] || usage
else
  CUTOFF_TS="${1:-}"
  EXPECTED_USED="${2:-5}"
  EXPECTED_CAP="${3:-5}"
  MAX_ROUTER_AGE_HOURS="${4:-48}"
  [[ -n "$CUTOFF_TS" ]] || usage
fi

command -v jq >/dev/null 2>&1 || { echo "FAIL: jq is required"; exit 1; }

epoch_from_iso_utc() {
  local ts="$1"
  local clean="${ts%.*}"
  clean="${clean%+00:00}"
  clean="${clean%Z}Z"
  date -u -j -f "%Y-%m-%dT%H:%M:%SZ" "$clean" "+%s" 2>/dev/null || echo 0
}

errors=()
warnings=()

check_pipeline_parity() {
  if [[ ! -f "$PREVIEW_FILE" ]]; then
    errors+=("missing preview file: $PREVIEW_FILE")
  else
    local preview_type used orders_expr non_preview pit_leaks
    preview_type="$(jq -r 'type' "$PREVIEW_FILE")"
    if [[ "$preview_type" == "array" ]]; then
      used="$(jq -r 'length' "$PREVIEW_FILE")"
      orders_expr='.'
    else
      used="$(jq -r '.slots.used // (.orders | length) // -1' "$PREVIEW_FILE")"
      orders_expr='.orders // []'
    fi

    if [[ "$used" -ne "$EXPECTED_USED" || "$EXPECTED_CAP" -lt 1 ]]; then
      errors+=("slot state mismatch: used=${used}, expected=${EXPECTED_USED} (cap=${EXPECTED_CAP})")
    fi

    non_preview="$(jq -r "
      [${orders_expr}[]
       | select((.mode // \"\") != \"DRY_RUN_PREVIEW_ONLY\")
       | (.ticker // .symbol // \"UNKNOWN\") + \":\" + (.mode // \"missing\")]
      | join(\",\")
    " "$PREVIEW_FILE")"
    [[ -z "$non_preview" ]] || errors+=("non-preview orders in preview: $non_preview")

    pit_leaks="$(jq -r --arg cutoff "$CUTOFF_TS" "
      [${orders_expr}[]
       | select((.feature_as_of_ts // .cutoff_ts // \"\") != \"\" and ((.feature_as_of_ts // .cutoff_ts) > \$cutoff))
       | (.ticker // .symbol // \"UNKNOWN\")]
      | join(\",\")
    " "$PREVIEW_FILE")"
    [[ -z "$pit_leaks" ]] || errors+=("PIT leak on orders: $pit_leaks")
  fi

if [[ -f "$POSITIONS_FILE" ]]; then
    local stale_marks
    stale_marks="$(jq -r '
      (if type == "object" and (.positions | type == "object") then
         [.positions | to_entries[] | {ticker: .key, mark: .value.current_price}]
       elif type == "array" then
         [.[] | {ticker: (.ticker // .symbol // "UNKNOWN"), mark: .current_price}]
       else
         []
       end)
      | map(select(.mark == null or ((.mark | type) == "number" and .mark <= 0)))
      | map(.ticker + "=" + (.mark | tostring))
      | join(", ")
    ' "$POSITIONS_FILE" 2>/dev/null || true)"
    [[ -z "$stale_marks" ]] || warnings+=("missing/zero current_price in ${POSITIONS_FILE}: ${stale_marks}")
  fi

  if [[ ! -f "$ROUTER_LOG" ]]; then
    errors+=("missing router log: $ROUTER_LOG")
  else
    local last_line last_ts now_epoch last_epoch age_hours
    last_line="$(awk 'NF { line = $0 } END { print line }' "$ROUTER_LOG")"
    if [[ -z "$last_line" ]]; then
      errors+=("router log is empty: $ROUTER_LOG")
    else
      if printf '%s\n' "$last_line" | grep -qE 'ERROR|Traceback|failed in shadow mode'; then
        errors+=("router log error in last line: $last_line")
      fi
      last_ts="$(printf '%s\n' "$last_line" | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z' | head -n 1 || true)"
      if [[ -n "$last_ts" ]]; then
        last_epoch="$(epoch_from_iso_utc "$last_ts")"
        now_epoch="$(date -u "+%s")"
        if (( last_epoch > 0 )); then
          age_hours=$(( (now_epoch - last_epoch) / 3600 ))
          if (( age_hours > MAX_ROUTER_AGE_HOURS )); then
            errors+=("router log is stale (${age_hours}h old, last=${last_ts})")
          fi
        fi
      else
        # Fallback to file mtime if router log line has no ISO timestamp
        local mtime_epoch now_e age_h
        mtime_epoch="$(stat -f "%m" "$ROUTER_LOG" 2>/dev/null || echo 0)"
        now_e="$(date -u "+%s")"
        if (( mtime_epoch > 0 )); then
          age_h=$(( (now_e - mtime_epoch) / 3600 ))
          if (( age_h > MAX_ROUTER_AGE_HOURS )); then
            errors+=("router log mtime is stale (${age_h}h old)")
          fi
        fi
      fi
    fi
  fi
}

check_llm_shadow_freshness() {
  if [[ ! -f "$LLM_SHADOW_LOG" ]]; then
    errors+=("missing LLM shadow log: $LLM_SHADOW_LOG")
    return
  fi

  local last_shadow ts_utc schema_errs last_epoch now_epoch age_hours
  last_shadow="$(awk 'NF { line = $0 } END { print line }' "$LLM_SHADOW_LOG")"
  if [[ -z "$last_shadow" ]]; then
    errors+=("LLM shadow log is empty: $LLM_SHADOW_LOG")
    return
  fi

  ts_utc="$(printf '%s\n' "$last_shadow" | jq -r '.ts_utc // empty')"
  schema_errs="$(printf '%s\n' "$last_shadow" | jq -r '.json_schema_errors // -1')"

  [[ -n "$ts_utc" ]] || errors+=("missing ts_utc in LLM shadow log")
  [[ "$schema_errs" -eq 0 ]] || errors+=("LLM shadow json_schema_errors != 0: ${schema_errs}")

  if [[ -n "$ts_utc" ]]; then
    last_epoch="$(epoch_from_iso_utc "$ts_utc")"
    now_epoch="$(date -u "+%s")"
    if (( last_epoch > 0 )); then
      age_hours=$(( (now_epoch - last_epoch) / 3600 ))
      if (( age_hours > MAX_LLM_AGE_HOURS )); then
        errors+=("LLM shadow log is stale (${age_hours}h old, last ts_utc=${ts_utc})")
      fi
    fi
  fi
}

case "$MODE" in
  pipeline)
    check_pipeline_parity
    ;;
  llm)
    check_llm_shadow_freshness
    ;;
  all)
    check_pipeline_parity
    check_llm_shadow_freshness
    ;;
esac

if (( ${#warnings[@]} > 0 )); then
  for warn in "${warnings[@]}"; do
    echo "WARN: $warn"
  done
fi

if (( ${#errors[@]} > 0 )); then
  echo "PARITY_GATE(${MODE}): FAIL"
  for err in "${errors[@]}"; do
    echo "  - $err"
  done
  exit 1
fi

echo "PARITY_GATE(${MODE}): PASS"

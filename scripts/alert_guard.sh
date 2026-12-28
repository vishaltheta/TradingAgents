#!/usr/bin/env bash
set -euo pipefail

DEFAULT_ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT_DIR="${ROOT_DIR:-$DEFAULT_ROOT_DIR}"
cd "$ROOT_DIR"

RUN_CMD=(/app/logs/run_scheduled_pipeline.sh)
[ -x /app/logs/run_scheduled_pipeline.sh ] || RUN_CMD=(bash logs/run_scheduled_pipeline.sh)

mkdir -p logs
GUARD_LOG="logs/alert_guard_last.log"

set +e
"${RUN_CMD[@]}" 2>&1 | tee "$GUARD_LOG"
RC=${PIPESTATUS[0]}
set -e

ALERTS=()
if [ "$RC" -ne 0 ]; then
  ALERTS+=("pipeline_exit_code=$RC")
fi

if grep -qiE "CIRCUIT_BREAKER|circuit_breaker_tripped.*true|STALE_PIT|missing_pit_bars" "$GUARD_LOG" logs/*.log logs/*.json 2>/dev/null; then
  ALERTS+=("risk_or_pit_guard_triggered")
fi


# --- staleness_guard_v1 ---
MAX_ARTIFACT_AGE_SEC="${MAX_ARTIFACT_AGE_SEC:-93600}"
NOW_EPOCH="$(date +%s)"
for f in "logs/broker_routing_plan.json" "logs/tca_feedback_report.json"; do
  if [ ! -f "$f" ]; then
    ALERTS+=("missing_artifact=$(basename "$f")")
  else
    MTIME_EPOCH="$(stat -f %m "$f" 2>/dev/null || stat -c %Y "$f" 2>/dev/null || echo 0)"
    AGE_SEC=$((NOW_EPOCH - MTIME_EPOCH))
    if [ "$AGE_SEC" -gt "$MAX_ARTIFACT_AGE_SEC" ]; then
      ALERTS+=("stale_artifact=$(basename "$f"):age_sec=${AGE_SEC}")
    fi
  fi
done

# --- alert_failure_log_v1 ---
ALERT_FAIL_LOG="${ALERT_FAIL_LOG:-logs/alert_guard_failures.log}"
record_alert_failure() {
  local sink="$1" rc="$2"
  mkdir -p "$(dirname "$ALERT_FAIL_LOG")"
  printf '%s sink=%s rc=%s\n' "$(date -u +%FT%TZ)" "$sink" "$rc" >> "$ALERT_FAIL_LOG"
}
if [ "${#ALERTS[@]}" -gt 0 ]; then
  MSG="TradingAgents ALERT (TZ=Europe/Berlin): ${ALERTS[*]}"
  printf '%s %s\n' "$(date -u +%FT%TZ)" "$MSG" >> logs/alerts.log

  if [ -x logs/notify_pipeline.sh ]; then
    set +e; ALERT_MSG="$MSG" PIPELINE_EXIT_CODE="$RC" bash logs/notify_pipeline.sh; NOTIFY_RC=$?; set -e; [ "$NOTIFY_RC" -ne 0 ] && record_alert_failure "notify_pipeline" "$NOTIFY_RC"
  fi

  DC_URL="${DISCORD_WEBHOOK_URL:-}"
  if [ -z "$DC_URL" ] && [ -n "${ALERT_WEBHOOK_URL:-}" ]; then
    case "$ALERT_WEBHOOK_URL" in
      https://discord.com/api/webhooks/*|https://discordapp.com/api/webhooks/*)
        case "$ALERT_WEBHOOK_URL" in *YOUR_ID*|*YOUR_TOKEN*) ;; *) DC_URL="$ALERT_WEBHOOK_URL" ;; esac ;;
    esac
  fi
  if [ -n "$DC_URL" ]; then
    DC_PAYLOAD="$("${PYTHON_BIN:-python3}" -c 'import json, os; print(json.dumps({"content": os.environ["MSG"]}))')"
    DC_CFG="$(mktemp "${TMPDIR:-/tmp}/dc_curl.XXXXXX")"
    chmod 600 "$DC_CFG"
    printf 'url = "%s"
' "${DC_URL//"/\"}" > "$DC_CFG"
    set +e
    printf '%s' "$DC_PAYLOAD" | curl -fsS -m 10 --config "$DC_CFG" -X POST -H "Content-Type: application/json" --data-binary @- >/dev/null 2>&1
    DC_RC=$?
    set -e
    rm -f "$DC_CFG"
    [ "$DC_RC" -ne 0 ] && record_alert_failure "discord" "$DC_RC"
  fi
  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    TG_CFG="$(mktemp "${TMPDIR:-/tmp}/tg_curl.XXXXXX")"
    chmod 600 "$TG_CFG"
    {
      printf 'url = "https://api.telegram.org/bot%s/sendMessage"
' "${TELEGRAM_BOT_TOKEN//"/\"}"
      printf 'request = "POST"
'
    } > "$TG_CFG"
    set +e
    curl -fsS -m 10 --config "$TG_CFG" \
      --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
      --data-urlencode "text=${MSG}" >/dev/null 2>&1
    TG_RC=$?
    set -e
    rm -f "$TG_CFG"
    [ "$TG_RC" -ne 0 ] && record_alert_failure "telegram" "$TG_RC"
  fi
fi

exit "$RC"

#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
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

if [ "${#ALERTS[@]}" -gt 0 ]; then
  MSG="TradingAgents ALERT (TZ=Europe/Berlin): ${ALERTS[*]}"
  printf '%s %s\n' "$(date -u +%FT%TZ)" "$MSG" >> logs/alerts.log

  if [ -x logs/notify_pipeline.sh ]; then
    ALERT_MSG="$MSG" PIPELINE_EXIT_CODE="$RC" bash logs/notify_pipeline.sh || true
  fi

  if [ -n "${DISCORD_WEBHOOK_URL:-}" ]; then
    curl -fsS -X POST -H "Content-Type: application/json" \
      -d "{\"content\":\"${MSG}\"}" \
      "$DISCORD_WEBHOOK_URL" >/dev/null 2>&1 || true
  fi

  if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
    curl -fsS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" \
      --data-urlencode "text=${MSG}" >/dev/null 2>&1 || true
  fi
fi

exit "$RC"

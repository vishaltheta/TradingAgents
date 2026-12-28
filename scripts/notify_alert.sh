#!/usr/bin/env bash
set -euo pipefail

# Load .env if present (without overriding already-exported launchd env vars)
if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source <(grep -v '^[[:space:]]*#' .env | grep -v '^[[:space:]]*$')
  set +a
fi

WEBHOOK_URL="${ALERT_WEBHOOK_URL:-}"
SEVERITY="${1:-INFO}"       # INFO | WARN | ERROR | DEADMAN
TITLE="${2:-TradingAgents Pipeline Alert}"
BODY="${3:-}"

if [[ -z "$WEBHOOK_URL" || "$WEBHOOK_URL" == *"YOUR_WEBHOOK"* || "$WEBHOOK_URL" == *"PLACEHOLDER"* ]]; then
  echo "WARN: ALERT_WEBHOOK_URL is unset or placeholder; printing alert locally:" >&2
  echo "[$SEVERITY] $TITLE"
  [[ -n "$BODY" ]] && echo "$BODY"
  exit 0
fi

# Format JSON payload safely for Discord or Slack via Python
PAYLOAD="$("${PYTHON_BIN:-/opt/anaconda3/bin/python}" - "$WEBHOOK_URL" "$SEVERITY" "$TITLE" "$BODY" <<'PY'
import datetime as dt
import json
import sys

url, severity, title, body = sys.argv[1:5]
ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
prefix = {"ERROR": "🚨", "DEADMAN": "💀", "WARN": "⚠️", "INFO": "ℹ️"}.get(severity.upper(), "•")
text = f"{prefix} **[{severity.upper()}] {title}**\n`{ts}`"
if body.strip():
    text += f"\n```\n{body.strip()[:1600]}\n```"

if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
    print(json.dumps({"content": text}))
else:
    # Slack-compatible payload
    slack_text = f"{prefix} *[{severity.upper()}] {title}*\n`{ts}`"
    if body.strip():
        slack_text += f"\n```\n{body.strip()[:1600]}\n```"
    print(json.dumps({"text": slack_text}))
PY
)"

HTTP_CODE="$(curl -sS -o /dev/null -w '%{http_code}' \
  -X POST -H 'Content-Type: application/json' \
  -d "$PAYLOAD" "$WEBHOOK_URL")"

if [[ ! "$HTTP_CODE" =~ ^2[0-9]{2}$ ]]; then
  echo "ERROR: webhook returned HTTP $HTTP_CODE" >&2
  exit 1
fi

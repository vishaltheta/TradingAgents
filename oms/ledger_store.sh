#!/usr/bin/env bash
set -euo pipefail

LEDGER_ROOT="${LEDGER_ROOT:-/Users/vishalsharma/TradingAgents}"
LEDGER_PYTHON="${LEDGER_PYTHON:-/opt/anaconda3/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

ledger_apply_fill() {
  local run_date="$1"
  local idem_key="$2"
  local ticker="$3"
  local side="$4"
  local shares="$5"
  local fill_price="$6"
  local mode="${7:-PAPER}"
  local max_slots="${8:-5}"

  "$LEDGER_PYTHON" "$SCRIPT_DIR/ledger_apply.py" apply_fill \
    "$LEDGER_ROOT" "$run_date" "$idem_key" "$ticker" "$side" \
    "$shares" "$fill_price" "$mode" "$max_slots"
}

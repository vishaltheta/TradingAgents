#!/usr/bin/env bash

ENV_FILE="${HOME}/.config/tradingagents/env.sh"
if [ -f "$ENV_FILE" ]; then
  . "$ENV_FILE"
fi
load_gemini_api_key


set -e
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"
PYTHON_BIN="/opt/anaconda3/bin/python"

echo "=================================================="
echo "🚀 Running Dual-Strategy EOD Trading Pipeline"
echo "=================================================="

# 1. Run Strategy Screeners, Backtests & Recommendations
"$PYTHON_BIN" screener.py
"$PYTHON_BIN" mean_reversion_screener.py
"$PYTHON_BIN" quant_alpha_screener.py
"$PYTHON_BIN" shadow_eval.py
"$PYTHON_BIN" backtest.py
"$PYTHON_BIN" recommendations.py

# 2. Optimize Mean-Variance Weights & Run Monte Carlo Envelope
"$PYTHON_BIN" portfolio_mc.py

echo ""
echo "=================================================="
echo "📖 Synchronizing 30-Day Paper Trade Journal"
echo "=================================================="

# 3. Update Paper Trading Journal
"$PYTHON_BIN" journal.py

echo ""
echo "=================================================="
echo "✅ Pipeline Execution Complete!"
echo "=================================================="

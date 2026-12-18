#!/usr/bin/env bash

# Stop execution if any command fails
set -e

# Always ensure execution happens from the script's directory
cd "$(dirname "$0")"

echo "=================================================="
echo "🚀 Running Quantitative EOD Trading Pipeline"
echo "=================================================="

# 1. Execute Screener, Backtester, and Recommendations
python screener.py
python backtest.py
python recommendations.py

echo ""
echo "=================================================="
echo "📖 Synchronizing Signals with Trade Journal"
echo "=================================================="

# 2. Auto-import newly screened signals into trade_journal.json
python journal.py import

echo ""
echo "=================================================="
echo "📊 Execution Report (buy_recommendations.md)"
echo "=================================================="
cat buy_recommendations.md

echo ""
echo "=================================================="
echo "✅ Pipeline Execution Complete!"
echo "=================================================="


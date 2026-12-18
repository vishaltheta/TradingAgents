import json
import os
import pandas as pd

PLAN_FILE = "portfolio_mc_plan.json"
BUDGET_EUR = 10000.0


def main():
    if not os.path.exists(PLAN_FILE):
        print(f"[Error] '{PLAN_FILE}' not found. Run ./run_pipeline.sh first.")
        return

    with open(PLAN_FILE, "r") as f:
        plan = json.load(f)

    mvo = plan.get("mean_variance", {})
    weights = mvo.get("weights", {})
    mc_20d = plan.get("monte_carlo_20d", {})
    trade_mc = plan.get("journal_trade_mc", {})

    print("\n==================================================")
    print("⚖️  MEAN-VARIANCE OPTIMAL WEIGHTS (MAX SHARPE)")
    print("==================================================")
    if weights:
        w_rows = [
            {
                "Ticker": ticker,
                "Weight (%)": round(w * 100, 2),
                "Target Allocation (€)": round(w * BUDGET_EUR, 2),
            }
            for ticker, w in sorted(weights.items(), key=lambda x: x[1], reverse=True)
        ]
        print(pd.DataFrame(w_rows).to_string(index=False))
        print(
            f"\nEst. Annual Return: {mvo.get('expected_annual_return_pct', 0.0)}% | "
            f"Volatility: {mvo.get('expected_annual_volatility_pct', 0.0)}% | "
            f"Sharpe: {mvo.get('sharpe_ratio', 0.0)}"
        )
    else:
        print("No MVO weights available.")

    print("\n==================================================")
    print("🎲 MONTE CARLO RISK ENVELOPE (5,000 SIMULATIONS)")
    print("==================================================")
    mc_rows = []
    if mc_20d:
        mc_rows.append(
            {
                "Model": "20-Day Portfolio Return Path",
                "Median Ending (€)": f"€{mc_20d.get('median_ending_value_eur', 0):,.2f}",
                "5th-Pct Worst (€)": f"€{mc_20d.get('p05_worst_case_eur', 0):,.2f}",
                "Median Max DD": f"{mc_20d.get('median_max_drawdown_pct', 0):.2f}%",
                "Extra Metric": f"Prob. Profit: {mc_20d.get('prob_profit_pct', 0):.2f}%",
            }
        )
    if trade_mc.get("status") == "OK":
        mc_rows.append(
            {
                "Model": f"Journal Bootstrap ({trade_mc.get('trades_per_path', 0)} trades)",
                "Median Ending (€)": f"€{trade_mc.get('median_ending_equity_eur', 0):,.2f}",
                "5th-Pct Worst (€)": f"€{trade_mc.get('p05_ending_equity_eur', 0):,.2f}",
                "Median Max DD": f"{trade_mc.get('median_max_drawdown_pct', 0):.2f}% (€{trade_mc.get('median_max_drawdown_eur', 0):,.2f})",
                "Extra Metric": f"Risk of Ruin: {trade_mc.get('risk_of_ruin_pct', 0):.2f}%",
            }
        )

    if mc_rows:
        print(pd.DataFrame(mc_rows).to_string(index=False))
    else:
        print("No Monte Carlo metrics available yet.")
    print("==================================================\n")


if __name__ == "__main__":
    main()

import json
import csv
import os
from datetime import datetime

def parse_and_log():
    try:
        with open("market_signals.json", "r") as f:
            candidates = json.load(f)
    except FileNotFoundError:
        print("Error: market_signals.json not found. Run screener.py first.")
        return

    csv_file = "paper_trading_log.csv"
    file_exists = os.path.isfile(csv_file)

    fieldnames = [
        "timestamp", "ticker", "category", "quant_score", 
        "entry_target_eur", "stop_loss_eur", "take_profit_eur", "status"
    ]

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    records_added = 0

    with open(csv_file, mode="a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()

        for c in candidates:
            price = float(c.get("price", 0.0))
            # Calculate ATR targets based on Strategy 3 parameters
            # 1.5x ATR Risk, 3.0x ATR Reward (~1:2 R/R ratio)
            atr_est = round(price * 0.05, 2) 
            stop_loss = round(price - (1.5 * atr_est), 2)
            take_profit = round(price + (3.0 * atr_est), 2)

            writer.writerow({
                "timestamp": timestamp,
                "ticker": c["ticker"],
                "category": c["category"],
                "quant_score": c["quant_score"],
                "entry_target_eur": price,
                "stop_loss_eur": stop_loss,
                "take_profit_eur": take_profit,
                "status": "OPEN"
            })
            records_added += 1

    print(f"[Success] Logged {records_added} trade targets to '{csv_file}'.")

if __name__ == "__main__":
    parse_and_log()

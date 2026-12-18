import json
import os
import numpy as np
import pandas as pd
import yfinance as yf

JOURNAL_FILE = "trade_journal.json"
SHADOW_FILE = "shadow_snapshots.json"
MIN_CLOSED_TRADES_GATE = 50
TARGET_PROFIT_FACTOR = 1.50
PAPER_BUDGET_EUR = 10000.0
MAX_DD_PCT_GATE = 0.15
ROUND_TRIP_FEE_EUR = 2.0
SLIPPAGE_RATE = 0.0015


def main():
    if not os.path.exists(JOURNAL_FILE):
        print(f"[Error] '{JOURNAL_FILE}' not found.")
        return

    with open(JOURNAL_FILE, "r") as f:
        journal = json.load(f)

    trades = journal.get("trades", [])
    if not trades:
        print("[Info] No trades logged yet.")
        return

    df = pd.DataFrame(trades)
    df["log_date"] = pd.to_datetime(df["log_date"])
    if "close_date" not in df.columns:
        df["close_date"] = None
    if "return_pct" not in df.columns:
        df["return_pct"] = np.where(
            df["entry_price"] > 0,
            ((df["exit_price"] - df["entry_price"]) / df["entry_price"]) * 100.0,
            0.0,
        )

    start_date = df["log_date"].min().strftime("%Y-%m-%d")
    end_date = df["log_date"].max().strftime("%Y-%m-%d")

    closed = df[df["status"] == "CLOSED_PAPER"].copy()
    open_pos = df[df["status"] == "OPEN_PAPER"].copy()

    unrealized_total = 0.0
    if not open_pos.empty:
        live_pnls = []
        live_prices = []
        for _, row in open_pos.iterrows():
            ticker = row["ticker"]
            entry = float(row["entry_price"])
            shares = float(row["shares"])
            try:
                hist = yf.download(ticker, period="5d", progress=False)
                if isinstance(hist.columns, pd.MultiIndex):
                    hist.columns = hist.columns.get_level_values(0)
                cur = float(hist["Close"].iloc[-1]) if not hist.empty else entry
            except Exception:
                cur = entry
            pnl = (cur - entry) * shares
            live_prices.append(round(cur, 2))
            live_pnls.append(round(pnl, 2))
            unrealized_total += pnl
        open_pos["live_price"] = live_prices
        open_pos["unrealized_pnl_eur"] = live_pnls

    realized_total = float(closed["simulated_pnl_eur"].sum()) if not closed.empty else 0.0
    wins = closed[closed["simulated_pnl_eur"] > 0] if not closed.empty else pd.DataFrame()
    losses = closed[closed["simulated_pnl_eur"] <= 0] if not closed.empty else pd.DataFrame()

    total_closed = len(closed)
    win_rate = (len(wins) / total_closed * 100.0) if total_closed > 0 else 0.0
    avg_win = float(wins["simulated_pnl_eur"].mean()) if not wins.empty else 0.0
    avg_loss = float(losses["simulated_pnl_eur"].mean()) if not losses.empty else 0.0

    gross_profit = float(wins["simulated_pnl_eur"].sum()) if not wins.empty else 0.0
    gross_loss = abs(float(losses["simulated_pnl_eur"].sum())) if not losses.empty else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)

    loss_rate = 1.0 - (win_rate / 100.0)
    expectancy = ((win_rate / 100.0) * avg_win) + (loss_rate * avg_loss)

    max_dd_eur = 0.0
    if not closed.empty:
        sort_cols = [c for c in ["close_date", "log_date"] if c in closed.columns]
        closed_sorted = closed.sort_values(by=sort_cols, na_position="last")
        cum_pnl = closed_sorted["simulated_pnl_eur"].cumsum()
        running_peak = cum_pnl.cummax()
        drawdowns = cum_pnl - running_peak
        max_dd_eur = float(drawdowns.min())

    print("\n============================================================")
    print(f"📅 FULL PERIOD QUANT AUDIT ({start_date} → {end_date})")
    print("============================================================")
    print(f"Total Logged Signals   : {len(df)} ({total_closed} Closed | {len(open_pos)} Open)")
    print(f"Win Rate               : {win_rate:.2f}% ({len(wins)}W / {len(losses)}L)")
    print(f"Realized PnL (Closed)  : €{realized_total:,.2f}")
    print(f"Unrealized PnL (Open)  : €{unrealized_total:,.2f}")
    print(f"Combined Net Equity    : €{(realized_total + unrealized_total):,.2f}")
    print("------------------------------------------------------------")
    print(f"Average Winning Trade  : €{avg_win:,.2f}")
    print(f"Average Losing Trade   : €{avg_loss:,.2f}")
    print(f"Profit Factor          : {profit_factor:.2f} (Target > 1.50)")
    print(f"Expectancy / Trade     : €{expectancy:,.2f}")
    print(f"Max Closed Drawdown    : €{max_dd_eur:,.2f}")
    print("============================================================\n")

    # 4-Gate Live-Readiness Scorecard
    net_pnls = []
    if not closed.empty:
        for _, r in closed.iterrows():
            raw_pnl = float(r.get("simulated_pnl_eur", 0.0))
            sh = abs(float(r.get("shares", 0.0)))
            ent = float(r.get("entry_price", 0.0))
            ext = r.get("exit_price")
            ext_val = float(ext) if ext is not None and pd.notna(ext) else ent
            slippage_cost = sh * (ent + ext_val) * SLIPPAGE_RATE
            net_pnls.append(raw_pnl - ROUND_TRIP_FEE_EUR - slippage_cost)

    net_arr = np.array(net_pnls, dtype=float) if net_pnls else np.array([], dtype=float)
    net_expectancy = float(net_arr.mean()) if len(net_arr) > 0 else 0.0
    net_gross_win = float(net_arr[net_arr > 0].sum()) if len(net_arr) > 0 else 0.0
    net_gross_loss = abs(float(net_arr[net_arr <= 0].sum())) if len(net_arr) > 0 else 0.0
    net_pf = (net_gross_win / net_gross_loss) if net_gross_loss > 0 else (float("inf") if net_gross_win > 0 else 0.0)

    max_dd_budget_eur = PAPER_BUDGET_EUR * MAX_DD_PCT_GATE
    abs_dd_eur = abs(float(max_dd_eur))

    shadow_matured = 0
    if os.path.exists(SHADOW_FILE):
        try:
            with open(SHADOW_FILE, "r", encoding="utf-8") as sf:
                s_recs = json.load(sf)
            if isinstance(s_recs, list):
                for rec in s_recs:
                    ev = rec.get("evaluations", {})
                    if any(isinstance(v, dict) and v.get("matured") for v in ev.values()):
                        shadow_matured += 1
        except Exception:
            pass

    dd_pct_used = (abs_dd_eur / PAPER_BUDGET_EUR * 100.0) if PAPER_BUDGET_EUR > 0 else 0.0
    g1_pass = total_closed >= MIN_CLOSED_TRADES_GATE
    g2_pass = profit_factor >= TARGET_PROFIT_FACTOR
    g3_pass = net_expectancy > 0.0
    g4_pass = abs_dd_eur <= max_dd_budget_eur
    gates_passed = sum([g1_pass, g2_pass, g3_pass, g4_pass])

    print("🚦 4-GATE LIVE-READINESS SCORECARD")
    print("------------------------------------------------------------")
    print(f"  1. Sample Size       : {'PASS' if g1_pass else 'FAIL'} | {total_closed}/{MIN_CLOSED_TRADES_GATE} closed trades (Shadow matured signals: {shadow_matured})")
    print(f"  2. Profit Factor     : {'PASS' if g2_pass else 'FAIL'} | Raw PF {profit_factor:.2f} / Net PF {net_pf:.2f} vs >= {TARGET_PROFIT_FACTOR:.2f}")
    print(f"  3. Net Expectancy    : {'PASS' if g3_pass else 'FAIL'} | €{net_expectancy:+,.2f}/trade after €{ROUND_TRIP_FEE_EUR:.2f} fee + {SLIPPAGE_RATE*100:.2f}% slippage vs > €0.00")
    print(f"  4. Max Drawdown      : {'PASS' if g4_pass else 'FAIL'} | €{abs_dd_eur:,.2f} ({dd_pct_used:.2f}%) vs €{max_dd_budget_eur:,.2f} ({MAX_DD_PCT_GATE*100:.0f}% cap)")
    print("------------------------------------------------------------")
    print(f"  Live Readiness Status: {gates_passed}/4 Gates Passed -> {'PAPER ONLY (DO NOT MONETIZE)' if gates_passed < 4 else 'READY FOR STAGED LIVE TRANCHE'}")
    print("============================================================\n")

    if not closed.empty:
        print("📌 PERFORMANCE BY TICKER (CLOSED TRADES)")
        by_ticker = (
            closed.groupby("ticker", as_index=False)
            .agg(
                trades=("simulated_pnl_eur", "count"),
                wins=("simulated_pnl_eur", lambda s: int((s > 0).sum())),
                total_pnl_eur=("simulated_pnl_eur", "sum"),
                avg_return_pct=("return_pct", "mean"),
            )
            .sort_values(by="total_pnl_eur", ascending=False)
        )
        by_ticker["total_pnl_eur"] = by_ticker["total_pnl_eur"].round(2)
        by_ticker["avg_return_pct"] = by_ticker["avg_return_pct"].round(2)
        print(by_ticker.to_string(index=False))
        print()

    if not open_pos.empty:
        print("⏳ CURRENTLY OPEN POSITIONS")
        cols = ["ticker", "log_date", "entry_price", "live_price", "stop_loss", "take_profit", "shares", "unrealized_pnl_eur"]
        avail = [c for c in cols if c in open_pos.columns]
        open_disp = open_pos[avail].copy()
        open_disp["log_date"] = open_disp["log_date"].dt.strftime("%Y-%m-%d")
        print(open_disp.to_string(index=False))
        print()

    print("📜 COMPLETE CHRONOLOGICAL TRADE LOG")
    log_cols = ["log_date", "close_date", "ticker", "status", "entry_price", "exit_price", "shares", "simulated_pnl_eur", "exit_reason"]
    avail_log = [c for c in log_cols if c in df.columns]
    df_display = df.copy()
    df_display["log_date"] = df_display["log_date"].dt.strftime("%Y-%m-%d")
    print(df_display[avail_log].to_string(index=False))
    print()


if __name__ == "__main__":
    main()

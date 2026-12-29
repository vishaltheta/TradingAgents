from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

from signals import evaluate_ticker_signals, score_mean_reversion, score_vcp

DEFAULT_TICKERS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "META",
    "GOOGL", "AMD", "AVGO", "NFLX", "CRM",
    "JPM", "GS", "XOM", "CAT", "COST",
]

STARTING_EQUITY = 10000.0
MAX_OPEN_POSITIONS = 5
RISK_PER_TRADE_PCT = 0.01       # 1.0% risk per trade
MIN_SCORE = 70.0                # Minimum 0-100 signal quality
SLIPPAGE_BPS_PER_SIDE = 10.0    # 0.10% slippage each way (20 bps round-trip)
FEE_PER_ORDER_EUR = 1.0         # €1 entry + €1 exit = €2 round-trip (Trade Republic baseline)
MAX_HOLD_DAYS = 15              # Time stop so dead trades recycle capital


def download_history(tickers: list[str], period: str = "3y") -> dict[str, pd.DataFrame]:
    raw = yf.download(
        tickers=tickers,
        period=period,
        interval="1d",
        group_by="ticker",
        auto_adjust=True,
        progress=False,
    )
    data_map: dict[str, pd.DataFrame] = {}
    if raw is None or raw.empty:
        return data_map

    for t in tickers:
        try:
            df = raw[t].dropna().copy() if isinstance(raw.columns, pd.MultiIndex) else raw.dropna().copy()
            if len(df) >= 120 and {"Open", "High", "Low", "Close", "Volume"}.issubset(df.columns):
                data_map[t] = df
        except Exception:
            continue
    return data_map


def _select_signal(mode: str, ticker: str, hist_df: pd.DataFrame, market_risk_on: bool = True) -> dict | None:
    if mode == "VCP_ONLY":
        sig = score_vcp(hist_df, market_risk_on=market_risk_on)
        if sig and sig["score"] >= MIN_SCORE:
            return {"ticker": ticker, "strategy": "VCP", **sig}
        return None
    if mode == "MEAN_REV_ONLY":
        sig = score_mean_reversion(hist_df, market_risk_on=market_risk_on)
        if sig and sig["score"] >= MIN_SCORE:
            return {"ticker": ticker, "strategy": "MEAN_REV", **sig}
        return None
    sig = evaluate_ticker_signals(ticker, hist_df, market_risk_on=market_risk_on)
    if sig and sig["quant_score"] >= MIN_SCORE:
        return {
            "ticker": ticker,
            "strategy": sig["selected_strategy"],
            "score": sig["quant_score"],
            "entry": sig["entry"],
            "stop": sig["stop"],
            "target": sig["target"],
            "atr": sig["atr"],
        }
    return None


def run_oos_simulation(
    data_map: dict[str, pd.DataFrame],
    mode: str,
    oos_fraction: float = 0.40,
) -> dict:
    all_dates = sorted({d for df in data_map.values() for d in df.index})
    split_idx = max(210, int(len(all_dates) * (1.0 - oos_fraction)))
    oos_dates = all_dates[split_idx:]
    if len(oos_dates) < 10:
        raise RuntimeError("Insufficient out-of-sample dates to run simulation.")

    cash = STARTING_EQUITY
    open_positions: list[dict] = []
    closed_trades: list[dict] = []
    equity_curve: list[float] = []
    slip = SLIPPAGE_BPS_PER_SIDE / 10000.0

    for i in range(len(oos_dates) - 1):
        signal_date = oos_dates[i]
        exec_date = oos_dates[i + 1]

        # 1. Manage existing positions on exec_date (stop / target / max hold)
        still_open: list[dict] = []
        for pos in open_positions:
            df = data_map[pos["ticker"]]
            if exec_date not in df.index:
                still_open.append(pos)
                continue

            bar = df.loc[exec_date]
            o, h, low, c = float(bar["Open"]), float(bar["High"]), float(bar["Low"]), float(bar["Close"])
            pos["days_held"] += 1

            exit_price = None
            exit_reason = None
            if o <= pos["stop"]:
                exit_price = o * (1.0 - slip)
                exit_reason = "GAP_STOP"
            elif low <= pos["stop"]:
                exit_price = pos["stop"] * (1.0 - slip)
                exit_reason = "STOP"
            elif h >= pos["target"]:
                exit_price = pos["target"] * (1.0 - slip)
                exit_reason = "TARGET"
            elif pos["days_held"] >= MAX_HOLD_DAYS:
                exit_price = c * (1.0 - slip)
                exit_reason = "TIME_EXIT"

            if exit_price is not None:
                proceeds = pos["shares"] * exit_price - FEE_PER_ORDER_EUR
                cash += proceeds
                net_pnl = proceeds - pos["cost_basis"]
                r_mult = net_pnl / pos["risk_eur"] if pos["risk_eur"] > 0 else 0.0
                closed_trades.append(
                    {
                        "ticker": pos["ticker"],
                        "strategy": pos["strategy"],
                        "entry_date": str(pos["entry_date"].date()),
                        "exit_date": str(exec_date.date()),
                        "exit_reason": exit_reason,
                        "net_pnl": round(net_pnl, 2),
                        "r_multiple": round(r_mult, 3),
                    }
                )
            else:
                still_open.append(pos)
        open_positions = still_open

        # 2. Mark-to-market equity at end of exec_date
        mtm_value = cash
        for pos in open_positions:
            df = data_map[pos["ticker"]]
            last_close = float(df.loc[:exec_date]["Close"].iloc[-1])
            mtm_value += pos["shares"] * last_close
        equity_curve.append(mtm_value)

        # 3. Generate signals strictly up to signal_date and fill on exec_date Open
        free_slots = MAX_OPEN_POSITIONS - len(open_positions)
        if free_slots <= 0:
            continue

        spy_df = data_map.get("SPY")
        market_risk_on = True
        if spy_df is not None and signal_date in spy_df.index:
            spy_hist = spy_df.loc[:signal_date]["Close"].astype(float)
            if len(spy_hist) >= 200:
                market_risk_on = float(spy_hist.iloc[-1]) > float(spy_hist.iloc[-200:].mean())

        held_tickers = {p["ticker"] for p in open_positions}
        candidates: list[dict] = []
        for ticker, df in data_map.items():
            if ticker == "SPY" or ticker in held_tickers or signal_date not in df.index or exec_date not in df.index:
                continue
            hist = df.loc[:signal_date]
            if len(hist) < 200:
                continue
            sig = _select_signal(mode, ticker, hist, market_risk_on=market_risk_on)
            if sig is not None:
                candidates.append(sig)

        candidates.sort(key=lambda x: x["score"], reverse=True)
        for cand in candidates[:free_slots]:
            df = data_map[cand["ticker"]]
            next_open = float(df.loc[exec_date]["Open"])
            if not (math.isfinite(next_open) and next_open > 0):
                continue

            fill_entry = next_open * (1.0 + slip)
            stop_dist = cand["entry"] - cand["stop"]
            if stop_dist <= 0:
                continue
            actual_stop = max(0.01, fill_entry - stop_dist)
            actual_target = fill_entry + (cand["target"] - cand["entry"])

            risk_budget = mtm_value * RISK_PER_TRADE_PCT
            shares = math.floor(risk_budget / (fill_entry - actual_stop))
            max_affordable = math.floor((cash - FEE_PER_ORDER_EUR) / fill_entry)
            shares = min(shares, max_affordable)
            if shares <= 0:
                continue

            cost_basis = shares * fill_entry + FEE_PER_ORDER_EUR
            cash -= cost_basis
            open_positions.append(
                {
                    "ticker": cand["ticker"],
                    "strategy": cand["strategy"],
                    "entry_date": exec_date,
                    "shares": shares,
                    "entry_price": fill_entry,
                    "stop": actual_stop,
                    "target": actual_target,
                    "cost_basis": cost_basis,
                    "risk_eur": shares * (fill_entry - actual_stop),
                    "days_held": 0,
                }
            )

    eq = np.array(equity_curve, dtype=float)
    daily_rets = np.diff(eq) / eq[:-1] if len(eq) > 1 else np.array([0.0])
    sharpe = (
        float((np.mean(daily_rets) / np.std(daily_rets, ddof=1)) * math.sqrt(252))
        if len(daily_rets) > 1 and np.std(daily_rets, ddof=1) > 0
        else 0.0
    )
    peaks = np.maximum.accumulate(eq)
    max_dd_pct = float(np.max((peaks - eq) / peaks) * 100.0) if len(eq) > 0 else 0.0
    wins = [t for t in closed_trades if t["net_pnl"] > 0]
    win_rate = (len(wins) / len(closed_trades) * 100.0) if closed_trades else 0.0
    avg_r = float(np.mean([t["r_multiple"] for t in closed_trades])) if closed_trades else 0.0

    return {
        "mode": mode,
        "oos_start": str(oos_dates[0].date()),
        "oos_end": str(oos_dates[-1].date()),
        "ending_equity": round(float(eq[-1]), 2),
        "total_return_pct": round(((float(eq[-1]) - STARTING_EQUITY) / STARTING_EQUITY) * 100.0, 2),
        "sharpe_ratio": round(sharpe, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "closed_trades": len(closed_trades),
        "win_rate_pct": round(win_rate, 1),
        "avg_net_r": round(avg_r, 3),
    }


def main() -> None:
    print("Downloading 2y daily bars for OOS walk-forward comparison...")
    data_map = download_history(["SPY"] + DEFAULT_TICKERS, period="3y")
    print(f"Loaded {len(data_map)} valid tickers.\n")

    results = []
    for mode in ("VCP_ONLY", "MEAN_REV_ONLY", "COMBINED"):
        res = run_oos_simulation(data_map, mode=mode, oos_fraction=0.40)
        results.append(res)

    summary_df = pd.DataFrame(results)
    print(summary_df.to_string(index=False))
    Path("oos_comparison_results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print("\nSaved detailed OOS metrics to oos_comparison_results.json.")


if __name__ == "__main__":
    main()

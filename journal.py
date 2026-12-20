from tca_preview_gate import build_order_context, persist_entry_tca, persist_exit_tca
import json
import os
import sys
from datetime import datetime
import pandas as pd
import yfinance as yf
from quant_guards import validate_live_price

JOURNAL_FILE = "trade_journal.json"
SIGNALS_FILE = "market_signals.json"
MVO_PLAN_FILE = "portfolio_mc_plan.json"

COOLDOWN_DAYS = 7
PAPER_BUDGET_EUR = 10000.0
DEFAULT_FALLBACK_WEIGHT = 0.08
MAX_ENTRY_ATR_PCT = 0.12
MAX_HOLD_DAYS = 30
STALE_ZERO_VOL_DAYS = 5


def load_journal() -> dict:
    if os.path.exists(JOURNAL_FILE):
        try:
            with open(JOURNAL_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "trades": [],
        "summary": {
            "total_closed_trades": 0,
            "win_rate_pct": 0.0,
            "total_simulated_income_eur": 0.0,
        },
    }


def save_journal(journal: dict):
    for t in journal.get("trades", []):
        if "simulated_pnl_eur" in t and t["simulated_pnl_eur"] is not None:
            t["simulated_pnl_eur"] = round(float(t["simulated_pnl_eur"]), 2) + 0.0
    summary = journal.get("summary", {})
    if "total_simulated_income_eur" in summary and summary["total_simulated_income_eur"] is not None:
        summary["total_simulated_income_eur"] = round(float(summary["total_simulated_income_eur"]), 2) + 0.0
    with open(JOURNAL_FILE, "w") as f:
        json.dump(journal, f, indent=4)


def load_mvo_weights() -> dict[str, float]:
    if not os.path.exists(MVO_PLAN_FILE):
        return {}
    try:
        with open(MVO_PLAN_FILE, "r") as f:
            plan = json.load(f)
        raw_weights = plan.get("mean_variance", {}).get("weights", {})
        return {str(k): float(v) for k, v in raw_weights.items()}
    except Exception:
        return {}


def reset_journal():
    fresh_journal = {
        "trades": [],
        "summary": {
            "total_closed_trades": 0,
            "win_rate_pct": 0.0,
            "total_simulated_income_eur": 0.0,
        },
    }
    save_journal(fresh_journal)
    print("[Journal] Reset trade_journal.json. Fresh 30-day trial initialized!")


def is_in_cooldown(ticker: str, trades: list, today: datetime) -> bool:
    for t in trades:
        if t["ticker"] == ticker and t.get("exit_reason") == "STOP_LOSS_HIT":
            close_date_str = t.get("close_date") or t.get("log_date")
            try:
                close_dt = datetime.strptime(close_date_str, "%Y-%m-%d")
                if (today - close_dt).days < COOLDOWN_DAYS:
                    return True
            except Exception:
                continue
    return False


def compute_position_allocation(ticker: str, mvo_weights: dict[str, float]) -> tuple[float, float]:
    if ticker in mvo_weights and mvo_weights[ticker] > 0.0:
        weight = mvo_weights[ticker]
    else:
        weight = DEFAULT_FALLBACK_WEIGHT
    return round(weight, 4), round(PAPER_BUDGET_EUR * weight, 2)


def get_latest_spx_bar_date() -> str | None:
    try:
        df = yf.download("^GSPC", period="10d", progress=False, auto_adjust=True)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        closes = df["Close"].dropna()
        if closes.empty:
            return None
        dt_idx = pd.to_datetime(closes.index, errors="coerce")
        if isinstance(dt_idx, pd.DatetimeIndex) and dt_idx.tz is not None:
            dt_idx = dt_idx.tz_localize(None)
        dt_idx = pd.DatetimeIndex(dt_idx).normalize()
        dt_idx = dt_idx[~dt_idx.isna()]
        if len(dt_idx) == 0:
            return None
        return pd.Timestamp(dt_idx.max()).strftime("%Y-%m-%d")
    except Exception:
        return None


def auto_paper_trade():
    if not os.path.exists(SIGNALS_FILE):
        print("[Journal] No signals file found. Run pipeline first.")
        return

    journal = load_journal()
    meta = journal.setdefault("meta", {})
    latest_spx_bar = get_latest_spx_bar_date()
    prev_spx_bar = meta.get("last_benchmark_bar_date")

    if latest_spx_bar and prev_spx_bar == latest_spx_bar:
        print(
            f"[Journal] No new ^GSPC trading bar since {latest_spx_bar}; "
            "skipping duplicate snapshot/entry pass."
        )
        return

    mvo_weights = load_mvo_weights()
    existing_tickers = {
        t["ticker"] for t in journal["trades"] if t["status"] == "OPEN_PAPER"
    }

    try:
        with open(SIGNALS_FILE, "r") as f:
            signals = json.load(f)
    except Exception as e:
        print(f"[Error] Failed reading signals: {e}")
        return

    if not signals:
        return

    today = datetime.now()
    today_str = today.strftime("%Y-%m-%d")
    new_paper_trades = 0

    regime = signals[0].get("market_regime", {}).get("posture", "RISK_ON")

    if regime == "RISK_OFF":
        print("[Journal] Market Regime is RISK_OFF. Pausing new momentum entries to prevent bear-market whipsaws.")
    else:
        for item in signals[:3]:
            ticker = item["ticker"]
            if ticker in existing_tickers or is_in_cooldown(ticker, journal["trades"], today):
                continue

            entry_price = float(item["price"])
            if entry_price <= 0:
                continue

            atr = float(item.get("atr", entry_price * 0.03))
            if (atr / entry_price) > MAX_ENTRY_ATR_PCT:
                print(f"  ⚠️ Skipping {ticker}: ATR volatility ({(atr/entry_price)*100:.1f}%) exceeds cap.")
                continue

            weight, alloc_eur = compute_position_allocation(ticker, mvo_weights)
            shares = int(alloc_eur // entry_price)
            if shares < 1:
                continue

            stop_loss = round(entry_price - (1.5 * atr), 2)
            take_profit = round(entry_price + (3.0 * atr), 2)

            paper_entry = {
                "id": f"{ticker}_{today_str}",
                "ticker": ticker,
                "status": "OPEN_PAPER",
                # TODO: confirm row dict variable name if not 'row'
                if 'row' in locals() and isinstance(row, dict):
                    persist_entry_tca(row, build_order_context(row, fx_rate=float(row.get('fx_rate') or 0.92)))
                "log_date": today_str,
                "close_date": None,
                "entry_price": entry_price,
                "exit_price": None,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "mvo_weight": weight,
                "allocated_budget_eur": alloc_eur,
                "shares": shares,
                "outlay_eur": round(shares * entry_price, 2),
                "simulated_pnl_eur": 0.0,
                "return_pct": 0.0,
                "exit_reason": None,
            }

            journal["trades"].append(paper_entry)
            new_paper_trades += 1
            print(f"  ➕ Opened {ticker} | Weight: {weight*100:.1f}% (€{alloc_eur:.2f}) | {shares} sh @ €{entry_price:.2f}")

    print(f"[Journal] Auto-registered {new_paper_trades} new 30-day paper trade signals.")

    open_trades = [t for t in journal["trades"] if t["status"] == "OPEN_PAPER"]
    if open_trades:
        print(f"[Journal] Evaluating {len(open_trades)} active paper positions against live prices...")
        for trade in open_trades:
            ticker = trade["ticker"]
            entry_price = float(trade["entry_price"])
            prev_price = trade.get("last_seen_price")
            raw_price = None
            latest_volume = None

            try:
                df = yf.download(ticker, period="5d", progress=False)
                if not df.empty:
                    if isinstance(df.columns, pd.MultiIndex):
                        df.columns = df.columns.get_level_values(0)
                    raw_price = float(df["Close"].iloc[-1])
                    if "Volume" in df.columns:
                        latest_volume = float(df["Volume"].iloc[-1])
            except Exception:
                raw_price = None
                latest_volume = None

            ok_quote, current_price, msg = validate_live_price(
                ticker, raw_price, prev_price, entry_price, volume=latest_volume
            )
            if msg != "OK":
                print(f"  ⚠️ {msg}")

            shares = trade["shares"]
            is_zero_vol = (latest_volume is not None and latest_volume <= 0) or (not ok_quote and "zero-volume" in msg.lower())
            streak = int(trade.get("zero_vol_streak", 0))
            streak = (streak + 1) if is_zero_vol else 0
            trade["zero_vol_streak"] = streak

            age_days = None
            try:
                log_dt = datetime.strptime(str(trade["log_date"])[:10], "%Y-%m-%d")
                age_days = (today - log_dt).days
            except Exception:
                age_days = None

            fallback_px = current_price if ok_quote else (prev_price if prev_price is not None else entry_price)
            if ok_quote:
                trade["last_seen_price"] = current_price

            exit_reason = None
            exit_px = None

            if ok_quote and current_price <= trade["stop_loss"]:
                exit_reason = "STOP_LOSS_HIT"
                exit_px = current_price
            elif ok_quote and current_price >= trade["take_profit"]:
                exit_reason = "TAKE_PROFIT_HIT"
                exit_px = current_price
            elif age_days is not None and age_days >= MAX_HOLD_DAYS:
                exit_reason = "TIME_EXPIRY_30D"
                exit_px = fallback_px
            elif streak >= STALE_ZERO_VOL_DAYS:
                exit_reason = "STALE_ZERO_VOLUME"
                exit_px = fallback_px

            if exit_reason is not None and exit_px is not None:
                _exit_px = trade.get('exit_price') or trade.get('exit_price_usd') or trade.get('close_price')
                if _exit_px is not None:
                    persist_exit_tca(trade, float(_exit_px))
                trade["status"] = "CLOSED_PAPER"
                trade["close_date"] = today_str
                trade["exit_price"] = exit_px
                trade["simulated_pnl_eur"] = round((exit_px - entry_price) * shares, 2) + 0.0
                trade["return_pct"] = round(((exit_px - entry_price) / entry_price) * 100, 2)
                trade["exit_reason"] = exit_reason
                print(f"  🔒 {ticker} closed ({exit_reason}) @ €{exit_px:.2f} | PnL: €{trade['simulated_pnl_eur']}")
                continue

            if not ok_quote:
                continue

            unrealized_pnl = (current_price - entry_price) * shares
            print(f"  ⏳ {ticker} Open @ €{current_price:.2f} | Current Unrealized PnL: €{unrealized_pnl:.2f}")

    if latest_spx_bar:
        meta["last_benchmark_bar_date"] = latest_spx_bar
        meta["last_bar_processed_at"] = datetime.now().isoformat(timespec="seconds")

    recalculate_metrics(journal)
    save_journal(journal)


def recalculate_metrics(journal: dict):
    closed = [t for t in journal["trades"] if t["status"] == "CLOSED_PAPER"]
    if not closed:
        journal["summary"] = {
            "total_closed_trades": 0,
            "win_rate_pct": 0.0,
            "total_simulated_income_eur": 0.0,
        }
        return

    wins = [t for t in closed if t["simulated_pnl_eur"] > 0]
    total_pnl = sum(t["simulated_pnl_eur"] for t in closed)
    win_rate = (len(wins) / len(closed)) * 100

    journal["summary"] = {
        "total_closed_trades": len(closed),
        "wins": len(wins),
        "losses": len(closed) - len(wins),
        "win_rate_pct": round(win_rate, 2),
        "total_simulated_income_eur": round(total_pnl, 2) + 0.0,
    }


def print_paper_report():
    journal = load_journal()
    trades = journal.get("trades", [])
    summary = journal.get("summary", {})

    print("\n==================================================")
    print("📊 30-DAY PAPER TRADING SIMULATION REPORT")
    print("==================================================")
    print(f"Total Closed Trades : {summary.get('total_closed_trades', 0)}")
    print(f"Win Rate            : {summary.get('win_rate_pct', 0.0)}%")
    print(f"Simulated Income    : €{summary.get('total_simulated_income_eur', 0.0):,.2f}")
    print("==================================================\n")

    if trades:
        df = pd.DataFrame(trades)
        display_cols = [
            "ticker",
            "status",
            "log_date",
            "entry_price",
            "exit_price",
            "mvo_weight",
            "shares",
            "simulated_pnl_eur",
            "exit_reason",
        ]
        available_cols = [c for c in display_cols if c in df.columns]
        print(df[available_cols].to_string(index=False))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "reset":
        reset_journal()
    else:
        auto_paper_trade()
        print_paper_report()

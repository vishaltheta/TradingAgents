import logging
import warnings

import pandas as pd
import yfinance as yf

# Suppress console dumps and warnings
logging.getLogger("yfinance").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore")


def run_backtest_for_symbol(symbol: str):
    """Clean backtest runner that evaluates signals quietly."""
    try:
        df = yf.download(symbol, period="6mo", progress=False)
        if df.empty:
            return

        # Ensure single-level columns if multi-indexed
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        close = df["Close"]
        ema_20 = close.ewm(span=20).mean()
        ema_50 = close.ewm(span=50).mean()

        # Simple Signal Logic: Buy when 20 EMA > 50 EMA
        buy_signals = (ema_20 > ema_50) & (ema_20.shift(1) <= ema_50.shift(1))
        sell_signals = (ema_20 < ema_50) & (ema_20.shift(1) >= ema_50.shift(1))

        latest_price = float(close.iloc[-1])
        print(f"--- Backtesting Results for {symbol} ---")
        print(f"Total Buy Signals: {int(buy_signals.sum())}")
        print(f"Total Sell Signals: {int(sell_signals.sum())}")
        print(f"Latest Price: €{latest_price:.2f}\n")

    except Exception as e:
        print(f"[Warning] Could not backtest {symbol}: {e}")


if __name__ == "__main__":
    benchmark_assets = ["APP", "SY1.DE", "P911.DE", "AAPL", "MSFT"]
    for asset in benchmark_assets:
        run_backtest_for_symbol(asset)

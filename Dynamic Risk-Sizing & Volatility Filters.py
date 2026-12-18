def calculate_atr_targets(price, df_historical, period=14):
    """Calculates ATR-based Stop Loss and Take Profit levels."""
    df = df_historical.copy()
    df['high_low'] = df['high'] - df['low']
    df['high_close'] = (df['high'] - df['close'].shift()).abs()
    df['low_close'] = (df['low'] - df['close'].shift()).abs()
    
    tr = df[['high_low', 'high_close', 'low_close']].max(axis=1)
    atr = tr.rolling(period).mean().iloc[-1]

    # Dynamic targets based on market volatility
    stop_loss = round(price - (1.5 * atr), 2)
    take_profit = round(price + (3.0 * atr), 2) # 1:2 Risk/Reward Ratio

    return stop_loss, take_profit
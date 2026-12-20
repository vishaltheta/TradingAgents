from openbb import obb

def verify_news_sentiment(ticker):
    """Checks overall headline sentiment for a target ticker."""
    try:
        # Fetch recent world/equity news via OpenBB data providers
        news_df = obb.news.world(symbol=ticker, limit=10, provider="tiingo").to_df()
        
        if news_df.empty:
            return "NEUTRAL"

        # Simple keyword sentiment scoring (or swap in a VADER/BERT model)
        bullish_words = ['growth', 'profit', 'surge', 'beat', 'upgrade', 'launch']
        bearish_words = ['loss', 'decline', 'investigation', 'downgrade', 'lawsuit', 'drop']

        score = 0
        for title in news_df['title'].dropna():
            title_lower = title.lower()
            score += sum(1 for w in bullish_words if w in title_lower)
            score -= sum(1 for w in bearish_words if w in title_lower)

        if score > 1:
            return "BULLISH"
        if score < -1:
            return "BEARISH"
        return "NEUTRAL"
    except Exception:
        return "NEUTRAL"
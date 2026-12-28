import json
from pathlib import Path
import time

from risk.portfolio_risk import evaluate_pre_trade


def test_drawdown_buy_freeze_formats_percent_points(tmp_path: Path) -> None:
    now_ts = time.time()
    (tmp_path / "risk").mkdir()
    (tmp_path / "risk" / "policy.json").write_text(
        json.dumps(
            {
                "max_guard_age_s": 1800,
                "max_quote_age_s": 900,
                "limits": {"max_slots": 5, "max_order_notional_eur": 5000.0},
                "drawdown_throttles": [
                    {"min_dd_pct": 8.0, "sizing_multiplier": 0.5, "block_new_buys": True}
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "live_guard_status.json").write_text(
        json.dumps(
            {
                "kill_switch_tripped": False,
                "allow_new_entries": True,
                "updated_at_ts": now_ts,
                "drawdown_pct": 8.0,
                "portfolio_equity_eur": 10000.0,
                "fx_usd_to_eur": 0.92,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "open_positions.json").write_text(json.dumps([]), encoding="utf-8")

    order = {
        "mode": "PAPER",
        "ticker": "AAPL",
        "side": "BUY",
        "shares": 10,
        "price_ref": 100.0,
        "limit_price": 100.0,
        "quote_ts": now_ts,
        "currency": "EUR",
    }

    result = evaluate_pre_trade(tmp_path, order, now_ts)

    assert result["decision"] == "BLOCK"
    assert "DRAWDOWN_BUY_FREEZE:8.00%" in result["reasons"]
    assert "DRAWDOWN_BUY_FREEZE:800.00%" not in result["reasons"]

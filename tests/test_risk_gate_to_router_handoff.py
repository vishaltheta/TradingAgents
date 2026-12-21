from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import broker_router


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        journal_path = tmp / "trade_journal.json"
        journal_path.write_text(json.dumps({"trades": []}), encoding="utf-8")

        tca_path = tmp / "tca_feedback_report.json"
        tca_path.write_text(
            json.dumps(
                {
                    "quarantined_strategies": ["default"],
                    "strategies": {
                        "default": {"sizing_multiplier": 0.0},
                        "PEAD": {"sizing_multiplier": 0.5},
                    },
                }
            ),
            encoding="utf-8",
        )

        out_plan = tmp / "broker_routing_plan.json"
        candidates = [
            {
                "ticker": "AAPL",
                "strategy": "default",
                "side": "BUY",
                "shares": 20,
                "ref_price": 250.0,
                "notional_usd": 5000.0,
                "spread_bps": 10.0,
                "realized_vol_pct": 25.0,
            },
            {
                "ticker": "NVDA",
                "strategy": "PEAD",
                "side": "BUY",
                "shares": 40,
                "ref_price": 140.0,
                "notional_usd": 5600.0,
                "spread_bps": 28.0,
                "realized_vol_pct": 40.0,
            },
        ]

        payload = broker_router.evaluate_and_route(
            candidates=candidates,
            portfolio_equity_usd=100_000.0,
            daily_pnl_pct=-0.4,
            weekly_pnl_pct=-1.2,
            regime_posture="RISK_ON",
            journal_path=journal_path,
            tca_report_path=tca_path,
            out_plan_path=out_plan,
        )

        assert out_plan.exists()
        assert payload["risk_approved_count"] == 2
        routing = payload["routing"]
        assert routing["skipped_count"] == 1
        assert routing["routed_count"] == 1
        assert routing["routed"][0]["ticker"] == "NVDA"
        print("PASS: risk_gate -> broker_router handoff replay", payload["risk_approved_count"], routing["routed_count"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

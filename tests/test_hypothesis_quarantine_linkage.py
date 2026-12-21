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
        tca = Path(td) / "tca.json"
        tca.write_text(
            json.dumps(
                {
                    "quarantined_strategies": ["H_PEAD_BAD"],
                    "strategies": {
                        "H_PEAD_BAD": {"sizing_multiplier": 0.0},
                        "H_MOM_GOOD": {"sizing_multiplier": 0.75},
                    },
                }
            ),
            encoding="utf-8",
        )
        orders = [
            {
                "ticker": "NVDA",
                "strategy": "PEAD",
                "hypothesis_id": "H_PEAD_BAD",
                "side": "BUY",
                "shares": 20,
                "ref_price": 140.0,
                "spread_bps": 10.0,
            },
            {
                "ticker": "MSFT",
                "strategy": "PEAD",
                "hypothesis_id": "H_MOM_GOOD",
                "side": "BUY",
                "shares": 20,
                "ref_price": 400.0,
                "spread_bps": 10.0,
            },
        ]
        res = broker_router.route_approved_orders(orders, tca_report_path=tca)
        assert res["skipped_count"] == 1 and res["skipped"][0]["ticker"] == "NVDA", res
        assert res["routed_count"] == 1 and res["routed"][0]["ticker"] == "MSFT", res
        assert res["routed"][0]["sizing_multiplier"] == 0.75, res
        print("PASS: hypothesis_id-scoped quarantine and sizing multiplier")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

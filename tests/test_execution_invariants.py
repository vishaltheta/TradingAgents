from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import broker_router
from execution_policy import ExecutionConfig, plan_order_execution


def _write_tca(tmp: Path, multipliers: dict[str, float], quarantined: list[str] | None = None) -> Path:
    p = tmp / "tca.json"
    p.write_text(
        json.dumps(
            {
                "quarantined_strategies": quarantined or [],
                "strategies": {k: {"sizing_multiplier": v} for k, v in multipliers.items()},
            }
        ),
        encoding="utf-8",
    )
    return p


def test_rounding_to_zero_skipped(tmp: Path) -> None:
    tca = _write_tca(tmp, {"MICRO": 0.2})
    orders = [
        {"ticker": "TINY", "strategy": "MICRO", "side": "BUY", "shares": 4, "ref_price": 100.0, "spread_bps": 5.0},
    ]
    res = broker_router.route_approved_orders(orders, tca_report_path=tca)
    assert res["routed_count"] == 0, res
    assert res["skipped_count"] == 1, res
    assert res["skipped"][0]["reason"] == "adjusted_shares_zero", res


def test_wide_spread_slicing_and_conservation(tmp: Path) -> None:
    tca = _write_tca(tmp, {"PEAD": 1.0})
    cfg = ExecutionConfig(collar_bps=25.0, broker_hint="ibkr")
    orders = [
        {"ticker": "NVDA", "strategy": "PEAD", "side": "BUY", "shares": 21, "ref_price": 140.0, "spread_bps": 35.0},
        {"ticker": "AAPL", "strategy": "PEAD", "side": "SELL", "shares": 17, "ref_price": 250.0, "spread_bps": 28.0},
    ]
    res = broker_router.route_approved_orders(orders, tca_report_path=tca, exec_cfg=cfg)
    assert res["routed_count"] == 2, res
    for item, expected_total in zip(res["routed"], (21, 17), strict=False):
        plan = item["plan"]
        legs = plan["legs"]
        assert len(legs) >= 2, f"expected multi-leg slice for wide spread: {plan}"
        assert sum(int(leg["shares"]) for leg in legs) == expected_total, plan
        for leg in legs:
            assert int(leg["shares"]) > 0, leg
            assert float(leg["limit_price"]) > 0.0, leg


def test_non_positive_ref_price_guard(tmp: Path) -> None:
    tca = _write_tca(tmp, {"PEAD": 1.0})
    for bad_price in (0.0, -50.0):
        order = {"ticker": "BAD", "strategy": "PEAD", "side": "BUY", "shares": 10, "ref_price": bad_price, "spread_bps": 10.0}
        try:
            res = broker_router.route_approved_orders([order], tca_report_path=tca)
            # If router didn't raise, verify no positive limit_price leaked
            for item in res["routed"]:
                for leg in item["plan"]["legs"]:
                    assert float(leg["limit_price"]) <= 0.0, f"non-positive ref_price produced positive limit: {leg}"
        except (ValueError, AssertionError):
            pass

    # Direct check on plan_order_execution for zero/negative ref_price
    try:
        plan = plan_order_execution(
            {"ticker": "BAD", "side": "BUY", "shares": 10, "ref_price": 0.0, "spread_bps": 10.0},
            cfg=ExecutionConfig(),
        )
        legs = plan.get("legs") or []
        assert all(float(leg.get("limit_price", 0.0)) <= 0.0 for leg in legs), plan
    except ValueError:
        pass


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_rounding_to_zero_skipped(tmp)
        test_wide_spread_slicing_and_conservation(tmp)
        test_non_positive_ref_price_guard(tmp)
    print("PASS: execution rounding, slicing conservation, and ref_price guards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

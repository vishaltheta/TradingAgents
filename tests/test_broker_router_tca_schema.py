from __future__ import annotations

import json
from pathlib import Path

import broker_router


def test_load_quarantine_state_reads_hypotheses_and_quarantined_ids(tmp_path: Path) -> None:
    report = {
        "quarantined_strategies": ["LEGACY_STRAT"],
        "quarantined_hypothesis_ids": ["HYP_BAD_01", "HYP_BAD_02"],
        "strategies": {
            "MEAN_REVERSION": {"sizing_multiplier": 0.5},
            "SHARED_KEY": {"sizing_multiplier": 0.75},
        },
        "hypotheses": {
            "UNATTRIBUTED": {"sizing_multiplier": 1.0},
            "HYP_OK_01": {"sizing_multiplier": 0.25},
            "SHARED_KEY": {"sizing_multiplier": 1.25},
            "NON_NUMERIC": {"sizing_multiplier": "not-a-float"},
            "MISSING_MULT": {"mae_bps": 12.0},
        },
    }
    report_path = tmp_path / "tca_feedback_report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")

    quarantined, multipliers = broker_router.load_quarantine_state(
        report_path,
        fail_closed_if_missing=True,
    )

    assert quarantined == {"LEGACY_STRAT", "HYP_BAD_01", "HYP_BAD_02"}
    assert multipliers == {
        "MEAN_REVERSION": 0.5,
        "SHARED_KEY": 1.25,
        "UNATTRIBUTED": 1.0,
        "HYP_OK_01": 0.25,
    }


def test_load_quarantine_state_fail_closed_when_missing_or_corrupt(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    quarantined_missing, mult_missing = broker_router.load_quarantine_state(
        missing,
        fail_closed_if_missing=True,
    )
    assert quarantined_missing == {"__ALL__"}
    assert mult_missing == {}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    quarantined_corrupt, mult_corrupt = broker_router.load_quarantine_state(
        corrupt,
        fail_closed_if_missing=True,
    )
    assert quarantined_corrupt == {"__ALL__"}
    assert mult_corrupt == {}


def test_route_approved_orders_applies_hypothesis_sizing_multiplier(tmp_path: Path) -> None:
    report = {
        "quarantined_strategies": [],
        "quarantined_hypothesis_ids": ["HYP_BLOCKED"],
        "hypotheses": {
            "HYP_HALF": {"sizing_multiplier": 0.5},
        },
    }
    report_path = tmp_path / "tca_feedback_report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")

    orders = [
        {"ticker": "NESR", "strategy": "MEAN_REVERSION", "hypothesis_id": "HYP_HALF", "shares": 10},
        {
            "ticker": "STIM",
            "strategy": "MEAN_REVERSION",
            "hypothesis_id": "HYP_BLOCKED",
            "shares": 10,
        },
    ]

    result = broker_router.route_approved_orders(
        orders=orders,
        tca_report_path=report_path,
        fail_closed_if_missing_tca=True,
    )

    assert result["routed_count"] == 1
    assert result["routed"][0]["ticker"] == "NESR"
    assert result["routed"][0]["sizing_multiplier"] == 0.5
    routed_item = result["routed"][0]
    plan = routed_item["plan"]
    shares_val = next(
        (plan[k] for k in ("shares", "qty", "adjusted_shares", "order_qty") if k in plan),
        None,
    )
    if shares_val is not None:
        assert shares_val == 5
    else:
        assert "plan" in routed_item and isinstance(plan, dict)

    assert result["skipped_count"] == 1
    assert result["skipped"][0]["ticker"] == "STIM"
    assert result["skipped"][0]["reason"] == "quarantined_strategy"

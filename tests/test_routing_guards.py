from __future__ import annotations

import json
import math
import pytest

from risk.routing_guard_audit import (
    append_ledger_entry_raw,
    apply_routing_guard_to_sleeve,
    build_ledger_guard_summary,
)
from risk.routing_guards import RoutingDecision, evaluate_routing_guards, load_routing_policy


@pytest.fixture()
def default_policy() -> dict:
    return {
        "version": 1,
        "on_missing_telemetry": "veto",
        "spread_bps": {
            "passive_only_above": 8.0,
            "veto_above": 20.0,
        },
        "volatility_bps": {
            "throttle_above": 120.0,
            "veto_above": 250.0,
            "min_size_mult": 0.25,
        },
        "hypothesis_overrides": {
            "HYP_2026-12-22_MEAN_REVERSION": {
                "force_veto": True,
                "reason": "quarantined",
            }
        },
    }


def test_quarantined_hypothesis_is_always_vetoed(default_policy: dict) -> None:
    decision = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-22_MEAN_REVERSION",
        spread_bps=1.0,
        vol_bps=10.0,
        policy=default_policy,
    )
    assert decision == RoutingDecision(False, "VETO", 0.0, ("quarantined",))


def test_clean_telemetry_allows_full_size(default_policy: dict) -> None:
    decision = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-14_VCP",
        spread_bps=8.0,
        vol_bps=120.0,
        policy=default_policy,
    )
    assert decision.allowed is True
    assert decision.route_mode == "ALLOW"
    assert decision.size_mult == pytest.approx(1.0)
    assert decision.reasons == ()


def test_spread_between_passive_and_veto_routes_passive_only(default_policy: dict) -> None:
    decision = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-14_VCP",
        spread_bps=12.5,
        vol_bps=80.0,
        policy=default_policy,
    )
    assert decision.allowed is True
    assert decision.route_mode == "PASSIVE_ONLY"
    assert decision.size_mult == pytest.approx(1.0)


@pytest.mark.parametrize("bad_spread", [20.1, 50.0, -1.0, math.nan, math.inf, None, True])
def test_spread_veto_and_invalid_telemetry_fail_closed(default_policy: dict, bad_spread) -> None:
    decision = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-14_VCP",
        spread_bps=bad_spread,
        vol_bps=60.0,
        policy=default_policy,
    )
    assert decision.allowed is False
    assert decision.route_mode == "VETO"
    assert decision.size_mult == 0.0


@pytest.mark.parametrize("bad_vol", [250.1, 400.0, -5.0, math.nan, math.inf, None, False])
def test_volatility_veto_and_missing_telemetry_fail_closed(default_policy: dict, bad_vol) -> None:
    decision = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-14_VCP",
        spread_bps=4.0,
        vol_bps=bad_vol,
        policy=default_policy,
    )
    assert decision.allowed is False
    assert decision.route_mode == "VETO"
    assert decision.size_mult == 0.0


def test_volatility_throttling_scales_size_mult_within_bounds(default_policy: dict) -> None:
    mid = evaluate_routing_guards(
        hypothesis_id="HYP_2026-12-14_VCP",
        spread_bps=4.0,
        vol_bps=185.0,
        policy=default_policy,
    )
    assert mid.allowed is True
    assert mid.route_mode == "THROTTLED"
    assert 0.25 < mid.size_mult < 1.0


def test_load_routing_policy_missing_file_defaults_fail_closed(tmp_path) -> None:
    policy = load_routing_policy(tmp_path / "does_not_exist.json")
    assert policy["on_missing_telemetry"] == "veto"


def test_audit_helpers_and_raw_append(tmp_path, monkeypatch, default_policy: dict) -> None:
    policy_file = tmp_path / "routing_guards.json"
    policy_file.write_text(json.dumps(default_policy), encoding="utf-8")

    alloc_q, rec_q = apply_routing_guard_to_sleeve(
        hypothesis_id="HYP_2026-12-22_MEAN_REVERSION",
        base_allocation_pct=10.0,
        spread_bps=2.0,
        vol_bps=50.0,
        policy_path=policy_file,
    )
    alloc_v, rec_v = apply_routing_guard_to_sleeve(
        hypothesis_id="HYP_2026-12-14_VCP",
        base_allocation_pct=15.0,
        spread_bps=None,
        vol_bps=80.0,
        policy_path=policy_file,
    )
    assert alloc_q == 0.0 and alloc_v == 0.0

    summary = build_ledger_guard_summary(
        {
            "HYP_2026-12-22_MEAN_REVERSION": rec_q,
            "HYP_2026-12-14_VCP": rec_v,
        }
    )
    assert summary["routing_guard_vetoes"] == [
        "HYP_2026-12-14_VCP",
        "HYP_2026-12-22_MEAN_REVERSION",
    ]
    assert len(summary["routing_guard_digest"]) == 16

    ledger = tmp_path / "ledger.jsonl"
    raw_first = '{"z":1,"a":2}\n'
    ledger.write_text(raw_first, encoding="utf-8")
    append_ledger_entry_raw(ledger, {"session": "cycle_1", **summary})
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert lines[0] == '{"z":1,"a":2}'
    assert json.loads(lines[1])["session"] == "cycle_1"


def test_tca_spread_proxy_with_missing_vol_bps_forces_veto(tmp_path):
    import json
    from risk import build_shadow_sleeve_metrics
    from risk.routing_guard_audit import apply_routing_guard_to_sleeve

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tca_report = {
        "hypotheses": {
            "HYP_2026-12-14_VCP": {"rolling_slippage_bps": 4.5},
            "HYP_2026-12-22_MEAN_REVERSION": {"rolling_slippage_bps": 9.25},
        }
    }
    (logs_dir / "tca_feedback_report.json").write_text(
        json.dumps(tca_report), encoding="utf-8"
    )

    policy_path = tmp_path / "routing_guards.json"
    policy_path.write_text(
        json.dumps(
            {
                "version": 1,
                "on_missing_telemetry": "veto",
                "spread_bps": {"passive_only_above": 8.0, "veto_above": 20.0},
                "volatility_bps": {
                    "throttle_above": 120.0,
                    "veto_above": 250.0,
                    "min_size_mult": 0.25,
                },
                "hypothesis_overrides": {},
            }
        ),
        encoding="utf-8",
    )

    spread_proxy = build_shadow_sleeve_metrics._extract_tca_spread_proxy_bps(
        tmp_path,
        ["HYP_2026-12-14_VCP", "HYP_2026-12-22_MEAN_REVERSION"],
    )
    assert spread_proxy == 9.25

    guarded_alloc, audit_record = apply_routing_guard_to_sleeve(
        hypothesis_id="default_sleeve",
        base_allocation_pct=10.0,
        spread_bps=spread_proxy,
        vol_bps=None,
        policy_path=policy_path,
    )

    assert guarded_alloc == 0.0
    assert audit_record["allowed"] is False
    assert audit_record["route_mode"] == "VETO"
    assert audit_record["size_mult"] == 0.0
    assert audit_record["telemetry_present"] is False
    assert audit_record["guarded_allocation_pct"] == 0.0


def test_extract_warehouse_vol_bps_fallback_and_missing_fail_closed(tmp_path):
    from pathlib import Path
    from risk.build_shadow_sleeve_metrics import _extract_warehouse_vol_bps
    from risk.routing_guard_audit import apply_routing_guard_to_sleeve

    # Missing warehouse/bars returns None and stays fail-closed (VETO)
    assert _extract_warehouse_vol_bps(tmp_path) is None
    alloc, audit = apply_routing_guard_to_sleeve(
        spread_bps=4.0,
        vol_bps=None,
        base_allocation_pct=10.0,
        hypothesis_id="HYP_2026-12-22_MEAN_REVERSION",
        policy_path=Path("config/routing_guards.json"),
    )
    assert alloc == 0.0
    assert audit["allowed"] is False
    assert audit["telemetry_present"] is False

    # Valid parquet bars produce finite positive realized vol in bps
    try:
        import duckdb
    except Exception:
        return
    bar_dir = tmp_path / "warehouse" / "bars" / "run_date=2026-12-22"
    bar_dir.mkdir(parents=True, exist_ok=True)
    parquet_file = bar_dir / "bars.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            f"""
            COPY (
                SELECT * FROM (VALUES
                    ('AAA', '2026-12-15', 100.0),
                    ('AAA', '2026-12-16', 102.0),
                    ('AAA', '2026-12-17', 99.0),
                    ('AAA', '2026-12-18', 103.0),
                    ('AAA', '2026-12-21', 101.0),
                    ('AAA', '2026-12-22', 104.0)
                ) AS t(symbol, date, close)
            ) TO '{parquet_file}' (FORMAT PARQUET)
            """
        )
    finally:
        con.close()

    vol_bps = _extract_warehouse_vol_bps(tmp_path, min_obs=3)
    assert vol_bps is not None
    assert vol_bps > 0.0

#!/usr/bin/env python3
"""Unit tests for fail-closed contracts and promotion/demotion gates."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = ROOT / "risk" / "evaluate_promotion_gates.py"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _run_gate(root: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--root", str(root), *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )


def _base_policy() -> dict:
    return {
        "version": 1,
        "model_tag": "llama3.2:latest",
        "shadow_gate": {
            "min_shadow_runs": 10,
            "min_shadow_fills": 25,
            "min_attribution_coverage": 0.90,
            "max_mean_slippage_bps": 25.0,
            "max_abs_mae_bps": 150.0,
            "require_zero_quarantined_hypotheses": True,
            "max_json_schema_errors": 0,
            "max_latency_p95_ms": 8000,
        },
        "cap_tiers": [
            {"tier": "SHADOW_ONLY", "max_allocation_pct": 0.0, "min_days_in_prior_tier": 0},
            {"tier": "CANARY_1", "max_allocation_pct": 2.0, "min_days_in_prior_tier": 5},
            {"tier": "CANARY_2", "max_allocation_pct": 5.0, "min_days_in_prior_tier": 10},
            {"tier": "STANDARD", "max_allocation_pct": 10.0, "min_days_in_prior_tier": 15},
        ],
        "demotion": {
            "quarantined_hypothesis_forces_tier": "SHADOW_ONLY",
            "slippage_breach_steps_down": 1,
        },
    }


def test_strict_rejects_missing_and_corrupt_inputs(tmp_path: Path | None = None) -> None:
    def _run_in(d: Path) -> None:
        res_missing = _run_gate(d, "--strict")
        assert res_missing.returncode == 2
        assert "fail-closed gate check failed" in res_missing.stderr

        _write_json(d / "risk" / "promotion_policy.json", _base_policy())
        _write_json(d / "logs" / "tca_feedback_report.json", {"hypotheses": {}})
        (d / "logs" / "shadow_sleeve_metrics.json").write_text("{not-json", encoding="utf-8")

        res_corrupt = _run_gate(d, "--strict")
        assert res_corrupt.returncode == 2
        assert "corrupt JSON input" in res_corrupt.stderr

    if tmp_path is not None:
        _run_in(tmp_path)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            _run_in(Path(tmp))


def test_max_age_hours_rejects_stale_tca_report(tmp_path: Path | None = None) -> None:
    def _run_in(d: Path) -> None:
        stale_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=200)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        _write_json(d / "risk" / "promotion_policy.json", _base_policy())
        _write_json(
            d / "logs" / "tca_feedback_report.json",
            {"generated_at_utc": stale_ts, "hypotheses": {}, "quarantined_hypothesis_ids": []},
        )
        _write_json(
            d / "logs" / "shadow_sleeve_metrics.json",
            {
                "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "candidates": {},
            },
        )
        res = _run_gate(d, "--strict", "--max-age-hours", "24")
        assert res.returncode == 2
        assert "tca_report is stale" in res.stderr

    if tmp_path is not None:
        _run_in(tmp_path)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            _run_in(Path(tmp))


def test_quarantine_forces_shadow_only_demotion(tmp_path: Path | None = None) -> None:
    def _run_in(d: Path) -> None:
        now_ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_json(d / "risk" / "promotion_policy.json", _base_policy())
        _write_json(
            d / "logs" / "tca_feedback_report.json",
            {
                "generated_at_utc": now_ts,
                "quarantined_hypothesis_ids": ["H-99"],
                "hypotheses": {"H-99": {"rolling_slippage_bps": 4.0, "mae_bps": 20.0}},
            },
        )
        _write_json(
            d / "logs" / "promotion_gates.json",
            {
                "candidates": {
                    "sleeve_a": {"approved_tier": "CANARY_2", "prompt_hash": "abc123"}
                }
            },
        )
        _write_json(
            d / "logs" / "shadow_sleeve_metrics.json",
            {
                "generated_at_utc": now_ts,
                "candidates": {
                    "sleeve_a": {
                        "hypothesis_ids": ["H-99"],
                        "shadow_runs": 20,
                        "shadow_fills": 50,
                        "attribution_coverage": 1.0,
                        "json_schema_errors": 0,
                        "latency_p95_ms": 1200,
                        "prompt_hash": "abc123",
                        "days_in_current_tier": 12,
                    }
                },
            },
        )
        res = _run_gate(d, "--strict", "--max-age-hours", "24")
        assert res.returncode == 0, res.stderr

        out = json.loads((d / "logs" / "promotion_gates.json").read_text(encoding="utf-8"))
        cand = out["candidates"]["sleeve_a"]
        assert cand["approved_tier"] == "SHADOW_ONLY"
        assert cand["decision"] == "DEMOTED_QUARANTINE"
        assert "quarantined_hypothesis" in cand["failures"]

    if tmp_path is not None:
        _run_in(tmp_path)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            _run_in(Path(tmp))


def main() -> None:
    test_strict_rejects_missing_and_corrupt_inputs()
    test_max_age_hours_rejects_stale_tca_report()
    test_quarantine_forces_shadow_only_demotion()
    print("PASS: all promotion gate unit tests succeeded")


if __name__ == "__main__":
    main()


def test_mae_gate_ignores_low_sample_unquarantined_and_enforces_at_threshold(tmp_path, monkeypatch):
    import json
    import sys

    import risk.evaluate_promotion_gates as gate_mod

    root = tmp_path
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "risk").mkdir(parents=True, exist_ok=True)

    policy = {
        "version": 1,
        "model_tag": "llama3.2:latest",
        "shadow_gate": {
            "min_shadow_runs": 1,
            "min_shadow_fills": 1,
            "min_attribution_coverage": 0.9,
            "max_mean_slippage_bps": 25.0,
            "max_abs_mae_bps": 150.0,
            "min_mae_samples": 5,
            "require_zero_quarantined_hypotheses": True,
            "max_json_schema_errors": 0,
            "max_latency_p95_ms": 8000,
            "require_walk_forward_oos_gate": False,
        },
        "cap_tiers": [
            {"tier": "SHADOW_ONLY", "max_allocation_pct": 0.0, "min_days_in_prior_tier": 0},
            {"tier": "CANARY_1", "max_allocation_pct": 2.0, "min_days_in_prior_tier": 5},
        ],
        "demotion": {
            "quarantined_hypothesis_forces_tier": "SHADOW_ONLY",
            "slippage_breach_steps_down": 1,
        },
    }
    policy_path = root / "risk" / "promotion_policy.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")

    shadow_path = root / "logs" / "shadow_sleeve_metrics.json"
    shadow_path.write_text(
        json.dumps(
            {
                "candidates": {
                    "default_sleeve": {
                        "hypothesis_ids": ["HYP_LOW", "HYP_HIGH", "HYP_QUAR"],
                        "shadow_runs": 2,
                        "shadow_fills": 6,
                        "attribution_coverage": 1.0,
                        "json_schema_errors": 0,
                        "latency_p95_ms": 100,
                        "prompt_hash": "h1",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    out_path = root / "logs" / "promotion_gates.json"

    def run_with_tca(hypotheses_payload, quarantined_ids):
        tca_path = root / "logs" / "tca_feedback_report.json"
        tca_path.write_text(
            json.dumps(
                {
                    "quarantined_hypothesis_ids": quarantined_ids,
                    "hypotheses": hypotheses_payload,
                }
            ),
            encoding="utf-8",
        )
        argv = [
            "evaluate_promotion_gates.py",
            "--root", str(root),
            "--policy", str(policy_path),
            "--tca-report", str(tca_path),
            "--shadow-metrics", str(shadow_path),
            "--out", str(out_path),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        rc = gate_mod.main()
        assert rc == 0
        data = json.loads(out_path.read_text(encoding="utf-8"))
        return data["candidates"]["default_sleeve"]["failures"]

    # 1. Low-sample, unquarantined spike (-1137.93) is ignored
    failures = run_with_tca(
        {
            "HYP_LOW": {"n_fills": 1, "mae_bps": -1137.93, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_HIGH": {"n_fills": 5, "mae_bps": -50.0, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_QUAR": {"n_fills": 1, "mae_bps": -10.0, "quarantined": False, "rolling_slippage_bps": 0.0},
        },
        [],
    )
    assert "mae_bps" not in failures

    # 2. At/above min_mae_samples (n_fills=5), mae_bps breach triggers failure
    failures = run_with_tca(
        {
            "HYP_LOW": {"n_fills": 1, "mae_bps": -1137.93, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_HIGH": {"n_fills": 5, "mae_bps": -200.0, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_QUAR": {"n_fills": 1, "mae_bps": -10.0, "quarantined": False, "rolling_slippage_bps": 0.0},
        },
        [],
    )
    assert "mae_bps" in failures

    # 3. Quarantined hypothesis overrides low sample count for mae_bps check
    failures = run_with_tca(
        {
            "HYP_LOW": {"n_fills": 1, "mae_bps": -10.0, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_HIGH": {"n_fills": 5, "mae_bps": -50.0, "quarantined": False, "rolling_slippage_bps": 0.0},
            "HYP_QUAR": {"n_fills": 1, "mae_bps": -200.0, "quarantined": True, "rolling_slippage_bps": 0.0},
        },
        ["HYP_QUAR"],
    )
    assert "mae_bps" in failures
    assert "quarantined_hypothesis" in failures

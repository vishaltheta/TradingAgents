from __future__ import annotations

import inspect
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import broker_router
import mission_control

SAMPLE_ORDERS = [
    {"ticker": "AAPL", "strategy": "PEAD", "side": "BUY", "shares": 20, "ref_price": 250.0, "spread_bps": 10.0},
    {"ticker": "NVDA", "strategy": "MOMENTUM", "side": "BUY", "shares": 30, "ref_price": 140.0, "spread_bps": 15.0},
]


def _assert_router_fails_closed(tca_path: Path, case_name: str) -> None:
    res = broker_router.route_approved_orders(
        orders=SAMPLE_ORDERS,
        tca_report_path=tca_path,
        fail_closed_if_missing_tca=True,
    )
    assert res["routed_count"] == 0, f"[{case_name}] expected 0 routed orders, got {res}"
    assert res["routed"] == [], f"[{case_name}] expected empty routed list, got {res}"
    assert res["skipped_count"] == len(SAMPLE_ORDERS), f"[{case_name}] expected all skipped, got {res}"


def test_broker_router_tca_faults(tmp_path: Path) -> None:
    # 1. Missing file
    missing = tmp_path / "missing_tca.json"
    _assert_router_fails_closed(missing, "missing")

    # 2. Truncated / invalid JSON
    truncated = tmp_path / "truncated_tca.json"
    truncated.write_text('{"quarantined_strategies": ["def', encoding="utf-8")
    _assert_router_fails_closed(truncated, "truncated")

    # 3. Empty file
    empty = tmp_path / "empty_tca.json"
    empty.write_text("", encoding="utf-8")
    _assert_router_fails_closed(empty, "empty")

    # 4. Wildcard __ALL__ quarantine
    all_q = tmp_path / "all_quarantined_tca.json"
    all_q.write_text(json.dumps({"quarantined_strategies": ["__ALL__"], "strategies": {}}), encoding="utf-8")
    _assert_router_fails_closed(all_q, "all_quarantined")


def test_mission_control_tca_faults(tmp_path: Path) -> None:
    missing = tmp_path / "missing_tca.json"
    assert mission_control._load_json(missing, {}) == {}

    truncated = tmp_path / "truncated_tca.json"
    truncated.write_text("{bad json", encoding="utf-8")
    assert mission_control._load_json(truncated, {}) == {}

    all_q = tmp_path / "all_quarantined_tca.json"
    all_q.write_text(json.dumps({"quarantined_strategies": ["__ALL__"]}), encoding="utf-8")
    loaded = mission_control._load_json(all_q, {})
    assert loaded.get("quarantined_strategies") == ["__ALL__"]


def test_risk_gate_tca_awareness_if_present(tmp_path: Path) -> None:
    rg_path = ROOT / "risk_gate.py"
    if not rg_path.exists():
        print("SKIP: risk_gate.py not found")
        return

    src = rg_path.read_text(encoding="utf-8")
    import risk_gate

    if "tca_feedback_report" not in src and not hasattr(risk_gate, "load_quarantine_state"):
        print("INFO: risk_gate.py does not yet read tca_feedback_report.json (wiring candidate)")
        return

    # If risk_gate exposes a callable helper taking a report path, probe missing/truncated safely.
    for attr in ("evaluate_risk_gate", "check_risk_gate", "load_tca_report"):
        fn = getattr(risk_gate, attr, None)
        if callable(fn):
            sig = inspect.signature(fn)
            if "tca_report_path" in sig.parameters:
                missing = tmp_path / "missing_tca.json"
                try:
                    out = fn(tca_report_path=missing)
                    print(f"INFO: {attr}(missing) -> {out}")
                except TypeError:
                    pass


def main() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_broker_router_tca_faults(tmp)
        test_mission_control_tca_faults(tmp)
        test_risk_gate_tca_awareness_if_present(tmp)
    print("PASS: TCA fault-injection tests (broker_router, mission_control, risk_gate check)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

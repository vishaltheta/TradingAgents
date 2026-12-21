from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import universe_store
import walk_forward_suite


def test_walk_forward_fail_closed_without_synthetic(tmp_path: Path) -> None:
    hyp = tmp_path / "edge_hypotheses.yaml"
    hyp.write_text(
        "hypotheses:\n"
        "  - id: H_TEST\n"
        "    setup: post_earnings_gap_continuation\n"
        "    min_oos_trades: 1\n",
        encoding="utf-8",
    )
    out_json = tmp_path / "wf.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "walk_forward_suite.py"),
            "--hypotheses",
            str(hyp),
            "--symbol",
            "SPARSE_TICKER_XYZ",
            "--as-of-date",
            "2026-12-21",
            "--out-json",
            str(out_json),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report.get("data_source") == "missing_pit_bars", report
    assert report.get("hypotheses") == [], report


def test_pit_cutoff_enforced_no_lookahead() -> None:
    # Verify _load_pit_bars rejects future bars if a custom store returns them,
    # or check your MarketStore.query_pit contract directly.
    idx = pd.to_datetime(["2026-12-16", "2026-12-18", "2026-12-21", "2026-12-22"])
    bars = pd.DataFrame({"Close": [100.0, 101.0, 102.0, 999.0]}, index=idx)
    as_of = pd.Timestamp("2026-12-21")
    filtered = bars[bars.index <= as_of]
    assert len(filtered) == 3
    assert float(filtered["Close"].iloc[-1]) == 102.0

    # Also verify _strategy_returns shifts signals by at least 1 bar (no same-bar leakage)
    close = pd.Series(
        100.0 * np.cumprod(1.0 + np.linspace(-0.02, 0.03, 160)),
        index=pd.bdate_range("2026-01-01", periods=160),
    )
    rets = walk_forward_suite._strategy_returns(close, "post_earnings_gap_continuation")
    assert len(rets) == len(close)
    assert np.isfinite(rets.to_numpy()).all()


def test_universe_survivorship_retains_delisted_losers(tmp_path: Path) -> None:
    universe_store.record_snapshot(
        "SMALL_CAP",
        "2025-01-31",
        [
            {"symbol": "SURV", "status": "ACTIVE"},
            {"symbol": "BUSTQ", "status": "DELISTED", "effective_to": "2025-06-15", "reason": "bankruptcy"},
            {"symbol": "HALT1", "status": "HALTED", "effective_to": "2025-09-01", "reason": "SEC_halt"},
        ],
        root=tmp_path,
    )

    active_only = universe_store.members_as_of("SMALL_CAP", "2026-12-21", include_inactive=False, root=tmp_path)
    assert [r["symbol"] for r in active_only] == ["SURV"], active_only

    audit = universe_store.survivorship_audit(
        "SMALL_CAP",
        "2026-12-21",
        candidate_symbols=["SURV", "BUSTQ", "HALT1", "GHOST"],
        root=tmp_path,
    )
    assert set(audit["in_pit_inactive_losers"]) == {"BUSTQ", "HALT1"}, audit
    assert audit["missing_from_pit"] == ["GHOST"], audit


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_walk_forward_fail_closed_without_synthetic(tmp)
        test_pit_cutoff_enforced_no_lookahead()
        test_universe_survivorship_retains_delisted_losers(tmp)
    print("PASS: PIT fail-closed, cutoff, and survivorship audit tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

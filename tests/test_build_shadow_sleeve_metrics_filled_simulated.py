from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def test_filled_simulated_quarantine_exclusion_and_coverage_math(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    oms_path = tmp_path / "oms.sqlite"
    out_path = tmp_path / "shadow_sleeve_metrics.json"
    tca_path = tmp_path / "tca_feedback_report.json"

    risk_link = tmp_path / "risk"
    os.symlink(repo_root / "risk", risk_link)

    tca_path.write_text(
        json.dumps({"generated_at_utc": "2026-12-30T00:00:00Z", "hypotheses": {}}),
        encoding="utf-8",
    )

    con = sqlite3.connect(oms_path)
    try:
        con.execute(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                run_date TEXT,
                ticker TEXT,
                status TEXT,
                strategy_id TEXT,
                hypothesis_id TEXT,
                quarantine_reason TEXT
            )
            """
        )
        rows = [
            (1, "2026-12-14", "IMMP", "FILLED_SIMULATED", "VCP", "HYP_2026-12-14_VCP", None),
            (2, "2026-12-22", "BGC", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", None),
            (3, "2026-12-22", "HIW", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", None),
            (4, "2026-12-22", "NESR", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", None),
            (5, "2026-12-22", "NESR", "UNKNOWN", "default", "", "orphan_default_nesr_missing_tca"),
            (6, "2026-12-22", "NESR", "UNKNOWN", "default", "", "orphan_default_nesr_missing_tca"),
            (7, "2026-12-22", "SPB", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", None),
            (8, "2026-12-22", "STIM", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", None),
            # Quarantined FILLED_SIMULATED row must be excluded from shadow_fills,
            # while remaining inside the attribution_coverage denominator.
            (9, "2026-12-22", "NESR", "FILLED_SIMULATED", "MEAN_REVERSION", "HYP_2026-12-22_MEAN_REVERSION", "missing_tca"),
        ]
        con.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()

    script = repo_root / "risk/build_shadow_sleeve_metrics.py"
    res = subprocess.run(
        [
            sys.executable,
            str(script),
            "--root",
            str(tmp_path),
            "--oms-db",
            "oms.sqlite",
            "--tca-report",
            "tca_feedback_report.json",
            "--out",
            "shadow_sleeve_metrics.json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    metrics = json.loads(out_path.read_text(encoding="utf-8"))
    cand = metrics["candidates"]["default_sleeve"]
    assert cand["shadow_fills"] == 6
    assert cand["attribution_coverage"] == 0.7778
    assert cand["shadow_runs"] == 2
    assert cand["hypothesis_ids"] == ["HYP_2026-12-14_VCP", "HYP_2026-12-22_MEAN_REVERSION"]

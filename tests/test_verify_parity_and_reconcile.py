from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mission_control


def test_compose_env_keys() -> None:
    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for key in ("TZ:", "ENABLE_PIT_FEEDS:", "ENABLE_PAPER_EXEC:"):
        assert compose_text.count(key) >= 2, f"Expected {key} on both services in docker-compose.yml"


def test_journal_and_tca_reconciliation(tmp: Path) -> None:
    journal = tmp / "trade_journal.json"
    journal.write_text(
        json.dumps(
            {
                "trades": [
                    {"ticker": "SAP", "status": "CLOSED_PAPER", "simulated_pnl_eur": 150.0, "strategy": "PEAD"},
                    {"ticker": "NVDA", "status": "OPEN_PAPER", "shares": 10, "entry_price": 140.0, "strategy": "PEAD"},
                ]
            }
        ),
        encoding="utf-8",
    )
    tca = tmp / "tca_feedback_report.json"
    tca.write_text(
        json.dumps(
            {
                "quarantined_strategies": ["BROKEN_HYP"],
                "strategies": {"PEAD": {"sizing_multiplier": 1.0}},
            }
        ),
        encoding="utf-8",
    )

    trades = mission_control._load_journal(journal)
    closed_pnl = sum(mission_control._extract_pnl(t) for t in trades if t.get("status") == "CLOSED_PAPER")
    open_notional = sum(mission_control._extract_notional(t) for t in trades if t.get("status") == "OPEN_PAPER")
    tca_doc = mission_control._load_json(tca, {})

    assert closed_pnl == 150.0
    assert open_notional == 1400.0
    assert "PEAD" not in set(tca_doc.get("quarantined_strategies") or [])


def main() -> int:
    test_compose_env_keys()
    with tempfile.TemporaryDirectory() as td:
        test_journal_and_tca_reconciliation(Path(td))
    print("PASS: compose env parity and journal/TCA reconciliation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_portfolio_risk():
    spec = importlib.util.spec_from_file_location("portfolio_risk", ROOT / "risk" / "portfolio_risk.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_validate_journal():
    script_path = ROOT / "scripts" / "validate_journal_schema.py"
    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("validate_journal_schema", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.validate_journal


def test_position_notional_eur_scales_with_fx() -> None:
    pr = _load_portfolio_risk()

    pos_usd = {"symbol": "AAPL", "qty": 10, "entry_price": 100.0, "currency": "USD", "side": "BUY"}
    assert pr.position_notional_eur(pos_usd, 0.90) == 900.0
    assert pr.position_notional_eur(pos_usd, 1.10) == 1100.0

    pos_eur = {"symbol": "SAP", "qty": 10, "entry_price": 100.0, "currency": "EUR", "side": "BUY"}
    assert pr.position_notional_eur(pos_eur, 0.90) == 1000.0

    pos_short_usd = {"symbol": "AAPL", "qty": 10, "entry_price": 100.0, "currency": "USD", "side": "SELL"}
    assert pr.position_notional_eur(pos_short_usd, 0.90) == -900.0


def test_validate_journal_flags_invalid_fx_bounds(tmp_path: pathlib.Path) -> None:
    validate_journal = _load_validate_journal()
    journal_path = tmp_path / "trade_journal.json"

    # Try common journal shapes (list or dict with trades/entries/positions)
    payloads = [
        [{"symbol": "AAPL", "status": "OPEN_PAPER", "qty": 10, "entry_price": 100.0, "fx_rate": 99.0}],
        {"trades": [{"symbol": "AAPL", "status": "OPEN_PAPER", "qty": 10, "entry_price": 100.0, "fx_usd_to_eur": 99.0}]},
        {"entries": [{"symbol": "AAPL", "status": "OPEN_PAPER", "qty": 10, "entry_price": 100.0, "fx": {"usd_to_eur": 99.0}}]},
    ]

    errors_found = []
    for payload in payloads:
        journal_path.write_text(json.dumps(payload), encoding="utf-8")
        errs = validate_journal(journal_path, min_fx=0.5, max_fx=2.0)
        if errs:
            errors_found.extend(errs)
            break

    assert errors_found, (
        "validate_journal did not flag fx=99.0; inspect validate_journal_schema.py FX extraction/bounds logic"
    )

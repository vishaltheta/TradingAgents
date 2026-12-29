from __future__ import annotations

import json
import math
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from state_reconciler import reconcile_state  # noqa: E402


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _assert_close(actual: float, expected: float, tol: float = 1e-2, label: str = "") -> None:
    if not math.isclose(actual, expected, abs_tol=tol):
        raise AssertionError(f"{label}: expected {expected}, got {actual}")
try:
    import pytest  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    pytest = None  # type: ignore


def _fixture(fn):
    if pytest is not None:
        return pytest.fixture(fn)
    return fn


@_fixture
def base_dir(tmp_path: Path) -> Path:
    return tmp_path



def test_catches_and_repairs_fx_cash_and_slot_drift(base_dir: Path) -> None:
    starting_equity = 10_000.0
    max_open_positions = 5

    # Fixture: 1 closed trade (-966.33 EUR) + 2 OPEN_PAPER trades with explicit stored FX rates
    journal = [
        {
            "ticker": "CLOSED1",
            "status": "CLOSED_PAPER",
            "side": "BUY",
            "shares": 100,
            "entry_price": 10.0,
            "exit_price": 0.3367,
            "simulated_pnl_eur": -966.33,
            "tca": {"entry": {"fx_rate": 0.92}},
        },
        {
            "ticker": "IMMP",
            "status": "OPEN_PAPER",
            "side": "BUY",
            "shares": 417,
            "entry_price": 2.0,
            "tca": {"entry": {"fx_rate": 0.90}},
        },
        {
            "ticker": "ONMD",
            "status": "OPEN_PAPER",
            "side": "BUY",
            "shares": 424,
            "entry_price": 1.5,
            "tca": {"entry": {"fx_rate": 0.95}},
        },
    ]
    _write_json(base_dir / "trade_journal.json", journal)

    # Deliberately drifted projections (simulating the exact bugs seen earlier)
    _write_json(
        base_dir / "portfolio_state.json",
        {
            "mode": "PAPER",
            "currency": "EUR",
            "starting_equity": starting_equity,
            "current_equity": starting_equity,
            "peak_equity": starting_equity,
            "cash": 9628.80,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
        },
    )
    _write_json(
        base_dir / "live_guard_status.json",
        {
            "allow_new_entries": True,
            "kill_switch_tripped": False,
            "current_equity": starting_equity,
            "open_positions": 1,
            "available_slots": 4,
            "reasons": [],
        },
    )

    # Current FX moved to 1.00 EUR/USD; marks equal entry prices so price PnL is 0,
    # isolating FX-cost-basis vs mark-to-market behavior.
    marks_usd = {"IMMP": 2.0, "ONMD": 1.5}
    current_fx = 1.00

    portfolio, guard = reconcile_state(
        repo_dir=base_dir,
        starting_equity=starting_equity,
        max_open_positions=max_open_positions,
        current_usd_to_eur=current_fx,
        marks_usd=marks_usd,
    )

    expected_cost_eur = (417 * 2.0 * 0.90) + (424 * 1.5 * 0.95)  # 750.60 + 604.20 = 1354.80
    expected_mkt_eur = (417 * 2.0 * 1.00) + (424 * 1.5 * 1.00)   # 834.00 + 636.00 = 1470.00
    expected_unrealized = expected_mkt_eur - expected_cost_eur
    expected_realized = -966.33
    expected_equity = starting_equity + expected_realized + expected_unrealized
    expected_cash = starting_equity + expected_realized - expected_cost_eur

    # 1. Slot drift caught & repaired
    assert guard["open_positions"] == 2, f"Expected 2 open positions, got {guard['open_positions']}"
    assert guard["available_slots"] == max_open_positions - 2

    # 2. Realized P&L & cash drift caught & repaired
    _assert_close(portfolio["realized_pnl"], expected_realized, label="realized_pnl")
    _assert_close(portfolio["cash"], expected_cash, label="cash")

    # 3. FX cost-basis & equity drift caught & repaired
    _assert_close(portfolio["open_cost_basis_eur"], expected_cost_eur, label="open_cost_basis_eur")
    _assert_close(portfolio["unrealized_pnl"], expected_unrealized, label="unrealized_pnl")
    _assert_close(portfolio["current_equity"], expected_equity, label="current_equity")
    _assert_close(guard["current_equity"], expected_equity, label="guard.current_equity")

    # 4. On-disk files match returned projections
    disk_portfolio = json.loads((base_dir / "portfolio_state.json").read_text(encoding="utf-8"))
    disk_guard = json.loads((base_dir / "live_guard_status.json").read_text(encoding="utf-8"))
    assert disk_portfolio["cash"] == portfolio["cash"]
    assert disk_guard["open_positions"] == guard["open_positions"]


def test_manual_kill_switch_lock_survives_reconciliation(base_dir: Path) -> None:
    _write_json(base_dir / "trade_journal.json", [])
    _write_json(base_dir / "live_guard_status.json", {"kill_switch_manual_lock": True})

    _, guard = reconcile_state(repo_dir=base_dir)
    assert guard["kill_switch_tripped"] is True
    assert guard["allow_new_entries"] is False


# --- threshold parity checks (8% drawdown / 5% weekly loss) ---
def test_drawdown_and_weekly_loss_thresholds_match_kill_switch(tmp_path: Path) -> None:
    import json
    from datetime import datetime, timezone

    import state_reconciler

    assert state_reconciler.MAX_DRAWDOWN_PCT == 8.0
    assert state_reconciler.MAX_WEEKLY_LOSS_PCT == 5.0

    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    iso_year, iso_week, _ = now.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    # 1. Sub-threshold control: 4% drawdown & 4% weekly loss (with daily limit raised out of the way)
    sub_dir = tmp_path / "sub_threshold"
    sub_dir.mkdir()
    (sub_dir / "trade_journal.json").write_text(
        json.dumps([
            {
                "status": "CLOSED_PAPER",
                "simulated_pnl_eur": -400.0,
            }
        ]),
        encoding="utf-8",
    )
    (sub_dir / "portfolio_state.json").write_text(
        json.dumps({
            "peak_equity": 10000.0,
            "daily_anchor_date": today_str,
            "daily_start_equity": 10000.0,
            "weekly_anchor_key": week_key,
            "weekly_start_equity": 10000.0,
        }),
        encoding="utf-8",
    )
    _, guard_ok = state_reconciler.reconcile_state(
        repo_dir=sub_dir,
        starting_equity=10000.0,
        daily_loss_limit_pct=10.0,
    )
    assert guard_ok["drawdown_pct"] == 4.0
    assert guard_ok["weekly_loss_pct"] == 4.0
    assert guard_ok["kill_switch_tripped"] is False
    assert guard_ok["allow_new_entries"] is True

    # 2. Exact 8% drawdown breach
    dd_dir = tmp_path / "drawdown_8pct"
    dd_dir.mkdir()
    (dd_dir / "trade_journal.json").write_text(
        json.dumps([
            {
                "status": "CLOSED_PAPER",
                "simulated_pnl_eur": -800.0,
            }
        ]),
        encoding="utf-8",
    )
    (dd_dir / "portfolio_state.json").write_text(
        json.dumps({
            "peak_equity": 10000.0,
            "daily_anchor_date": today_str,
            "daily_start_equity": 10000.0,
            "weekly_anchor_key": week_key,
            "weekly_start_equity": 10000.0,
        }),
        encoding="utf-8",
    )
    _, guard_dd = state_reconciler.reconcile_state(
        repo_dir=dd_dir,
        starting_equity=10000.0,
        daily_loss_limit_pct=20.0,
    )
    assert guard_dd["drawdown_pct"] == 8.0
    assert guard_dd["kill_switch_tripped"] is True
    assert guard_dd["allow_new_entries"] is False
    assert any("max_drawdown" in r and "8.00%" in r for r in guard_dd["reasons"])

    # 3. Exact 5% weekly loss breach (legacy 7% would have missed this)
    wk_dir = tmp_path / "weekly_5pct"
    wk_dir.mkdir()
    (wk_dir / "trade_journal.json").write_text(
        json.dumps([
            {
                "status": "CLOSED_PAPER",
                "simulated_pnl_eur": -500.0,
            }
        ]),
        encoding="utf-8",
    )
    (wk_dir / "portfolio_state.json").write_text(
        json.dumps({
            "peak_equity": 10000.0,
            "daily_anchor_date": today_str,
            "daily_start_equity": 10000.0,
            "weekly_anchor_key": week_key,
            "weekly_start_equity": 10000.0,
        }),
        encoding="utf-8",
    )
    _, guard_wk = state_reconciler.reconcile_state(
        repo_dir=wk_dir,
        starting_equity=10000.0,
        daily_loss_limit_pct=20.0,
    )
    assert guard_wk["weekly_loss_pct"] == 5.0
    assert guard_wk["kill_switch_tripped"] is True
    assert guard_wk["allow_new_entries"] is False
    assert any("weekly_loss_limit" in r and "5.00%" in r for r in guard_wk["reasons"])


def test_daily_loss_threshold_matches_kill_switch() -> None:
    import inspect

    import live_kill_switch
    import state_reconciler

    assert state_reconciler.MAX_DAILY_LOSS_PCT == live_kill_switch.MAX_DAILY_LOSS_PCT == 2.0

    sig = inspect.signature(state_reconciler.reconcile_state)
    default_daily = sig.parameters["daily_loss_limit_pct"].default
    assert default_daily == state_reconciler.MAX_DAILY_LOSS_PCT


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        test_catches_and_repairs_fx_cash_and_slot_drift(d)
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        test_manual_kill_switch_lock_survives_reconciliation(d)
    with tempfile.TemporaryDirectory() as tmp:
        test_drawdown_and_weekly_loss_thresholds_match_kill_switch(Path(tmp))
    test_daily_loss_threshold_matches_kill_switch()
    print("PASS: all state reconciliation invariant tests succeeded")


if __name__ == "__main__":
    main()

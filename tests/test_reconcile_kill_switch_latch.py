import json
from pathlib import Path

import state_reconciler


def test_reconcile_state_preserves_kill_switch_latch(tmp_path: Path, monkeypatch) -> None:
    guard_path = tmp_path / "live_guard_status.json"
    prior_reason = "Drawdown 9.66% >= 8.0% limit"
    guard_path.write_text(
        json.dumps(
            {
                "timestamp_utc": "2026-12-28T09:00:00+00:00",
                "allow_new_entries": False,
                "kill_switch_tripped": True,
                "kill_switch_manual_lock": True,
                "reasons": [prior_reason],
                "source_of_truth": "live_kill_switch.py",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "trade_journal.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "portfolio_state.json").write_text(
        json.dumps({"current_equity": 9500.0, "peak_equity": 10000.0}),
        encoding="utf-8",
    )
    (tmp_path / "open_positions.json").write_text("[]\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    portfolio_state, guard_status = state_reconciler.reconcile_state(tmp_path)
    persisted = json.loads(guard_path.read_text(encoding="utf-8"))

    assert isinstance(portfolio_state, dict)
    for snap in (guard_status, persisted):
        assert snap["kill_switch_tripped"] is True
        assert snap["allow_new_entries"] is False
        assert prior_reason in snap.get("reasons", [])


def test_reconcile_state_preserves_tripped_latch_without_manual_lock(tmp_path: Path, monkeypatch) -> None:
    guard_path = tmp_path / "live_guard_status.json"
    prior_reason = "Drawdown 9.66% >= 8.0% limit"
    guard_path.write_text(
        json.dumps(
            {
                "timestamp_utc": "2026-12-28T09:00:00+00:00",
                "allow_new_entries": False,
                "kill_switch_tripped": True,
                "kill_switch_manual_lock": False,
                "reasons": [prior_reason],
                "source_of_truth": "live_kill_switch.py",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "trade_journal.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "portfolio_state.json").write_text(
        json.dumps({"current_equity": 9500.0, "peak_equity": 10000.0}),
        encoding="utf-8",
    )
    (tmp_path / "open_positions.json").write_text("[]\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    portfolio_state, guard_status = state_reconciler.reconcile_state(tmp_path)
    persisted = json.loads(guard_path.read_text(encoding="utf-8"))

    assert isinstance(portfolio_state, dict)
    for snap in (guard_status, persisted):
        assert snap["kill_switch_tripped"] is True
        assert snap["allow_new_entries"] is False
        assert prior_reason in snap.get("reasons", [])


def test_reconcile_state_deduplicates_reasons_across_runs(tmp_path: Path, monkeypatch) -> None:
    guard_path = tmp_path / "live_guard_status.json"
    repeated_reason = "Drawdown 9.66% >= 8.0% limit"
    guard_path.write_text(
        json.dumps(
            {
                "timestamp_utc": "2026-12-28T09:00:00+00:00",
                "allow_new_entries": False,
                "kill_switch_tripped": True,
                "kill_switch_manual_lock": False,
                "reasons": [repeated_reason, repeated_reason],
                "source_of_truth": "live_kill_switch.py",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "trade_journal.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "portfolio_state.json").write_text(
        json.dumps({"current_equity": 9500.0, "peak_equity": 10000.0}),
        encoding="utf-8",
    )
    (tmp_path / "open_positions.json").write_text("[]\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    _, first_guard = state_reconciler.reconcile_state(tmp_path)
    _, second_guard = state_reconciler.reconcile_state(tmp_path)
    persisted = json.loads(guard_path.read_text(encoding="utf-8"))

    for snap in (first_guard, second_guard, persisted):
        reasons = snap.get("reasons", [])
        assert reasons.count(repeated_reason) == 1
        assert len(reasons) == len(set(reasons))


def test_reconcile_state_leaves_no_temp_files(tmp_path: Path, monkeypatch) -> None:
    guard_path = tmp_path / "live_guard_status.json"
    guard_path.write_text(
        json.dumps(
            {
                "timestamp_utc": "2026-12-28T09:00:00+00:00",
                "allow_new_entries": False,
                "kill_switch_tripped": True,
                "kill_switch_manual_lock": False,
                "reasons": ["Drawdown 9.66% >= 8.0% limit"],
                "source_of_truth": "live_kill_switch.py",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "trade_journal.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "portfolio_state.json").write_text(
        json.dumps({"current_equity": 9500.0, "peak_equity": 10000.0}),
        encoding="utf-8",
    )
    (tmp_path / "open_positions.json").write_text("[]\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    state_reconciler.reconcile_state(tmp_path)

    leftovers = sorted(
        p.name
        for p in tmp_path.iterdir()
        if p.name.startswith(".live_guard_status.json.")
        or p.name.endswith(".tmp")
        or ("live_guard_status" in p.name and p.name != "live_guard_status.json")
    )
    assert leftovers == []


def test_atomic_write_json_cleans_up_temp_files_on_failure(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "live_guard_status.json"
    target.write_text('{"kill_switch_tripped": true}\n', encoding="utf-8")

    # 1. Serialization failure (non-JSON-serializable payload)
    try:
        state_reconciler._atomic_write_json(target, {"bad": object()})
    except TypeError:
        pass
    else:
        raise AssertionError("Expected TypeError from json.dump on unserializable payload")

    leftovers_after_dump = [
        p.name for p in tmp_path.iterdir() if p.name != "live_guard_status.json"
    ]
    assert leftovers_after_dump == []
    assert json.loads(target.read_text(encoding="utf-8")) == {"kill_switch_tripped": True}

    # 2. Replace failure (os.replace raises OSError)
    def _boom_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(state_reconciler.os, "replace", _boom_replace)
    try:
        state_reconciler._atomic_write_json(target, {"kill_switch_tripped": False})
    except OSError:
        pass
    else:
        raise AssertionError("Expected OSError from simulated os.replace failure")

    leftovers_after_replace = [
        p.name for p in tmp_path.iterdir() if p.name != "live_guard_status.json"
    ]
    assert leftovers_after_replace == []
    assert json.loads(target.read_text(encoding="utf-8")) == {"kill_switch_tripped": True}

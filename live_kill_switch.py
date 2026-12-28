from __future__ import annotations

from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import tempfile
import sqlite3
import os

MAX_DAILY_LOSS_PCT = 2.0      # Halt new live entries if daily loss >= 2.0%
MAX_WEEKLY_LOSS_PCT = 5.0     # Halt new live entries if rolling/UTC-week loss >= 5.0%
MAX_DRAWDOWN_PCT = 8.0        # Halt new live entries if peak-to-current drawdown >= 8.0%
MAX_OPEN_POSITIONS = 5        # Hard cap on concurrent open positions
MAX_RECON_DIFF_EUR = 25.0     # Flag/halt if local vs. broker cash/position diff exceeds €25


def _load_json(path_str: str, fallback):
    p = Path(path_str)
    if not p.exists():
        return fallback
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def _pct_loss(reference_equity: float, current_equity: float) -> float:
    if not (math.isfinite(reference_equity) and reference_equity > 0 and math.isfinite(current_equity)):
        return 0.0
    return round(max(0.0, ((reference_equity - current_equity) / reference_equity) * 100.0), 4)


def reconcile_state(local_state: dict, local_positions: list[dict], broker_snapshot: dict | None = None) -> list[str]:
    """Reconciles local portfolio_state.json & open_positions.json against an optional broker snapshot."""
    issues: list[str] = []
    if not broker_snapshot:
        return issues

    if "equity" in broker_snapshot:
        b_eq = float(broker_snapshot["equity"])
        l_eq = float(local_state.get("current_equity", b_eq))
        if abs(b_eq - l_eq) > MAX_RECON_DIFF_EUR:
            issues.append(f"Equity mismatch: local={l_eq:.2f} vs broker={b_eq:.2f} (diff > €{MAX_RECON_DIFF_EUR:.2f})")

    if "cash" in broker_snapshot:
        b_cash = float(broker_snapshot["cash"])
        l_cash = float(local_state.get("cash", b_cash))
        if abs(b_cash - l_cash) > MAX_RECON_DIFF_EUR:
            issues.append(f"Cash mismatch: local={l_cash:.2f} vs broker={b_cash:.2f} (diff > €{MAX_RECON_DIFF_EUR:.2f})")

    if "positions" in broker_snapshot and isinstance(broker_snapshot["positions"], dict):
        broker_map = {str(k).upper(): int(v) for k, v in broker_snapshot["positions"].items() if int(v) != 0}
        local_map: dict[str, int] = {}
        for pos in local_positions:
            sym = str(pos.get("ticker", "")).upper()
            sh = int(pos.get("shares", 0))
            if sym and sh != 0:
                local_map[sym] = local_map.get(sym, 0) + sh

        if broker_map != local_map:
            issues.append(f"Position mismatch: local={local_map} vs broker={broker_map}")

    return issues


def _atomic_write_json(path_str: str, payload: dict) -> None:
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _load_positions_strict(positions_file: str) -> tuple[list[dict], list[str]]:
    path = Path(positions_file)
    if not path.exists():
        return [], [f"Missing required {positions_file} (fail-closed)"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [], [f"Unreadable/invalid {positions_file}: {exc}"]
    if not isinstance(data, list):
        return [], [f"Invalid {positions_file}: expected JSON list"]
    return data, []


def _reconcile_oms_positions(
    local_positions: list[dict],
    oms_db_path: str = "warehouse/oms.sqlite",
) -> list[str]:
    db_path = Path(oms_db_path)
    if not db_path.exists():
        return [f"Missing OMS ledger {oms_db_path} (fail-closed)"]

    local_map: dict[str, float] = {}
    for pos in local_positions:
        sym = str(pos.get("ticker", "")).strip().upper()
        shares = float(pos.get("shares", 0.0) or 0.0)
        if sym and abs(shares) > 1e-9:
            local_map[sym] = local_map.get(sym, 0.0) + shares

    uri = f"file:{db_path.resolve()}?mode=ro"
    oms_map: dict[str, float] = {}
    try:
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT ticker, shares FROM positions WHERE COALESCE(shares, 0) != 0"
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:
        return [f"OMS ledger read error ({oms_db_path}): {exc}"]

    for row in rows:
        sym = str(row["ticker"] or "").strip().upper()
        shares = float(row["shares"] or 0.0)
        if sym and abs(shares) > 1e-9:
            oms_map[sym] = oms_map.get(sym, 0.0) + shares

    if local_map != oms_map:
        return [f"OMS position mismatch: json={local_map} vs oms.sqlite={oms_map}"]
    return []


def evaluate_live_kill_switches(
    state_file: str = "portfolio_state.json",
    positions_file: str = "open_positions.json",
    broker_snapshot_file: str = "broker_snapshot.json",
    output_file: str = "live_guard_status.json",
    oms_db_path: str = "warehouse/oms.sqlite",
) -> dict:
    now = datetime.now(timezone.utc)
    today_str = now.date().isoformat()
    year, week, _ = now.date().isocalendar()
    week_key = f"{year}-W{week:02d}"

    state = _load_json(state_file, {})
    if not isinstance(state, dict):
        state = {}

    current_equity = float(state.get("current_equity", 10000.0))
    peak_equity = float(state.get("peak_equity", current_equity))
    peak_equity = max(current_equity, peak_equity) if peak_equity > 0 else current_equity

    # Track daily and weekly start equity inside portfolio_state.json automatically
    daily_ref = state.get("daily_start_equity")
    if state.get("daily_anchor_date") != today_str or not isinstance(daily_ref, (int, float)) or daily_ref <= 0:
        daily_ref = current_equity
        state["daily_anchor_date"] = today_str
        state["daily_start_equity"] = round(current_equity, 4)

    weekly_ref = state.get("weekly_start_equity")
    if state.get("weekly_anchor_key") != week_key or not isinstance(weekly_ref, (int, float)) or weekly_ref <= 0:
        weekly_ref = current_equity
        state["weekly_anchor_key"] = week_key
        state["weekly_start_equity"] = round(current_equity, 4)

    state["peak_equity"] = round(peak_equity, 4)
    state["updated_at"] = now.isoformat(timespec="seconds")
    Path(state_file).write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    open_positions, pos_errors = _load_positions_strict(positions_file)
    resolved_oms_db = os.environ.get("TRADINGAGENTS_OMS_DB", oms_db_path)
    oms_errors = _reconcile_oms_positions(open_positions, oms_db_path=resolved_oms_db)
    broker_snapshot = _load_json(broker_snapshot_file, None)

    daily_loss_pct = _pct_loss(float(daily_ref), current_equity)
    weekly_loss_pct = _pct_loss(float(weekly_ref), current_equity)
    drawdown_pct = _pct_loss(peak_equity, current_equity)
    available_slots = max(0, MAX_OPEN_POSITIONS - len(open_positions))
    recon_issues = reconcile_state(state, open_positions, broker_snapshot if isinstance(broker_snapshot, dict) else None)

    reasons: list[str] = []
    reasons.extend(pos_errors)
    reasons.extend(oms_errors)
    if not (math.isfinite(current_equity) and current_equity > 0):
        reasons.append("Invalid or non-positive current_equity")
    if daily_loss_pct >= MAX_DAILY_LOSS_PCT:
        reasons.append(f"Daily loss {daily_loss_pct:.2f}% >= {MAX_DAILY_LOSS_PCT:.1f}% limit")
    if weekly_loss_pct >= MAX_WEEKLY_LOSS_PCT:
        reasons.append(f"Weekly loss {weekly_loss_pct:.2f}% >= {MAX_WEEKLY_LOSS_PCT:.1f}% limit")
    if drawdown_pct >= MAX_DRAWDOWN_PCT:
        reasons.append(f"Drawdown {drawdown_pct:.2f}% >= {MAX_DRAWDOWN_PCT:.1f}% limit")
    if recon_issues:
        reasons.extend(recon_issues)

    ledger_unhealthy = bool(pos_errors or oms_errors)
    allow_new_entries = (not ledger_unhealthy) and (len(reasons) == 0) and (available_slots > 0)
    if not reasons and available_slots == 0:
        reasons.append(f"Max open positions reached ({len(open_positions)}/{MAX_OPEN_POSITIONS})")

    status = {
        "timestamp_utc": now.isoformat(timespec="seconds"),
        "allow_new_entries": allow_new_entries,
        "kill_switch_tripped": len([r for r in reasons if not r.startswith("Max open positions")]) > 0,
        "current_equity": round(current_equity, 2),
        "peak_equity": round(peak_equity, 2),
        "daily_loss_pct": round(daily_loss_pct, 2),
        "weekly_loss_pct": round(weekly_loss_pct, 2),
        "drawdown_pct": round(drawdown_pct, 2),
        "open_positions": len(open_positions),
        "available_slots": available_slots,
        "reasons": reasons,
    }
    _atomic_write_json(output_file, status)
    return status


if __name__ == "__main__":
    res = evaluate_live_kill_switches()
    print(json.dumps(res, indent=2))
    if not res["allow_new_entries"]:
        raise SystemExit(1)

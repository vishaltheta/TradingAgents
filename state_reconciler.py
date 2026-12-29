from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write_json(path: Path | str, payload: dict[str, Any]) -> None:
    target = Path(path)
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
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        finally:
            raise


def _extract_rows(journal_data: Any) -> list[dict[str, Any]]:
    if isinstance(journal_data, list):
        return [r for r in journal_data if isinstance(r, dict)]
    if isinstance(journal_data, dict):
        for key in ("trades", "entries", "journal"):
            val = journal_data.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    return []


def _stored_fx_rate(row: dict[str, Any], fallback_fx: float) -> float:
    tca = row.get("tca") if isinstance(row.get("tca"), dict) else {}
    entry_tca = tca.get("entry") if isinstance(tca.get("entry"), dict) else {}
    for candidate in (
        entry_tca.get("fx_rate"),
        row.get("entry_fx_rate"),
        row.get("fx_rate"),
    ):
        if candidate is not None:
            try:
                val = float(candidate)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    return fallback_fx


MAX_DAILY_LOSS_PCT: float = 2.0
MAX_DRAWDOWN_PCT: float = 8.0
MAX_WEEKLY_LOSS_PCT: float = 5.0


def reconcile_state(
    repo_dir: Path = Path("."),
    starting_equity: float = 10_000.0,
    max_open_positions: int = 5,
    current_usd_to_eur: float = 0.92,
    marks_usd: dict[str, float] | None = None,
    daily_loss_limit_pct: float = MAX_DAILY_LOSS_PCT,
    weekly_loss_limit_pct: float = MAX_WEEKLY_LOSS_PCT,
    max_drawdown_pct: float = MAX_DRAWDOWN_PCT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    marks_usd = marks_usd or {}
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat(timespec="seconds")
    today_str = now.strftime("%Y-%m-%d")
    iso_year, iso_week, _ = now.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"

    journal_data = _load_json(repo_dir / "trade_journal.json", [])
    rows = _extract_rows(journal_data)

    prev_portfolio = _load_json(repo_dir / "portfolio_state.json", {})
    prev_guard = _load_json(repo_dir / "live_guard_status.json", {})

    realized_pnl_eur = 0.0
    open_cost_eur = 0.0
    open_market_eur = 0.0
    open_count = 0

    for row in rows:
        status = str(row.get("status", "")).upper()
        ticker = str(row.get("ticker", "")).upper()
        shares = float(row.get("shares") or 0.0)
        entry_px = float(row.get("entry_price") or 0.0)
        fx_entry = _stored_fx_rate(row, current_usd_to_eur)

        if status == "CLOSED_PAPER":
            if row.get("simulated_pnl_eur") is not None:
                realized_pnl_eur += float(row["simulated_pnl_eur"])
            elif row.get("exit_price") is not None and shares > 0:
                exit_px = float(row["exit_price"])
                side = str(row.get("side", "BUY")).upper()
                pnl_usd = (exit_px - entry_px) * shares * (-1.0 if side == "SELL" else 1.0)
                realized_pnl_eur += pnl_usd * fx_entry

        elif status == "OPEN_PAPER":
            open_count += 1
            cost_eur = entry_px * shares * fx_entry
            mark_px = float(marks_usd.get(ticker, entry_px))
            mkt_eur = mark_px * shares * current_usd_to_eur
            open_cost_eur += cost_eur
            open_market_eur += mkt_eur

    unrealized_pnl_eur = open_market_eur - open_cost_eur
    current_equity = round(starting_equity + realized_pnl_eur + unrealized_pnl_eur, 2)
    cash = round(starting_equity + realized_pnl_eur - open_cost_eur, 2)

    prev_peak = float(prev_portfolio.get("peak_equity") or starting_equity)
    peak_equity = round(max(starting_equity, prev_peak, current_equity), 2)

    if prev_portfolio.get("daily_anchor_date") == today_str:
        daily_start = float(prev_portfolio.get("daily_start_equity") or current_equity)
    else:
        daily_start = current_equity

    if prev_portfolio.get("weekly_anchor_key") == week_key:
        weekly_start = float(prev_portfolio.get("weekly_start_equity") or current_equity)
    else:
        weekly_start = current_equity

    daily_loss_pct = round(max(0.0, (daily_start - current_equity) / max(daily_start, 1e-6) * 100.0), 2)
    weekly_loss_pct = round(max(0.0, (weekly_start - current_equity) / max(weekly_start, 1e-6) * 100.0), 2)
    drawdown_pct = round(max(0.0, (peak_equity - current_equity) / max(peak_equity, 1e-6) * 100.0), 2)

    reasons: list[str] = []
    if daily_loss_pct >= daily_loss_limit_pct:
        reasons.append(f"daily_loss_limit ({daily_loss_pct:.2f}% >= {daily_loss_limit_pct:.2f}%)")
    if weekly_loss_pct >= weekly_loss_limit_pct:
        reasons.append(f"weekly_loss_limit ({weekly_loss_pct:.2f}% >= {weekly_loss_limit_pct:.2f}%)")
    if drawdown_pct >= max_drawdown_pct:
        reasons.append(f"max_drawdown ({drawdown_pct:.2f}% >= {max_drawdown_pct:.2f}%)")

    prev_reasons = prev_guard.get("reasons") if isinstance(prev_guard, dict) else []
    if isinstance(prev_reasons, list):
        for r in prev_reasons:
            if isinstance(r, str) and r and r not in reasons:
                reasons.append(r)
    kill_switch_tripped = (
        bool(reasons)
        or bool(prev_guard.get("kill_switch_tripped", False))
        or bool(prev_guard.get("kill_switch_manual_lock", False))
    )
    available_slots = max(0, max_open_positions - open_count)
    allow_new_entries = (not kill_switch_tripped) and (available_slots > 0)

    portfolio_state = {
        "mode": "PAPER",
        "currency": "EUR",
        "starting_equity": round(starting_equity, 2),
        "current_equity": current_equity,
        "peak_equity": peak_equity,
        "cash": cash,
        "open_cost_basis_eur": round(open_cost_eur, 2),
        "open_market_value_eur": round(open_market_eur, 2),
        "realized_pnl": round(realized_pnl_eur, 2),
        "unrealized_pnl": round(unrealized_pnl_eur, 2),
        "fx_rate_used_for_marks": current_usd_to_eur,
        "source_of_truth": "trade_journal.json",
        "updated_at": now_iso,
        "daily_anchor_date": today_str,
        "daily_start_equity": round(daily_start, 2),
        "weekly_anchor_key": week_key,
        "weekly_start_equity": round(weekly_start, 2),
    }

    guard_status = {
        "timestamp_utc": now_iso,
        "allow_new_entries": allow_new_entries,
        "kill_switch_tripped": kill_switch_tripped,
        "current_equity": current_equity,
        "peak_equity": peak_equity,
        "daily_loss_pct": daily_loss_pct,
        "weekly_loss_pct": weekly_loss_pct,
        "drawdown_pct": drawdown_pct,
        "open_positions": open_count,
        "available_slots": available_slots,
        "source_of_truth": "trade_journal.json",
        "reasons": reasons,
    }

    _atomic_write_json(repo_dir / "portfolio_state.json", portfolio_state)
    _atomic_write_json(repo_dir / "live_guard_status.json", guard_status)
    return portfolio_state, guard_status


if __name__ == "__main__":
    ps, gs = reconcile_state()
    print("portfolio_state.json:", json.dumps(ps, indent=2))
    print("live_guard_status.json:", json.dumps(gs, indent=2))

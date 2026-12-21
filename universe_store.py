from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


DEFAULT_ROOT = Path("data/universes")


def _universe_path(universe: str, root: Path = DEFAULT_ROOT) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in universe.upper())
    return root / f"{safe}.json"


def load_universe(universe: str, root: Path = DEFAULT_ROOT) -> dict[str, Any]:
    path = _universe_path(universe, root)
    if not path.exists():
        return {"universe": universe.upper(), "snapshots": []}
    return json.loads(path.read_text(encoding="utf-8"))


def record_snapshot(
    universe: str,
    as_of_date: str,
    members: list[dict[str, Any]],
    root: Path = DEFAULT_ROOT,
) -> Path:
    """
    Append or replace a dated PIT constituent snapshot.
    Each member dict can include:
      - symbol (required)
      - status: ACTIVE | DELISTED | ACQUIRED | HALTED
      - effective_from: YYYY-MM-DD (optional)
      - effective_to: YYYY-MM-DD | None (optional)
      - reason: e.g. bankruptcy, delisted_otc, merger, index_drop
    """
    root.mkdir(parents=True, exist_ok=True)
    doc = load_universe(universe, root)
    snapshots = [s for s in doc.get("snapshots", []) if s.get("as_of_date") != as_of_date]

    normalized = []
    for m in members:
        sym = str(m.get("symbol", "")).strip().upper()
        if not sym:
            continue
        normalized.append(
            {
                "symbol": sym,
                "status": str(m.get("status", "ACTIVE")).upper(),
                "effective_from": m.get("effective_from"),
                "effective_to": m.get("effective_to"),
                "reason": m.get("reason", ""),
            }
        )

    snapshots.append({"as_of_date": as_of_date, "members": normalized})
    snapshots.sort(key=lambda s: s["as_of_date"])
    doc["snapshots"] = snapshots

    path = _universe_path(universe, root)
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def members_as_of(
    universe: str,
    as_of_date: str,
    include_inactive: bool = False,
    root: Path = DEFAULT_ROOT,
) -> list[dict[str, Any]]:
    """
    Return the latest constituent snapshot on or before `as_of_date`.
    By default includes ACTIVE members only; set include_inactive=True to audit
    delisted/halted losers that must remain in survivorship-free backtests.
    """
    doc = load_universe(universe, root)
    eligible = [s for s in doc.get("snapshots", []) if s.get("as_of_date", "") <= as_of_date]
    if not eligible:
        return []
    latest = eligible[-1]
    rows = []
    for m in latest.get("members", []):
        eff_to = m.get("effective_to")
        if eff_to and eff_to < as_of_date and not include_inactive:
            continue
        status = str(m.get("status", "ACTIVE")).upper()
        if not include_inactive and status != "ACTIVE":
            continue
        rows.append(dict(m, snapshot_date=latest["as_of_date"]))
    return rows


def survivorship_audit(
    universe: str,
    as_of_date: str,
    candidate_symbols: list[str],
    root: Path = DEFAULT_ROOT,
) -> dict[str, list[str]]:
    pit_rows = members_as_of(universe, as_of_date=as_of_date, include_inactive=True, root=root)
    pit_map = {r["symbol"]: r.get("status", "ACTIVE") for r in pit_rows}
    candidates = [s.strip().upper() for s in candidate_symbols if s.strip()]

    return {
        "in_pit_active": [s for s in candidates if pit_map.get(s) == "ACTIVE"],
        "in_pit_inactive_losers": [s for s in candidates if pit_map.get(s) in ("DELISTED", "ACQUIRED", "HALTED")],
        "missing_from_pit": [s for s in candidates if s not in pit_map],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="PIT survivorship-free universe store")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="Record a snapshot JSON file")
    p_rec.add_argument("--universe", required=True)
    p_rec.add_argument("--as-of-date", required=True)
    p_rec.add_argument("--members-json", required=True)

    p_q = sub.add_parser("query", help="Query constituents as of a date")
    p_q.add_argument("--universe", required=True)
    p_q.add_argument("--as-of-date", required=True)
    p_q.add_argument("--include-inactive", action="store_true")

    args = parser.parse_args()
    if args.cmd == "record":
        members = json.loads(Path(args.members_json).read_text(encoding="utf-8"))
        out = record_snapshot(args.universe, args.as_of_date, members)
        print(f"RECORDED {args.universe}@{args.as_of_date} -> {out}")
    elif args.cmd == "query":
        rows = members_as_of(args.universe, args.as_of_date, include_inactive=args.include_inactive)
        print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Safely sync refreshed current_price marks from open_positions.json into warehouse/oms.sqlite."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import shutil
import sqlite3
import sys
from pathlib import Path


def _valid_price(val: object) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return round(num, 4)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync open_positions.json marks into oms.sqlite.")
    parser.add_argument("--positions-file", default="open_positions.json")
    parser.add_argument("--db-path", default="warehouse/oms.sqlite")
    parser.add_argument("--backups-dir", default="backups")
    parser.add_argument("--apply", action="store_true", help="Write changes (default is dry-run)")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any JSON position is missing in SQLite or lacks a valid mark",
    )
    args = parser.parse_args()

    pos_path = Path(args.positions_file)
    db_path = Path(args.db_path)

    if not pos_path.exists():
        print(f"ERROR: missing {pos_path}", file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"ERROR: missing {db_path}", file=sys.stderr)
        return 2

    doc = json.loads(pos_path.read_text(encoding="utf-8"))
    positions = doc.get("positions") if isinstance(doc, dict) else None
    if not isinstance(positions, dict):
        print("ERROR: open_positions.json must contain a 'positions' dict", file=sys.stderr)
        return 2

    con = sqlite3.connect(db_path)
    try:
        cur = con.cursor()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(positions)").fetchall()]
        if not cols:
            print("ERROR: positions table not found in SQLite", file=sys.stderr)
            return 2

        key_col = "ticker" if "ticker" in cols else ("symbol" if "symbol" in cols else None)
        mark_col = next((c for c in ("current_price", "mark_price", "last_price") if c in cols), None)
        ts_col = next((c for c in ("mark_updated_at_utc", "updated_at_utc", "updated_at") if c in cols), None)

        if not key_col or not mark_col:
            print(f"ERROR: cannot map key/mark columns from {cols}", file=sys.stderr)
            return 2

        existing = {
            str(r[0]).upper(): r[1]
            for r in cur.execute(f"SELECT {key_col}, {mark_col} FROM positions").fetchall()
        }

        planned: list[tuple[str, object, float]] = []
        skipped: list[str] = []

        for raw_sym, rec in sorted(positions.items()):
            sym = str(raw_sym).upper()
            if sym not in existing:
                skipped.append(f"{sym}(not-in-sqlite)")
                continue
            price = _valid_price(rec.get("current_price") if isinstance(rec, dict) else None)
            if price is None:
                skipped.append(f"{sym}(invalid-or-null-mark)")
                continue
            old_val = existing[sym]
            if _valid_price(old_val) != price:
                planned.append((sym, old_val, price))

        for sym, old_val, new_val in planned:
            print(f"PLAN UPDATE {sym}: {mark_col} {old_val} -> {new_val}")
        for item in skipped:
            print(f"WARN skip {item}", file=sys.stderr)

        if not args.apply:
            print(f"DRY_RUN: {len(planned)} row(s) would update; no DB writes performed.")
            return 1 if (args.strict and skipped) else 0

        if planned:
            backup_dir = Path(args.backups_dir)
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
            # Checkpoint WAL before backup so the snapshot is self-contained
            con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            backup_path = backup_dir / f"oms.sqlite.pre_mark_sync.{stamp}"
            shutil.copy2(db_path, backup_path)
            print(f"BACKUP {backup_path}")

            now_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
            con.execute("BEGIN IMMEDIATE;")
            try:
                for sym, _old_val, new_val in planned:
                    if ts_col:
                        cur.execute(
                            f"UPDATE positions SET {mark_col} = ?, {ts_col} = ? WHERE UPPER({key_col}) = ?",
                            (new_val, now_utc, sym),
                        )
                    else:
                        cur.execute(
                            f"UPDATE positions SET {mark_col} = ? WHERE UPPER({key_col}) = ?",
                            (new_val, sym),
                        )
                con.commit()
                print(f"COMMITTED {len(planned)} row(s) to {db_path}")
            except Exception:
                con.rollback()
                raise

        # Post-write integrity check
        integrity = cur.execute("PRAGMA integrity_check;").fetchone()
        print(f"INTEGRITY {integrity[0] if integrity else 'unknown'}")

        if args.strict and skipped:
            return 1
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())

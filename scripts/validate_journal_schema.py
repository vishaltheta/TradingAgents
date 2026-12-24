from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from typing import Any


def _extract_rows(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("trades", "entries", "journal"):
            val = data.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
    raise ValueError("trade_journal.json must be a list or contain a trades/entries/journal list")


def _extract_fx(row: dict[str, Any]) -> float | None:
    tca = row.get("tca") if isinstance(row.get("tca"), dict) else {}
    entry_tca = tca.get("entry") if isinstance(tca.get("entry"), dict) else {}
    for raw in (entry_tca.get("fx_rate"), row.get("entry_fx_rate"), row.get("fx_rate")):
        if raw is not None:
            val = float(raw)
            if math.isfinite(val):
                return val
    return None



# --- FX bounds enforcement ---
_FX_BOUND_KEYS = (
    "fx_rate",
    "fx",
    "fx_usd_to_eur",
    "eur_usd",
    "usd_eur",
    "rate",
)

def validate_journal(path: Path, min_fx: float = 0.5, max_fx: float = 2.0) -> list[str]:
    errors: list[str] = []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = _extract_rows(data)

    for idx, row in enumerate(rows):
        status = str(row.get("status", "")).upper()
        ticker = str(row.get("ticker", "")).strip()
        if status != "OPEN_PAPER":
            continue

        label = f"row[{idx}]({ticker or 'MISSING_TICKER'})"
        if not ticker:
            errors.append(f"{label}: missing ticker")

        for field in ("shares", "entry_price"):
            raw = row.get(field)
            try:
                val = float(raw)
                if not math.isfinite(val) or val <= 0:
                    errors.append(f"{label}: {field} must be > 0, got {raw!r}")
            except (TypeError, ValueError):
                errors.append(f"{label}: invalid {field}={raw!r}")

        try:
            fx = _extract_fx(row)
        except (TypeError, ValueError) as exc:
            errors.append(f"{label}: unparseable FX rate ({exc})")
            continue

        if fx is None:
            errors.append(f"{label}: missing FX rate in tca.entry.fx_rate / entry_fx_rate / fx_rate")
        elif not (min_fx <= fx <= max_fx):
            errors.append(f"{label}: FX rate {fx} outside expected corridor [{min_fx}, {max_fx}]")
    return errors

def main() -> int:
    parser = argparse.ArgumentParser(description="Validate OPEN_PAPER rows and FX fields in trade_journal.json")
    parser.add_argument("journal_path", nargs="?", default="trade_journal.json")
    parser.add_argument("--min-fx", type=float, default=0.5)
    parser.add_argument("--max-fx", type=float, default=2.0)
    parser.add_argument("--allow-missing-file", action="store_true")
    args = parser.parse_args()

    path = Path(args.journal_path)
    if not path.exists():
        if args.allow_missing_file:
            print(f"SKIP: {path} not present in workspace")
            return 0
        print(f"FAIL: {path} not found", file=sys.stderr)
        return 1

    errors = validate_journal(path, min_fx=args.min_fx, max_fx=args.max_fx)
    if errors:
        print("FAIL: trade_journal.json validation errors:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"PASS: {path} OPEN_PAPER rows and FX fields are valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

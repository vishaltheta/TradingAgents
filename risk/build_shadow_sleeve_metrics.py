#!/usr/bin/env python3
"""Build logs/shadow_sleeve_metrics.json from warehouse/oms.sqlite and evaluate promotion gates."""

import argparse
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
import uuid

from risk.routing_guard_audit import (
    apply_routing_guard_to_sleeve,
    build_ledger_guard_summary,
)

ROOT = pathlib.Path("/Users/vishalsharma/TradingAgents")


def atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path: pathlib.Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else default
    except Exception:
        return default


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table});").fetchall()}
    except sqlite3.Error:
        return set()



def load_sleeve_llm_telemetry(events_path: pathlib.Path, window: int = 200) -> dict[str, dict]:
    if not events_path.exists():
        return {}
    by_sleeve: dict[str, list[dict]] = {}
    for line in events_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        sleeve = str(ev.get("sleeve") or "default_sleeve")
        by_sleeve.setdefault(sleeve, []).append(ev)
    out: dict[str, dict] = {}
    for sleeve, evs in by_sleeve.items():
        recent = evs[-window:]
        hashes = [str(e["prompt_hash"]) for e in recent if e.get("prompt_hash")]
        distinct_hashes = sorted(set(hashes))
        errors = sum(int(e.get("json_schema_errors", 0) or 0) for e in recent)
        out[sleeve] = {
            "model_tag": str(recent[-1].get("model_tag") or "llama3.2:latest"),
            "prompt_hash": hashes[-1] if hashes else "unpinned",
            "prompt_hash_rotated": len(distinct_hashes) > 1,
            "json_schema_errors": errors,
        }
    return out

def _extract_tca_spread_proxy_bps(root: pathlib.Path, hypothesis_ids: list[str]) -> float | None:
    report_path = root / "logs" / "tca_feedback_report.json"
    if not report_path.exists() or not hypothesis_ids:
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    hypotheses = report.get("hypotheses") or {}
    values: list[float] = []
    for hid in hypothesis_ids:
        h = hypotheses.get(hid) or {}
        slip = h.get("rolling_slippage_bps")
        if isinstance(slip, (int, float)) and not isinstance(slip, bool) and slip >= 0:
            values.append(float(slip))
    return max(values) if values else None



def _extract_warehouse_vol_bps(root: pathlib.Path, min_obs: int = 5) -> float | None:
    """Compute fail-closed median daily realized vol (bps) from warehouse/bars Parquet files."""
    bars_root = root / "warehouse" / "bars"
    if not bars_root.exists():
        return None
    files = sorted(p for p in bars_root.rglob("*.parquet") if p.is_file() and not p.name.startswith("."))
    if not files:
        return None
    try:
        import duckdb, math
    except Exception:
        return None

    con = duckdb.connect()
    rows = []
    try:
        for f in files:
            try:
                cols = [r[0].lower() for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{f}')").fetchall()]
                sym = next((c for c in ("symbol", "ticker", "asset") if c in cols), None)
                dt = next((c for c in ("date", "dt", "bar_date", "as_of", "as_of_date", "session_date", "timestamp", "ts", "datetime") if c in cols), None)
                px = next((c for c in ("close", "adj_close", "c", "px_close", "last") if c in cols), None)
                if not (sym and px):
                    continue
                dt_expr = f"CAST({dt} AS VARCHAR)" if dt else f"'{f.parent.name.replace('run_date=', '')}'"
                q = f"SELECT CAST({sym} AS VARCHAR), {dt_expr}, CAST({px} AS DOUBLE) FROM read_parquet('{f}') WHERE {px} IS NOT NULL"
                rows.extend(con.execute(q).fetchall())
            except Exception:
                continue
    finally:
        con.close()

    by_sym: dict[str, list[tuple[str, float]]] = {}
    for sym, dt, px in rows:
        if isinstance(px, (int, float)) and not isinstance(px, bool) and px > 0 and math.isfinite(float(px)):
            by_sym.setdefault(str(sym), []).append((str(dt), float(px)))

    vols: list[float] = []
    for pts in by_sym.values():
        ordered = sorted(set(pts), key=lambda x: x[0])
        rets = [math.log(ordered[i][1] / ordered[i - 1][1]) for i in range(1, len(ordered)) if ordered[i - 1][1] > 0]
        if len(rets) >= min_obs:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            vol_bps = math.sqrt(var) * 10000.0
            if math.isfinite(vol_bps) and vol_bps >= 0:
                vols.append(vol_bps)

    if not vols:
        return None
    vols.sort()
    mid = len(vols) // 2
    val = vols[mid] if len(vols) % 2 else 0.5 * (vols[mid - 1] + vols[mid])
    return round(val, 2)

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--oms-db", default="warehouse/oms.sqlite")
    parser.add_argument("--tca-report", default="logs/tca_feedback_report.json")
    parser.add_argument("--prior-gates", default="logs/promotion_gates.json")
    parser.add_argument("--out", default="logs/shadow_sleeve_metrics.json")
    parser.add_argument("--model-tag", default="llama3.2:latest")
    parser.add_argument("--run-evaluator", action="store_true", default=True)
    parser.add_argument("--no-evaluator", dest="run_evaluator", action="store_false")
    args = parser.parse_args()

    root = pathlib.Path(args.root)
    oms_path = root / args.oms_db
    tca = load_json(root / args.tca_report, {})
    prior_gates = load_json(root / args.prior_gates, {})
    prior_candidates = prior_gates.get("candidates") or {}
    tca_hyps = tca.get("hypotheses") or {}

    now_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    llm_telemetry = load_sleeve_llm_telemetry(root / "logs/llm_shadow_events.jsonl")
    sleeve_stats: dict[str, dict] = {}

    if oms_path.exists():
        con = sqlite3.connect(f"file:{oms_path}?mode=ro", uri=True, timeout=5.0)
        try:
            cols = table_columns(con, "orders")
            if cols:
                sleeve_col = "sleeve" if "sleeve" in cols else ("strategy" if "strategy" in cols else None)
                hyp_col = "hypothesis_id" if "hypothesis_id" in cols else None
                status_col = "status" if "status" in cols else None
                run_col = "run_id" if "run_id" in cols else ("run_date" if "run_date" in cols else None)
                has_quarantine = "quarantine_reason" in cols

                select_sleeve = f"COALESCE(NULLIF(TRIM(CAST({sleeve_col} AS TEXT)), ''), 'default_sleeve')" if sleeve_col else "'default_sleeve'"
                select_hyp = f"NULLIF(TRIM(CAST({hyp_col} AS TEXT)), '')" if hyp_col else "NULL"
                select_status = f"UPPER(COALESCE(CAST({status_col} AS TEXT), ''))" if status_col else "''"
                select_run = f"COUNT(DISTINCT {run_col})" if run_col else "COUNT(*)"

                quarantine_filter = "NULLIF(TRIM(COALESCE(quarantine_reason, '')), '') IS NULL" if has_quarantine else "1=1"
                rows = con.execute(
                    f"""
                    SELECT
                        {select_sleeve} AS sleeve,
                        COUNT(*) AS total_orders,
                        SUM(CASE WHEN {select_status} IN ('FILLED', 'FILLED_SIMULATED', 'PARTIAL', 'EXECUTED') AND {quarantine_filter} THEN 1 ELSE 0 END) AS fills,
                        SUM(CASE WHEN {select_hyp} IS NOT NULL THEN 1 ELSE 0 END) AS attributed_orders,
                        {select_run} AS distinct_runs,
                        GROUP_CONCAT(DISTINCT {select_hyp}) AS hyps_csv
                    FROM orders
                    GROUP BY 1
                    """
                ).fetchall()

                for sleeve, total_orders, fills, attributed, distinct_runs, hyps_csv in rows:
                    total_orders = int(total_orders or 0)
                    fills = int(fills or 0)
                    attributed = int(attributed or 0)
                    hyps = sorted({h.strip() for h in (hyps_csv or "").split(",") if h and h.strip()})
                    coverage = round(attributed / total_orders, 4) if total_orders > 0 else 0.0
                    sleeve_stats[sleeve] = {
                        "shadow_runs": int(distinct_runs or 0),
                        "shadow_fills": fills,
                        "attribution_coverage": coverage,
                        "hypothesis_ids": hyps,
                    }
        finally:
            con.close()

    # Ensure any hypothesis present only in TCA report still has a shadow entry
    if not sleeve_stats and tca_hyps:
        sleeve_stats["default_sleeve"] = {
            "shadow_runs": 0,
            "shadow_fills": sum(int((v or {}).get("n_fills", 0)) for v in tca_hyps.values()),
            "attribution_coverage": 0.0,
            "hypothesis_ids": sorted(tca_hyps.keys()),
        }

    candidates = {}
    for sleeve, st in sorted(sleeve_stats.items()):
        prev = prior_candidates.get(sleeve) or {}
        llm = llm_telemetry.get(sleeve) or {}
        prev_prompt_hash = str(prev.get("prompt_hash") or "").strip()
        next_prompt_hash = str(llm.get("prompt_hash", prev_prompt_hash or "unpinned")).strip()
        prompt_rotated = bool(
            llm.get("prompt_hash_rotated", False)
            or (
                prev_prompt_hash
                and next_prompt_hash
                and prev_prompt_hash != "unpinned"
                and next_prompt_hash != "unpinned"
                and next_prompt_hash != prev_prompt_hash
            )
        )
        days_in_tier = 0.0 if prompt_rotated else float(prev.get("days_in_current_tier", 0.0))
        candidates[sleeve] = {
            "model_tag": llm.get("model_tag", args.model_tag),
            "prompt_hash": llm.get("prompt_hash", prev.get("prompt_hash", "unpinned")),
            "shadow_runs": st["shadow_runs"],
            "shadow_fills": st["shadow_fills"],
            "attribution_coverage": st["attribution_coverage"],
            "hypothesis_ids": st["hypothesis_ids"],
            "json_schema_errors": int(llm.get("json_schema_errors", prev.get("json_schema_errors", 0))),
            "latency_p95_ms": 0,
            "days_in_current_tier": days_in_tier,
        "prompt_hash_rotated": prompt_rotated,
            "source": "oms_sqlite_snapshot",
        }

    out_path = root / args.out
    guard_records: dict[str, dict[str, object]] = {}
    guarded_allocations: dict[str, float] = {}
    candidate_map = candidates if isinstance(locals().get("candidates"), dict) else {}
    for hyp_id, entry in candidate_map.items():
        base_alloc = float(entry.get("allocation_pct", entry.get("target_allocation_pct", 0.0)) or 0.0)
        spread_bps = entry.get("spread_bps")
        vol_bps = entry.get("vol_bps")
        hyp_ids = list((candidates.get(sleeve) or {}).get("hypothesis_ids") or [])
        tca_spread_proxy = _extract_tca_spread_proxy_bps(root, hyp_ids)
        raw_vol = entry.get("vol_bps") if isinstance(entry, dict) else None
        warehouse_vol_proxy = _extract_warehouse_vol_bps(root)
        if raw_vol is not None:
            vol_bps = raw_vol
            vol_source = "candidate"
        elif warehouse_vol_proxy is not None:
            vol_bps = warehouse_vol_proxy
            vol_source = "warehouse_bars_realized_vol_bps"
        else:
            vol_bps = None
            vol_source = "missing"
        raw_spread = entry.get("spread_bps") if isinstance(entry, dict) else None
        if raw_spread is not None:
            spread_bps = raw_spread
            spread_source = "candidate"
        elif tca_spread_proxy is not None:
            spread_bps = tca_spread_proxy
            spread_source = "tca_rolling_slippage_bps_proxy"
        else:
            spread_bps = None
            spread_source = "missing"
        if sleeve in candidates and isinstance(candidates[sleeve], dict):
            candidates[sleeve]["telemetry_sources"] = {
                "spread_bps": spread_source,
                "vol_bps": vol_source,
            }
        guarded_alloc, audit_record = apply_routing_guard_to_sleeve(
            hypothesis_id=str(hyp_id),
            base_allocation_pct=base_alloc,
            spread_bps=spread_bps,
            vol_bps=vol_bps,
            policy_path=root / "config" / "routing_guards.json",
        )
        guarded_allocations[str(hyp_id)] = guarded_alloc
        guard_records[str(hyp_id)] = audit_record
        if isinstance(entry, dict):
            entry["routing_guard"] = audit_record
            entry["guarded_allocation_pct"] = guarded_alloc
    guard_summary = build_ledger_guard_summary(guard_records)
    payload = {
        "updated_at_utc": now_utc,
        "oms_db": args.oms_db,
        "candidates": candidates,
    }
    if "routing_guards" not in payload:
        payload["routing_guards"] = {
            "summary": guard_summary,
            "guarded_allocations_pct": guarded_allocations,
            "sleeves": guard_records,
        }
    atomic_write_json(out_path, payload)
    print(f"Wrote {out_path}: candidates={len(candidates)}")

    if args.run_evaluator:
        evaluator = root / "risk/evaluate_promotion_gates.py"
        if not evaluator.exists():
            print(f"ERROR: missing {evaluator}", file=sys.stderr)
            return 1
        cmd = [
            sys.executable,
            str(evaluator),
            "--root", str(root),
            "--shadow-metrics", args.out,
        ]
        res = subprocess.run(cmd, check=False)
        return res.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

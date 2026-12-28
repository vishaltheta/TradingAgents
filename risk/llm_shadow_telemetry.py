"""Aggregate rolling LLM shadow telemetry for logs/shadow_sleeve_metrics.json."""

import json
import math
import pathlib


def percentile_p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(float(v) for v in values)
    idx = 0.95 * (len(s) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(s[lo], 2)
    return round(s[lo] + (s[hi] - s[lo]) * (idx - lo), 2)


def load_sleeve_llm_telemetry(
    events_path: pathlib.Path,
    window: int = 200,
) -> dict[str, dict]:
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
        latest_hash = hashes[-1] if hashes else "unpinned"
        distinct_hashes = sorted(set(hashes))
        errors = sum(int(e.get("json_schema_errors", 0) or 0) for e in recent)
        latencies = [float(e["latency_ms"]) for e in recent if e.get("latency_ms") is not None]

        out[sleeve] = {
            "model_tag": str(recent[-1].get("model_tag") or "llama3.2:latest"),
            "prompt_hash": latest_hash,
            "prompt_hashes_in_window": distinct_hashes,
            "prompt_hash_rotated": len(distinct_hashes) > 1,
            "json_schema_errors": errors,
            "latency_p95_ms": percentile_p95(latencies),
            "llm_samples": len(recent),
        }
    return out

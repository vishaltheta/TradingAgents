from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time


GUARD_STATUS_FILE = Path("live_guard_status.json")
RECOMMENDATIONS_FILE = Path("buy_recommendations.md")


def _run_step(script_name: str, timeout_sec: int) -> None:
    script_path = Path(script_name)
    if not script_path.exists():
        raise FileNotFoundError(f"Required script missing: {script_name}")

    start = time.monotonic()
    print(f"\n=== [STEP] Running {script_name} (timeout={timeout_sec}s) ===")
    try:
        proc = subprocess.run(
            [sys.executable, "-u", script_name],
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - start
        raise RuntimeError(f"{script_name} timed out after {elapsed:.1f}s") from exc

    elapsed = time.monotonic() - start
    if proc.returncode != 0:
        raise RuntimeError(f"{script_name} failed with exit code {proc.returncode} after {elapsed:.1f}s")
    print(f"=== [OK] {script_name} completed in {elapsed:.1f}s ===")


def _assert_guard_clear() -> dict:
    if not GUARD_STATUS_FILE.exists():
        raise RuntimeError("Missing live_guard_status.json after running live_kill_switch.py")

    status = json.loads(GUARD_STATUS_FILE.read_text(encoding="utf-8"))
    tripped = bool(status.get("kill_switch_tripped", True))
    allow_new = bool(status.get("allow_new_entries", False))
    slots = int(status.get("available_slots", 0) or 0)
    reasons = status.get("reasons") or []

    print(
        f"[guard] kill_switch_tripped={tripped} | allow_new_entries={allow_new} | "
        f"available_slots={slots} | equity={status.get('current_equity')}"
    )

    if tripped or not allow_new:
        reason_str = ", ".join(str(r) for r in reasons) if reasons else "guard blocked new entries"
        raise RuntimeError(f"Pipeline halted by live kill switch: {reason_str}")

    return status



# _MR_PIPELINE_RUNNER: invoke mean-reversion scan with liquidity guardrails
def run_mean_reversion_step(
    min_avg_volume: float | None = None,
    min_avg_dollar_volume: float | None = None,
):
    import os
    from mean_reversion_screener import run_mean_reversion_scan

    env_vol = os.environ.get("MR_MIN_AVG_VOLUME", "").strip()
    env_dvol = os.environ.get("MR_MIN_AVG_DOLLAR_VOLUME", "").strip()

    eff_vol = float(min_avg_volume) if min_avg_volume is not None else (float(env_vol) if env_vol else 250_000.0)
    eff_dvol = (
        float(min_avg_dollar_volume)
        if min_avg_dollar_volume is not None
        else (float(env_dvol) if env_dvol else 1_000_000.0)
    )

    print(
        f"\n=== [STEP] Running mean_reversion scan "
        f"(min_avg_volume={eff_vol:,.0f}, min_avg_dollar_volume=${eff_dvol:,.0f}) ==="
    )
    return run_mean_reversion_scan(
        min_avg_volume=eff_vol,
        min_avg_dollar_volume=eff_dvol,
    )


def main() -> int:
    try:
        if os.environ.get("TRADINGAGENTS_RUN_STATE_RECONCILER", "").strip().lower() in {"1", "true", "yes"}:
            _run_step("state_reconciler.py", timeout_sec=60)
        _run_step("live_kill_switch.py", timeout_sec=60)
        guard = _assert_guard_clear()

        slots = int(guard.get("available_slots", 0) or 0)
        if slots <= 0:
            print("[info] No available position slots; skipping screener.py and recommendations.py.")
            return 0

        _run_step("screener.py", timeout_sec=180)
        run_mean_reversion_step(
            min_avg_volume=250_000,
            min_avg_dollar_volume=1_000_000,
        )
        _run_step("recommendations.py", timeout_sec=120)
        _run_step("pre_trade_preview.py", timeout_sec=60)

        if RECOMMENDATIONS_FILE.exists():
            print(f"\n--- {RECOMMENDATIONS_FILE} ---")
            print(RECOMMENDATIONS_FILE.read_text(encoding="utf-8").strip()[:2000])
        else:
            print(f"[warn] {RECOMMENDATIONS_FILE} was not created.")

        print("\n[SUCCESS] Unified Phase 3 pre-flight pipeline completed cleanly.")
        return 0
    except Exception as exc:
        print(f"\n[FAIL-FAST] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

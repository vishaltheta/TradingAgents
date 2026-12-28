from __future__ import annotations

import json
import os
import time
from pathlib import Path

import streamlit as st

ROOT = Path(os.environ.get("TRADINGAGENTS_ROOT", "/Users/vishalsharma/TradingAgents"))
LOGS_DIR = ROOT / "logs"


def read_json_safe(path: Path) -> tuple[dict | list | None, str | None]:
    if not path.exists():
        return None, "missing"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:  # pragma: no cover
        return None, f"invalid_json: {exc}"


def age_hours(path: Path) -> float | None:
    if not path.exists():
        return None
    return (time.time() - path.stat().st_mtime) / 3600.0


st.set_page_config(page_title="TradingAgents Mission Control", layout="wide")
st.title("TradingAgents Mission Control")

paper_exec = os.environ.get("ENABLE_PAPER_EXEC", "0")
tz_name = os.environ.get("TZ", "unset")

c1, c2, c3, c4 = st.columns(4)
c1.metric("ENABLE_PAPER_EXEC", paper_exec)
c2.metric("TZ", tz_name)
c3.metric("Broker Plan Age (h)", f"{age_hours(LOGS_DIR / 'broker_routing_plan.json'):.2f}" if (LOGS_DIR / "broker_routing_plan.json").exists() else "missing")
c4.metric("TCA Report Age (h)", f"{age_hours(LOGS_DIR / 'tca_feedback_report.json'):.2f}" if (LOGS_DIR / "tca_feedback_report.json").exists() else "missing")

if paper_exec != "0":
    st.warning("ENABLE_PAPER_EXEC is not 0 — confirm pre-flight checklist #7 (live alert_guard.sh 200/204) before enabling.")

st.subheader("Artifacts")
for rel in ("broker_routing_plan.json", "tca_feedback_report.json"):
    payload, err = read_json_safe(LOGS_DIR / rel)
    with st.expander(rel, expanded=False):
        if err:
            st.error(err)
        else:
            st.json(payload)

st.subheader("Locks & Alert Guard Failures")
locks = sorted(p.name for p in LOGS_DIR.glob("*.lock")) if LOGS_DIR.exists() else []
st.write("Read-only lock files:", locks if locks else "none detected")

fail_log = LOGS_DIR / "alert_guard_failures.log"
if fail_log.exists():
    lines = fail_log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
    st.code("\n".join(lines) or "(empty)", language="text")
else:
    st.info("No logs/alert_guard_failures.log found.")

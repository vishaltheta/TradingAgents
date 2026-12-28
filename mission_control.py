from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import streamlit as st

try:
    import duckdb
except Exception:  # pragma: no cover
    duckdb = None


ROOT = Path(__file__).resolve().parent


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _evaluate_carry_promotion_gate(trades: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [t for t in trades if isinstance(t, dict) and str(t.get("status", "")).upper() == "CLOSED_PAPER"]
    if not closed:
        return {"allowed": False, "code": "BLOCKED:NO_CLOSED_TRADES", "reason": "No CLOSED_PAPER trades available for net-of-carry evaluation.", "complete_count": 0, "total_closed": 0, "net_carry_sum_eur": None}
    complete_vals: list[float] = []
    missing_rows = 0
    for t in closed:
        tca = t.get("tca") if isinstance(t.get("tca"), dict) else {}
        exit_tca = tca.get("exit") if isinstance(tca.get("exit"), dict) else {}
        complete = exit_tca.get("cost_data_complete") is True
        net_val = exit_tca.get("net_pnl_after_carry_eur")
        is_num = isinstance(net_val, (int, float)) and not isinstance(net_val, bool)
        if not complete or not is_num:
            missing_rows += 1
            continue
        complete_vals.append(float(net_val))
    if missing_rows > 0:
        return {"allowed": False, "code": "BLOCKED:MISSING_CARRY_TCA", "reason": f"{missing_rows}/{len(closed)} closed trades lack complete carry/net-of-carry TCA.", "complete_count": len(complete_vals), "total_closed": len(closed), "net_carry_sum_eur": round(sum(complete_vals), 4) if complete_vals else None}
    net_sum = round(sum(complete_vals), 4)
    if net_sum <= 0.0:
        return {"allowed": False, "code": "BLOCKED:NEGATIVE_NET_CARRY_PNL", "reason": f"Net-of-carry PnL sum is {net_sum:+.4f} EUR (must be > 0).", "complete_count": len(complete_vals), "total_closed": len(closed), "net_carry_sum_eur": net_sum}
    return {"allowed": True, "code": "ALLOWED", "reason": f"Net-of-carry PnL sum is {net_sum:+.4f} EUR across {len(complete_vals)} trades.", "complete_count": len(complete_vals), "total_closed": len(closed), "net_carry_sum_eur": net_sum}

def _load_journal(path: Path) -> list[dict[str, Any]]:
    raw = _load_json(path, {})
    if isinstance(raw, dict):
        trades = raw.get("trades") or []
    elif isinstance(raw, list):
        trades = raw
    else:
        trades = []
    return [t for t in trades if isinstance(t, dict)]


def _extract_pnl(t: dict[str, Any]) -> float:
    for key in ("pnl_usd", "simulated_pnl_eur", "simulated_pnl_usd", "realized_pnl_usd", "realized_pnl", "net_pnl_usd", "net_pnl", "gross_pnl_usd", "pnl"):
        val = t.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if f == f:
                    return f
            except (TypeError, ValueError):
                pass
    return 0.0


def _extract_notional(t: dict[str, Any]) -> float:
    for key in ("notional_usd", "exposure_usd"):
        val = t.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if f == f:
                    return abs(f)
            except (TypeError, ValueError):
                pass
    shares = t.get("shares")
    price = t.get("entry_price") or t.get("ref_price")
    try:
        if shares is not None and price is not None:
            return abs(float(shares) * float(price))
    except (TypeError, ValueError):
        pass
    return 0.0


def _extract_slippage_bps(t: dict[str, Any]) -> float:
    tca = t.get("tca") if isinstance(t.get("tca"), dict) else {}
    entry = tca.get("entry") if isinstance(tca.get("entry"), dict) else {}
    for val in (
        tca.get("implementation_shortfall_bps"),
        entry.get("slippage_bps"),
        entry.get("spread_bps"),
        t.get("slippage_bps"),
    ):
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if f == f:
                    return f
            except (TypeError, ValueError):
                pass
    return 0.0


def _duckdb_summary(db_path: Path) -> pd.DataFrame:
    if duckdb is None or not db_path.exists():
        return pd.DataFrame()
    try:
        con = duckdb.connect(str(db_path), read_only=True)
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
        if "bars" not in tables:
            con.close()
            return pd.DataFrame()
        df = con.execute(
            """
            SELECT
                symbol,
                COUNT(*) AS rows,
                MIN(CAST(bar_date AS DATE)) AS min_date,
                MAX(CAST(bar_date AS DATE)) AS max_date,
                MAX(source) AS last_source
            FROM bars
            GROUP BY symbol
            ORDER BY symbol
            """
        ).df()
        con.close()
        return df
    except Exception as exc:
        return pd.DataFrame([{"error": str(exc)}])


def main() -> None:
    st.set_page_config(page_title="TradingAgents Mission Control", layout="wide")
    st.title("TradingAgents — Mission Control")

    with st.sidebar:
        st.header("Data Sources")
        equity_base = st.number_input("Base Equity (EUR)", value=100_000.0, step=5_000.0)
        rolling_win = st.slider("Rolling Sharpe Window (trades)", min_value=3, max_value=30, value=7)
        journal_path = Path(st.text_input("Journal Path", str(ROOT / "trade_journal.json")))
        db_path = Path(st.text_input("DuckDB Path", str(ROOT / "data/market_store.duckdb")))
        tca_path = Path(st.text_input("TCA Report Path", str(ROOT / "logs/tca_feedback_report.json")))
        risk_path = Path(st.text_input("Risk Gate Path", str(ROOT / "logs/risk_gate_decision.json")))

    trades = _load_journal(journal_path)
    tca_report = _load_json(tca_path, {})
    risk_report = _load_json(risk_path, {})

    closed = [t for t in trades if t.get("status") == "CLOSED_PAPER"]
    open_pos = [t for t in trades if t.get("status") == "OPEN_PAPER"]

    realized_pnl = sum(_extract_pnl(t) for t in closed)
    open_exposure = sum(_extract_notional(t) for t in open_pos)
    quarantined = tca_report.get("quarantined_strategies") or []
    breaker = bool(risk_report.get("circuit_breaker_tripped", False))
    gate_reasons = risk_report.get("reasons") or []
    carry_gate = _evaluate_carry_promotion_gate(trades)

    # Top KPI strip
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Current Equity", f"${equity_base + realized_pnl:,.2f}", f"{realized_pnl:+,.2f} EUR")
    c2.metric("Open Exposure", f"${open_exposure:,.2f}", f"{len(open_pos)} positions")
    c3.metric("Closed Trades", str(len(closed)))
    c4.metric("Circuit Breaker", "TRIPPED" if breaker else "ARMED")
    c5.metric("Quarantined Strategies", str(len(quarantined)), ", ".join(quarantined) if quarantined else "none")

    if not carry_gate["allowed"]:
        st.error(f"Promotion Gate: {carry_gate['code']} — {carry_gate['reason']}")
    if gate_reasons:
        st.warning("Risk Gate / Regime Notes: " + " | ".join(str(r) for r in gate_reasons))

    # Equity curve & Rolling Sharpe
    col_eq, col_sh = st.columns(2)
    with col_eq:
        st.subheader("Equity Curve (Realized Journal PnL)")
        if closed:
            rows = []
            running = equity_base
            for i, t in enumerate(closed, start=1):
                pnl = _extract_pnl(t)
                running += pnl
                ts = t.get("closed_at") or t.get("exit_date") or t.get("entry_date") or f"T{i}"
                rows.append({"trade": i, "label": str(ts), "equity": running, "pnl": pnl})
            eq_df = pd.DataFrame(rows)
            peak = eq_df["equity"].cummax()
            eq_df["drawdown_pct"] = (eq_df["equity"] - peak) / peak.replace(0, np.nan) * 100.0
            st.line_chart(eq_df.set_index("trade")["equity"])
            st.caption(f"Max Drawdown: {eq_df['drawdown_pct'].min():.2f}%")
        else:
            st.info("No CLOSED_PAPER trades in journal yet.")

    with col_sh:
        st.subheader(f"Rolling Sharpe ({rolling_win}-trade)")
        if len(closed) >= 2:
            rets = np.array([_extract_pnl(t) / max(equity_base, 1.0) for t in closed], dtype=float)
            s = pd.Series(rets)
            roll_mean = s.rolling(rolling_win).mean()
            roll_std = s.rolling(rolling_win).std(ddof=1).replace(0, np.nan)
            roll_sharpe = (roll_mean / roll_std) * np.sqrt(252.0)
            st.line_chart(roll_sharpe.dropna())
        else:
            st.info("Need at least 2 closed trades for rolling Sharpe.")

    # Unrealized exposure & TCA slippage histogram
    col_exp, col_tca = st.columns(2)
    with col_exp:
        st.subheader("Unrealized / Open Exposure by Ticker")
        if open_pos:
            exp_rows = [
                {
                    "ticker": str(t.get("ticker", "UNKNOWN")).upper(),
                    "notional_usd": _extract_notional(t),
                    "strategy": t.get("strategy") or t.get("setup") or "default",
                }
                for t in open_pos
            ]
            exp_df = pd.DataFrame(exp_rows).groupby("ticker", as_index=False)["notional_usd"].sum()
            st.bar_chart(exp_df.set_index("ticker")["notional_usd"])
            st.dataframe(exp_df, width="stretch", hide_index=True)
        else:
            st.info("No OPEN_PAPER positions.")

    with col_tca:
        st.subheader("TCA Slippage / Shortfall Distribution (bps)")
        if closed:
            bps_vals = np.array([_extract_slippage_bps(t) for t in closed], dtype=float)
            hist_counts, hist_edges = np.histogram(bps_vals, bins=10)
            hist_df = pd.DataFrame(
                {"count": hist_counts},
                index=[f"{hist_edges[i]:.1f}..{hist_edges[i+1]:.1f}" for i in range(len(hist_counts))],
            )
            st.bar_chart(hist_df)
            if tca_report.get("strategies"):
                st.json(tca_report["strategies"])
        else:
            st.info("No closed trades for TCA histogram.")

    # MarketStore / DuckDB inspector
    st.subheader("MarketStore (DuckDB / Parquet PIT Inventory)")
    store_df = _duckdb_summary(db_path)
    if store_df.empty:
        st.info(f"No DuckDB bars table found at {db_path}.")
    else:
        st.dataframe(store_df, width="stretch", hide_index=True)


if __name__ == "__main__":
    main()

import json
from datetime import datetime
import logging
import os
import warnings
import numpy as np
import pandas as pd
import yfinance as yf
from scipy.optimize import minimize
from quant_guards import check_ohlcv_hygiene

logging.getLogger("yfinance").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore")

SIGNALS_FILE = "market_signals.json"
MR_FILE = "mean_reversion_signals.json"
JOURNAL_FILE = "trade_journal.json"
OUTPUT_REPORT = "portfolio_mc_plan.json"


def load_open_position_tickers(journal_path: str = JOURNAL_FILE) -> list[str]:
    if not os.path.exists(journal_path):
        return []
    try:
        with open(journal_path, "r", encoding="utf-8") as f:
            journal = json.load(f)
        open_syms = []
        for t in journal.get("trades", []):
            if t.get("status") == "OPEN_PAPER":
                sym = str(t.get("ticker", "")).strip().upper()
                if sym and sym not in open_syms:
                    open_syms.append(sym)
        return open_syms
    except Exception:
        return []


def load_cooldown_tickers(
    journal_path: str = JOURNAL_FILE,
    cooldown_days: int = 7,
    ref_date: datetime | None = None,
) -> set[str]:
    if not os.path.exists(journal_path):
        return set()
    try:
        with open(journal_path, "r", encoding="utf-8") as f:
            journal = json.load(f)
        today = ref_date or datetime.now()
        blocked = set()
        for t in journal.get("trades", []):
            if t.get("status") == "CLOSED_PAPER" and t.get("exit_reason") == "STOP_LOSS_HIT":
                sym = str(t.get("ticker", "")).strip().upper()
                close_str = t.get("close_date") or t.get("log_date")
                if not sym or not close_str:
                    continue
                try:
                    close_dt = datetime.strptime(str(close_str)[:10], "%Y-%m-%d")
                    if (today - close_dt).days < cooldown_days:
                        blocked.add(sym)
                except Exception:
                    continue
        return blocked
    except Exception:
        return set()


def load_candidate_tickers(max_tickers: int = 8, cooldown_days: int = 7) -> list[str]:
    anchored_open = load_open_position_tickers()
    cooldown_set = load_cooldown_tickers(cooldown_days=cooldown_days)
    tickers = list(anchored_open)
    for path in [SIGNALS_FILE, MR_FILE]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for row in data:
                    sym = str(row.get("ticker", "")).strip().upper()
                    if sym and sym not in tickers and sym not in cooldown_set:
                        tickers.append(sym)
            except Exception:
                continue
    if len(tickers) > max_tickers:
        # Keep all anchored OPEN_PAPER positions and fill remaining slots with top new candidates
        open_set = set(anchored_open)
        kept_open = [s for s in tickers if s in open_set]
        new_candidates = [s for s in tickers if s not in open_set]
        remaining_slots = max(0, max_tickers - len(kept_open))
        return kept_open + new_candidates[:remaining_slots]
    return tickers


def load_closed_trade_pnls(journal_path: str = JOURNAL_FILE) -> list[float]:
    if not os.path.exists(journal_path):
        return []
    try:
        with open(journal_path, "r") as f:
            journal = json.load(f)
        pnls = []
        for t in journal.get("trades", []):
            if t.get("status") == "CLOSED_PAPER" and t.get("simulated_pnl_eur") is not None:
                val = float(t["simulated_pnl_eur"])
                if np.isfinite(val):
                    pnls.append(val)
        return pnls
    except Exception:
        return []


def simulate_trade_journal_ruin(
    closed_pnls: list[float],
    initial_capital: float = 10000.0,
    ruin_fraction: float = 0.50,
    trades_per_path: int | None = None,
    num_sims: int = 5000,
    seed: int = 42,
) -> dict:
    if not closed_pnls:
        return {
            "status": "NO_CLOSED_TRADES",
            "closed_trades_sampled": 0,
            "simulations": num_sims,
            "initial_capital_eur": initial_capital,
            "ruin_threshold_eur": round(initial_capital * ruin_fraction, 2),
            "risk_of_ruin_pct": 0.0,
        }

    pnl_arr = np.asarray(closed_pnls, dtype=float)
    horizon_trades = trades_per_path if trades_per_path and trades_per_path > 0 else max(len(pnl_arr), 20)
    ruin_threshold = initial_capital * ruin_fraction

    rng = np.random.default_rng(seed=seed)
    sampled_indices = rng.integers(0, len(pnl_arr), size=(num_sims, horizon_trades))
    sampled_pnls = pnl_arr[sampled_indices]

    start_col = np.full((num_sims, 1), initial_capital, dtype=float)
    equity_paths = np.concatenate([start_col, initial_capital + np.cumsum(sampled_pnls, axis=1)], axis=1)
    equity_paths = np.maximum(equity_paths, 0.0)

    running_peak = np.maximum.accumulate(equity_paths, axis=1)
    dd_eur = equity_paths - running_peak
    max_dd_eur_per_sim = np.min(dd_eur, axis=1)

    safe_peak = np.where(running_peak > 1e-9, running_peak, np.nan)
    dd_pct = (equity_paths - running_peak) / safe_peak
    max_dd_pct_per_sim = np.nanmin(dd_pct, axis=1)
    max_dd_pct_per_sim = np.where(np.isnan(max_dd_pct_per_sim), -1.0, max_dd_pct_per_sim)

    ruined_mask = np.min(equity_paths, axis=1) <= ruin_threshold
    ending_equity = equity_paths[:, -1]

    return {
        "status": "OK",
        "closed_trades_in_journal": len(pnl_arr),
        "trades_per_path": horizon_trades,
        "simulations": num_sims,
        "initial_capital_eur": round(initial_capital, 2),
        "ruin_threshold_eur": round(ruin_threshold, 2),
        "risk_of_ruin_pct": round(float(np.mean(ruined_mask) * 100.0), 2),
        "median_ending_equity_eur": round(float(np.median(ending_equity)), 2),
        "p05_ending_equity_eur": round(float(np.percentile(ending_equity, 5)), 2),
        "p95_ending_equity_eur": round(float(np.percentile(ending_equity, 95)), 2),
        "median_max_drawdown_eur": round(float(np.median(max_dd_eur_per_sim)), 2),
        "p95_severe_drawdown_eur": round(float(np.percentile(max_dd_eur_per_sim, 5)), 2),
        "median_max_drawdown_pct": round(float(np.median(max_dd_pct_per_sim) * 100.0), 2),
        "p95_severe_drawdown_pct": round(float(np.percentile(max_dd_pct_per_sim, 5) * 100.0), 2),
    }


def optimize_mean_variance(returns: pd.DataFrame, risk_free_annual: float = 0.03) -> dict:
    """Max-Sharpe optimization with a hard 25% single-asset cap to curb estimation overfitting."""
    n_assets = returns.shape[1]
    mean_daily = returns.mean().values
    cov_daily = returns.cov().values + np.eye(n_assets) * 1e-6
    rf_daily = (1.0 + risk_free_annual) ** (1.0 / 252.0) - 1.0

    def neg_sharpe(weights: np.ndarray) -> float:
        port_ret = float(np.dot(weights, mean_daily))
        port_vol = float(np.sqrt(np.dot(weights, np.dot(cov_daily, weights))))
        if port_vol <= 1e-12:
            return 1e6
        return -((port_ret - rf_daily) / port_vol)

    init_w = np.ones(n_assets) / n_assets
    max_cap = min(1.0, max(0.25, 1.0 / max(n_assets, 1) * 1.5))
    bounds = [(0.0, max_cap) for _ in range(n_assets)]
    constraints = {"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}

    result = minimize(neg_sharpe, init_w, method="SLSQP", bounds=bounds, constraints=constraints)
    weights = result.x if result.success else init_w
    weights = np.maximum(weights, 0.0)
    weights = weights / np.sum(weights)

    # Inverse-volatility blend (50% MVO + 50% inv-vol) for stabler out-of-sample sizing
    vols = np.sqrt(np.diag(cov_daily))
    inv_vol = np.where(vols > 1e-9, 1.0 / vols, 0.0)
    inv_vol_w = inv_vol / np.sum(inv_vol) if np.sum(inv_vol) > 0 else init_w
    blended_w = 0.5 * weights + 0.5 * inv_vol_w
    blended_w = blended_w / np.sum(blended_w)
    for _ in range(5):
        over = blended_w > 0.25
        if not np.any(over):
            break
        excess = float(np.sum(blended_w[over] - 0.25))
        blended_w[over] = 0.25
        under = ~over
        if np.any(under) and np.sum(blended_w[under]) > 0:
            blended_w[under] += excess * (blended_w[under] / np.sum(blended_w[under]))
    blended_w = blended_w / np.sum(blended_w)

    ann_return = float(np.dot(blended_w, mean_daily) * 252.0)
    ann_vol = float(np.sqrt(np.dot(blended_w, np.dot(cov_daily, blended_w))) * np.sqrt(252.0))
    sharpe = (ann_return - risk_free_annual) / ann_vol if ann_vol > 1e-12 else 0.0

    return {
        "weights": {col: round(float(w), 4) for col, w in zip(returns.columns, blended_w, strict=True)},
        "raw_mvo_weights": {col: round(float(w), 4) for col, w in zip(returns.columns, weights, strict=True)},
        "expected_annual_return_pct": round(ann_return * 100.0, 2),
        "expected_annual_volatility_pct": round(ann_vol * 100.0, 2),
        "sharpe_ratio": round(sharpe, 2),
    }


def run_monte_carlo(
    returns: pd.DataFrame,
    weights_map: dict,
    horizon_days: int = 20,
    num_sims: int = 5000,
    initial_capital: float = 10000.0,
) -> dict:
    w = np.array([weights_map.get(col, 0.0) for col in returns.columns], dtype=float)
    w = w / np.sum(w)

    mu = returns.mean().values
    cov = returns.cov().values + np.eye(len(w)) * 1e-6

    rng = np.random.default_rng(seed=42)
    sim_asset_rets = rng.multivariate_normal(mu, cov, size=(num_sims, horizon_days))
    sim_port_rets = np.tensordot(sim_asset_rets, w, axes=([2], [0]))
    sim_port_rets = np.clip(sim_port_rets, -0.95, None)

    paths = initial_capital * np.cumprod(1.0 + sim_port_rets, axis=1)
    ending_vals = paths[:, -1]

    running_max = np.maximum.accumulate(paths, axis=1)
    drawdowns = (paths - running_max) / running_max
    max_dd_per_sim = np.min(drawdowns, axis=1)

    return {
        "horizon_days": horizon_days,
        "simulations": num_sims,
        "initial_capital_eur": initial_capital,
        "mean_ending_value_eur": round(float(np.mean(ending_vals)), 2),
        "median_ending_value_eur": round(float(np.median(ending_vals)), 2),
        "p05_worst_case_eur": round(float(np.percentile(ending_vals, 5)), 2),
        "p95_best_case_eur": round(float(np.percentile(ending_vals, 95)), 2),
        "prob_profit_pct": round(float(np.mean(ending_vals > initial_capital) * 100.0), 2),
        "median_max_drawdown_pct": round(float(np.median(max_dd_per_sim) * 100.0), 2),
        "p95_severe_drawdown_pct": round(float(np.percentile(max_dd_per_sim, 5) * 100.0), 2),
    }


def main():
    print("\n=== Running Mean-Variance Optimization & Monte Carlo Risk Check ===")

    closed_pnls = load_closed_trade_pnls()
    journal_mc = simulate_trade_journal_ruin(closed_pnls)

    anchored_open = load_open_position_tickers()
    anchored_open_set = set(anchored_open)
    candidates = load_candidate_tickers(max_tickers=8)
    if len(candidates) < 2:
        for fallback_sym in ["SPY", "AAPL", "MSFT", "APP"]:
            if fallback_sym not in candidates:
                candidates.append(fallback_sym)

    raw = yf.download(candidates, period="1y", progress=False, auto_adjust=True)
    report = {
        "anchored_open_positions": anchored_open,
        "journal_trade_mc": journal_mc,
    }

    if not raw.empty:
        valid_cols = {}
        for sym in candidates:
            if len(sym) == 5 and sym[-1] in {"U", "W", "R"}:
                continue
            try:
                if isinstance(raw.columns, pd.MultiIndex):
                    if sym not in raw.columns.get_level_values(1):
                        continue
                    sub_df = raw.xs(sym, axis=1, level=1)
                else:
                    sub_df = raw
                if "Volume" in sub_df.columns:
                    last_vol = pd.to_numeric(sub_df["Volume"], errors="coerce").dropna()
                    if not last_vol.empty and float(last_vol.iloc[-1]) <= 0:
                        continue
                is_open_pos = sym in anchored_open_set
                hygiene_atr_cap = 20.0 if is_open_pos else 15.0
                ok, _ = check_ohlcv_hygiene(
                    sub_df,
                    min_bars=60,
                    max_atr_pct=hygiene_atr_cap,
                    max_single_day_drop_pct=25.0,
                    max_age_days=5,
                )
                if not ok and is_open_pos and "Close" in sub_df.columns:
                    close_clean = pd.to_numeric(sub_df["Close"], errors="coerce").dropna()
                    if len(close_clean) >= 60:
                        ok = True
                if ok and "Close" in sub_df.columns:
                    valid_cols[sym] = sub_df["Close"]
            except Exception:
                continue

        if len(valid_cols) >= 2:
            closes = pd.DataFrame(valid_cols).ffill().dropna()
            if len(closes) >= 60:
                returns = closes.pct_change().dropna()
                mvo = optimize_mean_variance(returns)
                mc = run_monte_carlo(returns, mvo["weights"], horizon_days=20, num_sims=5000)

                report["assets_modeled"] = list(closes.columns)
                report["anchored_open_modeled"] = [c for c in closes.columns if c in anchored_open_set]
                report["mean_variance"] = mvo
                report["monte_carlo_20d"] = mc

                print(f"Assets Modeled : {', '.join(closes.columns)}")
                print(
                    f"Risk-Aware Est.: {mvo['expected_annual_return_pct']}% ann. return | "
                    f"{mvo['expected_annual_volatility_pct']}% vol | Sharpe {mvo['sharpe_ratio']}"
                )
                print(
                    f"20-Day MC (5k) : Median €{mc['median_ending_value_eur']:,.2f} | "
                    f"5th-Pct €{mc['p05_worst_case_eur']:,.2f} | Prob. Profit {mc['prob_profit_pct']}%"
                )

    if journal_mc.get("status") == "OK":
        print(
            f"Trade MC ({journal_mc['closed_trades_in_journal']} closed -> {journal_mc['trades_per_path']} step paths): "
            f"Risk of Ruin (<€{journal_mc['ruin_threshold_eur']:,.0f}) {journal_mc['risk_of_ruin_pct']}% | "
            f"Median Max DD €{journal_mc['median_max_drawdown_eur']:,.2f} ({journal_mc['median_max_drawdown_pct']}%) | "
            f"95th-Pct Severe DD €{journal_mc['p95_severe_drawdown_eur']:,.2f}"
        )
    else:
        print("Trade MC       : No closed paper trades available yet.")

    with open(OUTPUT_REPORT, "w") as f:
        json.dump(report, f, indent=4)

    print(f"[Success] Saved portfolio & Monte Carlo plan to '{OUTPUT_REPORT}'.")


if __name__ == "__main__":
    main()

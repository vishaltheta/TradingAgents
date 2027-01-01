from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from market_store import MarketStore


@dataclass(frozen=True)
class WalkForwardConfig:
    train_bars: int = 126
    test_bars: int = 42
    step_bars: int = 42
    mc_paths: int = 500
    slippage_bps_mean: float = 12.0
    slippage_bps_std: float = 10.0
    seed: int = 42


def _synthetic_bars(symbol: str, n_bars: int = 420, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed + sum(ord(c) for c in symbol))
    dates = pd.bdate_range(end="2026-12-18", periods=n_bars)
    rets = rng.normal(loc=0.0005, scale=0.014, size=n_bars)
    close = 100.0 * np.cumprod(1.0 + rets)
    return pd.DataFrame(
        {
            "Open": close * 0.998,
            "High": close * 1.01,
            "Low": close * 0.99,
            "Close": close,
            "Volume": rng.integers(500_000, 3_000_000, size=n_bars),
        },
        index=dates,
    )


def _load_pit_bars(
    store: MarketStore,
    symbol: str,
    as_of_date: str,
    lookback_days: int,
    allow_synthetic: bool,
    seed: int,
) -> tuple[pd.DataFrame, str]:
    df = store.query_pit(symbol=symbol, as_of_date=as_of_date, lookback_days=lookback_days)
    if df is not None and not df.empty and "Close" in df.columns:
        out = df.copy()
        out["Close"] = pd.to_numeric(out["Close"], errors="coerce")
        out = out.dropna(subset=["Close"]).sort_index()
        if len(out) >= 120:
            return out, "parquet_pit"
    if allow_synthetic:
        return _synthetic_bars(symbol=symbol, seed=seed), "synthetic_fallback"
    return pd.DataFrame(), "missing_pit_bars"


def _strategy_returns(close: pd.Series, setup: str) -> pd.Series:
    rets = close.pct_change().fillna(0.0)
    if setup == "post_earnings_gap_continuation":
        mom = close.pct_change(5).shift(1).fillna(0.0)
        signal = np.where(mom > 0.02, 1.0, 0.0)
    elif setup == "liquidity_shock_oversold_bounce":
        shock = close.pct_change(2).shift(1).fillna(0.0)
        signal = np.where(shock < -0.05, 1.0, 0.0)
    else:
        sma20 = close.rolling(20).mean().shift(1)
        signal = np.where(close.shift(1) > sma20, 1.0, 0.0)
    return rets * pd.Series(signal, index=close.index)


def _max_drawdown_pct(equity_curve: np.ndarray) -> float:
    peak = np.maximum.accumulate(equity_curve)
    dd = (equity_curve - peak) / np.maximum(peak, 1e-9)
    return float(abs(dd.min()) * 100.0)


def _sharpe(rets: np.ndarray) -> float:
    std = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    if std <= 1e-12:
        return 0.0
    return float((np.mean(rets) / std) * np.sqrt(252.0))


def run_walk_forward_suite(
    hypotheses_path: str | Path = "research/edge_hypotheses.yaml",
    symbol: str = "SPY",
    as_of_date: str = "2026-12-21",
    lookback_days: int = 900,
    cfg: WalkForwardConfig | None = None,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    if cfg is None:
        cfg = WalkForwardConfig()
    doc = yaml.safe_load(Path(hypotheses_path).read_text(encoding="utf-8"))
    hypotheses = doc.get("hypotheses") or []

    store = MarketStore()
    bars, data_source = _load_pit_bars(
        store=store,
        symbol=symbol,
        as_of_date=as_of_date,
        lookback_days=lookback_days,
        allow_synthetic=allow_synthetic,
        seed=cfg.seed,
    )

    results: list[dict[str, Any]] = []
    if bars.empty:
        return {
            "symbol": symbol,
            "as_of_date": as_of_date,
            "data_source": data_source,
            "error": "insufficient_pit_bars_and_synthetic_disabled",
            "hypotheses": [],
        }

    close = bars["Close"]
    rng = np.random.default_rng(cfg.seed)

    for hyp in hypotheses:
        hyp_id = str(hyp.get("id", "UNKNOWN"))
        setup = str(hyp.get("setup", "default"))
        min_oos_trades = int(hyp.get("min_oos_trades", 20))

        strat_rets = _strategy_returns(close, setup=setup)
        windows: list[dict[str, Any]] = []
        oos_chunks: list[np.ndarray] = []

        start = cfg.train_bars
        while start + cfg.test_bars <= len(strat_rets):
            test_slice = strat_rets.iloc[start : start + cfg.test_bars].to_numpy(dtype=float)
            active_trades = int(np.sum(np.abs(test_slice) > 1e-12))
            windows.append(
                {
                    "start_idx": start,
                    "end_idx": start + cfg.test_bars,
                    "active_bars": active_trades,
                    "oos_sharpe": round(_sharpe(test_slice), 3),
                    "oos_cum_return_pct": round(float((np.prod(1.0 + test_slice) - 1.0) * 100.0), 2),
                }
            )
            oos_chunks.append(test_slice)
            start += cfg.step_bars

        oos_all = np.concatenate(oos_chunks) if oos_chunks else np.array([], dtype=float)
        oos_trades = int(np.sum(np.abs(oos_all) > 1e-12))
        oos_sharpe = _sharpe(oos_all) if len(oos_all) > 1 else 0.0

        # Monte Carlo slippage stress test on active OOS bars
        mc_final_returns: list[float] = []
        mc_max_dds: list[float] = []
        for _ in range(cfg.mc_paths):
            slip_bps = rng.normal(loc=cfg.slippage_bps_mean, scale=cfg.slippage_bps_std, size=len(oos_all))
            drag = np.where(np.abs(oos_all) > 1e-12, np.maximum(0.0, slip_bps) / 10000.0, 0.0)
            stressed = oos_all - drag
            curve = np.cumprod(1.0 + stressed)
            mc_final_returns.append(float((curve[-1] - 1.0) * 100.0) if len(curve) else 0.0)
            mc_max_dds.append(_max_drawdown_pct(curve) if len(curve) else 0.0)

        p5_return = float(np.percentile(mc_final_returns, 5)) if mc_final_returns else 0.0
        p95_dd = float(np.percentile(mc_max_dds, 95)) if mc_max_dds else 0.0

        promoted = (
            oos_trades >= min_oos_trades
            and oos_sharpe > 0.0
            and p5_return > -15.0
        )

        results.append(
            {
                "id": hyp_id,
                "setup": setup,
                "forced_participant": hyp.get("forced_participant"),
                "windows": len(windows),
                "oos_active_bars": oos_trades,
                "min_oos_trades": min_oos_trades,
                "oos_sharpe": round(oos_sharpe, 3),
                "mc_p5_return_pct": round(p5_return, 2),
                "mc_p95_max_dd_pct": round(p95_dd, 2),
                "promoted": promoted,
            }
        )

    return {
        "symbol": symbol,
        "as_of_date": as_of_date,
        "data_source": data_source,
        "bars_count": len(bars),
        "config": {
            "train_bars": cfg.train_bars,
            "test_bars": cfg.test_bars,
            "step_bars": cfg.step_bars,
            "mc_paths": cfg.mc_paths,
            "slippage_bps_mean": cfg.slippage_bps_mean,
            "slippage_bps_std": cfg.slippage_bps_std,
        },
        "hypotheses": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Rolling walk-forward & Monte Carlo slippage stress suite")
    parser.add_argument("--hypotheses", default="research/edge_hypotheses.yaml")
    parser.add_argument("--symbol", default="SPY")
    parser.add_argument("--as-of-date", default="2026-12-21")
    parser.add_argument("--lookback-days", type=int, default=900)
    parser.add_argument("--mc-paths", type=int, default=500)
    parser.add_argument("--slippage-mean-bps", type=float, default=12.0)
    parser.add_argument("--slippage-std-bps", type=float, default=10.0)
    parser.add_argument("--allow-synthetic", action="store_true")
    parser.add_argument("--out-json", default="logs/walk_forward_report.json")
    args = parser.parse_args()

    report = run_walk_forward_suite(
        hypotheses_path=args.hypotheses,
        symbol=args.symbol,
        as_of_date=args.as_of_date,
        lookback_days=args.lookback_days,
        cfg=WalkForwardConfig(
            mc_paths=args.mc_paths,
            slippage_bps_mean=args.slippage_mean_bps,
            slippage_bps_std=args.slippage_std_bps,
        ),
        allow_synthetic=args.allow_synthetic,
    )
    out = Path(args.out_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(
        f"WF_SUITE symbol={report['symbol']} source={report['data_source']} "
        f"bars={report.get('bars_count', 0)}"
    )
    for row in report.get("hypotheses", []):
        print(
            f"  - {row['id']}: windows={row['windows']} active={row['oos_active_bars']}/{row['min_oos_trades']} "
            f"oos_sharpe={row['oos_sharpe']} mc_p5_ret={row['mc_p5_return_pct']}% "
            f"mc_p95_dd={row['mc_p95_max_dd_pct']}% promoted={row['promoted']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

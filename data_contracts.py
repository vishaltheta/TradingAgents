from __future__ import annotations

from dataclasses import dataclass
import pandas as pd


@dataclass(frozen=True)
class ContractConfig:
    max_abs_return: float = 0.80
    max_gap_days: int = 7
    require_positive_volume: bool = False
    min_rows: int = 1


@dataclass
class ContractReport:
    symbol: str
    passed: bool
    rows_in: int
    rows_out: int
    issues: list[str]


def validate_bars(
    df: pd.DataFrame,
    symbol: str,
    cfg: ContractConfig = ContractConfig(),
) -> tuple[pd.DataFrame, ContractReport]:
    issues: list[str] = []
    if df is None or df.empty:
        return pd.DataFrame(), ContractReport(symbol, False, 0, 0, ["empty_dataframe"])

    out = df.copy()
    rows_in = len(out)

    out.columns = [str(c).strip().title() for c in out.columns]
    required = {"Open", "High", "Low", "Close"}
    if not required.issubset(out.columns):
        return pd.DataFrame(), ContractReport(
            symbol, False, rows_in, 0, [f"missing_cols:{sorted(required - set(out.columns))}"]
        )

    out = out[~out.index.isna()].sort_index()
    dup_count = int(out.index.duplicated().sum())
    if dup_count:
        issues.append(f"deduped_index:{dup_count}")
        out = out[~out.index.duplicated(keep="last")]

    for col in ("Open", "High", "Low", "Close", "Volume"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")

    bad_ohlc = (
        out[["Open", "High", "Low", "Close"]].isna().any(axis=1)
        | (out["High"] < out["Low"])
        | (out["High"] < out["Open"])
        | (out["High"] < out["Close"])
        | (out["Low"] > out["Open"])
        | (out["Low"] > out["Close"])
        | (out["Close"] <= 0)
    )
    if bad_ohlc.any():
        issues.append(f"dropped_bad_ohlc:{int(bad_ohlc.sum())}")
        out = out[~bad_ohlc]

    if "Volume" in out.columns:
        neg_vol = out["Volume"].isna() | (out["Volume"] < 0)
        if neg_vol.any():
            issues.append(f"bad_volume_rows:{int(neg_vol.sum())}")
            out.loc[neg_vol, "Volume"] = 0.0
        if cfg.require_positive_volume and (out["Volume"] <= 0).all():
            issues.append("all_zero_volume")

    if len(out) >= 2:
        rets = out["Close"].pct_change().abs()
        spikes = rets > cfg.max_abs_return
        if spikes.any():
            spike_dates = [str(d) for d in out.index[spikes][:5]]
            issues.append(f"spike_flag:{int(spikes.sum())}:{spike_dates}")

    if len(out) >= 2 and hasattr(out.index, "to_series"):
        deltas = out.index.to_series().diff().dt.days
        gaps = deltas[deltas > cfg.max_gap_days]
        if not gaps.empty:
            issues.append(f"gap_flag:{len(gaps)}_gt_{cfg.max_gap_days}d")

    passed = len(out) >= cfg.min_rows and not any(
        i.startswith(("missing_cols", "empty_dataframe")) for i in issues
    )
    return out, ContractReport(symbol, passed, rows_in, len(out), issues)

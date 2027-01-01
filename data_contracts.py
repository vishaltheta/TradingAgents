from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True)
class ContractConfig:
    max_abs_return: float = 0.80          # flag unconfirmed >=80% single-bar jump
    max_gap_days: int = 7                 # flag calendar gaps > N days
    require_positive_volume: bool = False # True for equities when strict volume is required
    quarantine_spikes: bool = False       # True to drop flagged spike bars from returned df
    fail_on_spike: bool = False           # True to mark report.passed = False on spikes
    fail_on_gap: bool = False             # True to mark report.passed = False on gaps
    min_rows: int = 1


@dataclass
class ContractReport:
    symbol: str
    passed: bool
    rows_in: int
    rows_out: int
    issues: list[str]
    quarantined_rows: int = 0


def _flatten_columns(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [str(parts[0]).strip().title() for parts in out.columns]
    else:
        out.columns = [str(c).strip().title() for c in out.columns]
    return out


def validate_bars(
    df: pd.DataFrame,
    symbol: str,
    cfg: ContractConfig | None = None,
) -> tuple[pd.DataFrame, ContractReport]:
    if cfg is None:
        cfg = ContractConfig()
    issues: list[str] = []
    if df is None or df.empty:
        return pd.DataFrame(), ContractReport(symbol, False, 0, 0, ["empty_dataframe"])

    out = _flatten_columns(df)
    rows_in = len(out)

    required = {"Open", "High", "Low", "Close"}
    if not required.issubset(out.columns):
        missing = sorted(required - set(out.columns))
        return pd.DataFrame(), ContractReport(
            symbol, False, rows_in, 0, [f"missing_cols:{missing}"]
        )

    dt_idx = pd.to_datetime(out.index, utc=True, errors="coerce")
    valid_idx = ~dt_idx.isna()
    if not valid_idx.all():
        issues.append(f"dropped_invalid_dates:{int((~valid_idx).sum())}")
    out = out.loc[valid_idx].copy()
    out.index = dt_idx[valid_idx]
    out = out.sort_index()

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
        if cfg.require_positive_volume and len(out) > 0 and (out["Volume"] <= 0).all():
            issues.append("all_zero_volume")

    quarantined = 0
    has_spike = False
    if len(out) >= 2:
        rets = out["Close"].pct_change().abs()
        spikes = (rets > cfg.max_abs_return).fillna(False)
        if spikes.any():
            has_spike = True
            spike_dates = [d.strftime("%Y-%m-%d") for d in out.index[spikes][:5]]
            issues.append(f"spike_flag:{int(spikes.sum())}:{spike_dates}")
            if cfg.quarantine_spikes:
                quarantined = int(spikes.sum())
                out = out[~spikes]

    has_gap = False
    if len(out) >= 2:
        deltas = out.index.to_series().diff().dt.days
        gaps = deltas[deltas > cfg.max_gap_days]
        if not gaps.empty:
            has_gap = True
            issues.append(f"gap_flag:{len(gaps)}_gt_{cfg.max_gap_days}d")

    passed = len(out) >= cfg.min_rows
    if cfg.fail_on_spike and has_spike:
        passed = False
    if cfg.fail_on_gap and has_gap:
        passed = False
    if cfg.require_positive_volume and "all_zero_volume" in issues:
        passed = False

    return out, ContractReport(
        symbol=symbol,
        passed=passed,
        rows_in=rows_in,
        rows_out=len(out),
        issues=issues,
        quarantined_rows=quarantined,
    )

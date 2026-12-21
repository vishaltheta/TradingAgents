from __future__ import annotations

from typing import Callable
import pandas as pd

from data_contracts import ContractConfig, validate_bars
from market_store import MarketStore


def fetch_bars_with_fallback(
    symbol: str,
    as_of_date: str,
    store: MarketStore,
    fetchers: list[tuple[str, Callable[[str], pd.DataFrame | None]]],
    cfg: ContractConfig = ContractConfig(),
) -> tuple[pd.DataFrame | None, str, list[str]]:
    diagnostics: list[str] = []

    for source_name, fn in fetchers:
        try:
            raw = fn(symbol)
            cleaned, report = validate_bars(raw, symbol=symbol, cfg=cfg)
            diagnostics.append(f"{source_name}:{report.issues}")
            if report.passed and not cleaned.empty:
                store.write_bars(symbol=symbol, source=source_name, df=cleaned)
                pit = cleaned[cleaned.index.strftime("%Y-%m-%d") <= as_of_date]
                if not pit.empty:
                    return pit, source_name, diagnostics
        except Exception as exc:
            diagnostics.append(f"{source_name}:err={exc}")

    pit_cached = store.query_pit(symbol=symbol, as_of_date=as_of_date)
    if not pit_cached.empty:
        diagnostics.append("parquet_pit:hit")
        return pit_cached, "parquet_pit", diagnostics

    return None, "none", diagnostics

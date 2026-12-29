from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_screener_module():
    candidates = sorted(
        p for p in ROOT.rglob("*screener*.py")
        if ".git" not in p.parts and ".bak" not in p.name
    )
    if not candidates:
        pytest.skip("No *screener*.py module found")
    target = candidates[0]
    spec = importlib.util.spec_from_file_location("screener_under_test", target)
    if spec is None or spec.loader is None:
        pytest.skip(f"Cannot load {target}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("bad_id", [None, "", "   ", "default", "DEFAULT", " Default "])
def test_require_hypothesis_id_rejects_missing_or_default(bad_id: str | None) -> None:
    mod = _load_screener_module()
    fn = getattr(mod, "_require_hypothesis_id", None)
    if fn is None:
        pytest.skip("_require_hypothesis_id not present in screener module")

    with pytest.raises(ValueError, match="default|hypothesis_id"):
        fn(bad_id, symbol="AAPL")


def test_require_hypothesis_id_accepts_explicit_id() -> None:
    mod = _load_screener_module()
    fn = getattr(mod, "_require_hypothesis_id", None)
    if fn is None:
        pytest.skip("_require_hypothesis_id not present in screener module")

    assert fn("hyp_momentum_v2", symbol="AAPL") == "hyp_momentum_v2"


def test_enforce_pit_bars_blocks_future_bars() -> None:
    mod = _load_screener_module()
    fn = getattr(mod, "_enforce_pit_bars", None)
    if fn is None:
        pytest.skip("_enforce_pit_bars not present in screener module")

    as_of = date(2026, 12, 22)
    valid = [
        {"bar_date": "2026-12-19", "close": 195.0},
        {"bar_date": "2026-12-22", "close": 200.0},
    ]
    assert fn(valid, symbol="AAPL", as_of_date=as_of) == valid

    leaky = valid + [{"bar_date": "2026-12-23", "close": 205.0}]
    with pytest.raises(ValueError, match="PIT violation"):
        fn(leaky, symbol="AAPL", as_of_date=as_of)

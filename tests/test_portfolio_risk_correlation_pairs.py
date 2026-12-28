import json
import pathlib
import time

from risk import portfolio_risk


def _write_fixture_root(
    tmp_path: pathlib.Path,
    pairs: dict,
    max_pair_correlation: float = 0.75,
) -> pathlib.Path:
    now = time.time()
    risk_dir = tmp_path / "risk"
    logs_dir = tmp_path / "logs"
    risk_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    policy = {
        "pre_trade": {
            "max_order_notional_eur": 1_000_000,
            "max_position_pct": 1.0,
            "max_sector_pct": 1.0,
            "max_factor_beta_pct": 5.0,
            "max_pair_correlation": max_pair_correlation,
            "max_fx_exposure_pct": {"USD": 1.0},
        },
        "drawdown_throttles": {"metric": "drawdown_pct", "tiers": []},
    }
    guard_status = {
        "kill_switch_tripped": False,
        "allow_new_entries": True,
        "updated_at": now,
        "ts": now,
    }

    (risk_dir / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    (risk_dir / "correlations.json").write_text(
        json.dumps({"pairs": pairs}),
        encoding="utf-8",
    )
    guard_payload = json.dumps(guard_status)
    for candidate in (
        logs_dir / "live_guard_status.json",
        risk_dir / "live_guard_status.json",
        tmp_path / "live_guard_status.json",
        tmp_path / "artifacts" / "live_guard_status.json",
        tmp_path / "warehouse" / "live_guard_status.json",
    ):
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text(guard_payload, encoding="utf-8")
    open_positions = {
        "positions": {
            "BBB": {
                "shares": 10,
                "price": 100.0,
                "currency": "USD",
                "fx_to_eur": 1.0,
                "market_value_eur": 1000.0,
            }
        },
        "equity_eur": 100_000.0,
        "updated_at": now,
    }
    (tmp_path / "open_positions.json").write_text(
        json.dumps(open_positions),
        encoding="utf-8",
    )
    return tmp_path


def _base_order(ticker: str = "AAA", side: str = "BUY", shares: int = 10) -> dict:
    return {
        "ticker": ticker,
        "side": side,
        "shares": shares,
        "price": 100.0,
        "currency": "USD",
        "fx_to_eur": 1.0,
        "equity_eur": 100_000.0,
        "positions": {
            "BBB": {
                "shares": 10,
                "price": 100.0,
                "currency": "USD",
                "fx_to_eur": 1.0,
            }
        },
        "sector_eur": 0.0,
        "beta_weighted_eur": 0.0,
    }


def _has_corr_cap(reasons: list[str], a: str, b: str) -> bool:
    target = f"CORRELATION_CAP:{a.upper()}~{b.upper()}="
    return any(str(r).upper().startswith(target) for r in reasons)


def test_buy_blocked_when_pairs_correlation_exceeds_cap(tmp_path: pathlib.Path):
    root = _write_fixture_root(
        tmp_path,
        pairs={"AAA__BBB": {"ticker_a": "AAA", "ticker_b": "BBB", "corr": 0.82, "overlap_obs": 60}},
        max_pair_correlation=0.75,
    )
    res = portfolio_risk.evaluate_pre_trade(root, _base_order("AAA", "BUY"), time.time())
    assert res["decision"] == "BLOCK"
    assert _has_corr_cap(res.get("reasons", []), "AAA", "BBB")


def test_buy_blocked_on_reverse_pair_key_and_case_insensitive(tmp_path: pathlib.Path):
    root = _write_fixture_root(
        tmp_path,
        pairs={"BBB__AAA": {"ticker_a": "BBB", "ticker_b": "AAA", "corr": -0.91, "overlap_obs": 40}},
        max_pair_correlation=0.75,
    )
    res = portfolio_risk.evaluate_pre_trade(root, _base_order("aaa", "BUY"), time.time())
    assert res["decision"] == "BLOCK"
    assert _has_corr_cap(res.get("reasons", []), "AAA", "BBB")


def test_buy_blocked_via_ticker_fields_fallback_when_key_differs(tmp_path: pathlib.Path):
    root = _write_fixture_root(
        tmp_path,
        pairs={"CUSTOM_KEY": {"ticker_a": "AAA", "ticker_b": "BBB", "corr": 0.79, "overlap_obs": 30}},
        max_pair_correlation=0.75,
    )
    res = portfolio_risk.evaluate_pre_trade(root, _base_order("AAA", "BUY"), time.time())
    assert res["decision"] == "BLOCK"
    assert _has_corr_cap(res.get("reasons", []), "AAA", "BBB")


def test_buy_not_blocked_by_correlation_at_cap(tmp_path: pathlib.Path):
    root = _write_fixture_root(
        tmp_path,
        pairs={"AAA__BBB": {"ticker_a": "AAA", "ticker_b": "BBB", "corr": 0.75, "overlap_obs": 73}},
        max_pair_correlation=0.75,
    )
    res = portfolio_risk.evaluate_pre_trade(root, _base_order("AAA", "BUY"), time.time())
    assert not _has_corr_cap(res.get("reasons", []), "AAA", "BBB")

import pytest

from risk.build_tca_feedback import _compute_fill_excursion_bps, _norm_date


def test_norm_date():
    assert _norm_date("2026-12-31T14:14:31Z") == "2026-12-31"
    assert _norm_date("2026-12-31") == "2026-12-31"
    assert _norm_date("") is None
    assert _norm_date(None) is None


def test_buy_and_sell_excursion_signs():
    buy_mfe, buy_mae = _compute_fill_excursion_bps("BUY", 100.0, 97.0, 105.0)
    sell_mfe, sell_mae = _compute_fill_excursion_bps("SELL", 100.0, 95.0, 103.0)

    assert buy_mfe == pytest.approx(500.0)
    assert buy_mae == pytest.approx(-300.0)
    assert sell_mfe == pytest.approx(500.0)
    assert sell_mae == pytest.approx(-300.0)


def test_rejects_non_positive_fill_price():
    with pytest.raises(ValueError):
        _compute_fill_excursion_bps("BUY", 0.0, 95.0, 105.0)

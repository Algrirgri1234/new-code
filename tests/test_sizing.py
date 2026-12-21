import pytest

from engine.risk.sizing import (cap_gross, cap_groups, fractional_kelly_notional, portfolio_vol, scale_to_target,
                                vol_target_notional)


def test_vol_targeting():
    # an asset with 80% vol at a 20% target gets 25% of equity; half weight gets half
    assert vol_target_notional(10_000, 1.0, 0.8, 0.2) == pytest.approx(2_500)
    assert vol_target_notional(10_000, -0.5, 0.8, 0.2) == pytest.approx(-1_250)
    assert vol_target_notional(10_000, 1.0, 0.0, 0.2) == 0.0


def test_fractional_kelly_is_capped_and_ignores_negative_edge():
    # edge 1%, variance 4% -> full Kelly 0.25, quarter Kelly 0.0625
    assert fractional_kelly_notional(10_000, 0.01, 0.04, 0.25, 1.0) == pytest.approx(625)
    assert fractional_kelly_notional(10_000, 0.5, 0.04, 1.0, 1.0) == pytest.approx(10_000)   # capped at 1x
    assert fractional_kelly_notional(10_000, -0.01, 0.04, 0.25, 1.0) == 0.0


def test_correlated_positions_are_scaled_down_more():
    w = {"A": 0.5, "B": 0.5}
    vols = {"A": 0.4, "B": 0.4}
    assert portfolio_vol(w, vols, {("A", "B"): 1.0}) == pytest.approx(0.4)
    assert portfolio_vol(w, vols, {("A", "B"): 0.0}) == pytest.approx(0.4 / 2 ** 0.5)
    hi = scale_to_target(w, vols, {("A", "B"): 1.0}, 0.2)
    lo = scale_to_target(w, vols, {("A", "B"): 0.0}, 0.2)
    assert hi["A"] == pytest.approx(0.25)
    assert lo["A"] > hi["A"]
    assert scale_to_target({"A": 0.1}, {"A": 0.4}, {}, 0.2) == {"A": 0.1}    # under target: untouched


def test_group_and_gross_caps():
    w = {"A": 1.0, "B": -1.0, "C": 0.5}
    g = cap_groups(w, {"A": "x", "B": "x", "C": "y"}, 1.0)
    assert g["A"] == pytest.approx(0.5) and g["B"] == pytest.approx(-0.5) and g["C"] == 0.5
    assert sum(abs(v) for v in cap_gross(w, 1.25).values()) == pytest.approx(1.25)

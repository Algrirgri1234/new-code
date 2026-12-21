import pytest

from helpers import inst
from engine.core.instruments import Instrument, SizeError, hyperliquid_price, round_to_step, sig_round


def test_round_to_step_is_exact():
    assert round_to_step(0.1 + 0.2, 0.1) == 0.3
    assert round_to_step(1.23456, 0.01, "down") == 1.23
    assert round_to_step(1.23001, 0.01, "up") == 1.24
    assert round_to_step(-1.235, 0.01, "down") == -1.24


def test_quantity_always_rounds_down():
    i = inst(lot=0.001)
    assert i.round_qty(0.0019999) == 0.001
    assert i.round_qty(-0.0057) == 0.005          # absolute size


def test_size_checks():
    i = Instrument("X", lot_size=0.1, min_qty=0.5, min_notional=10)
    with pytest.raises(SizeError):
        i.check(0.04, 100)                         # rounds to zero
    with pytest.raises(SizeError):
        i.check(0.3, 100)                          # below min qty
    with pytest.raises(SizeError):
        Instrument("Y", lot_size=0.01, min_notional=10).check(0.05, 100)   # 5$ notional
    assert i.check(1.07, 100) == 1.0


def test_passive_price_rounding_never_crosses():
    i = inst()
    assert i.round_price(100.019, "buy", passive=True) == 100.01
    assert i.round_price(100.011, "sell", passive=True) == 100.02
    assert i.round_price(100.011, "buy", passive=False) == 100.02


def test_hyperliquid_price_rules():
    assert sig_round(123.456, 5) == 123.46
    assert hyperliquid_price(123.4567, sz_decimals=2) == 123.46          # 5 significant figures
    assert hyperliquid_price(0.0123456, sz_decimals=0) == 0.012346       # max 6 decimals
    assert hyperliquid_price(0.0123456, sz_decimals=3) == 0.012          # max 3 decimals
    assert hyperliquid_price(97123.4, sz_decimals=5) == 97123.0          # 5 sig figs on a BTC-like price
    assert hyperliquid_price(123456.0, sz_decimals=5) == 123456.0        # integers are always valid
    assert hyperliquid_price(123.4567, sz_decimals=2, mode="down") == 123.45
    hl = Instrument("BTC", venue_rule="hyperliquid", sz_decimals=5)
    assert hl.round_qty(0.123456789) == 0.12345
    assert hl.round_price(97123.46, "buy") == 97123.0

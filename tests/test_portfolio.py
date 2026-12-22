from decimal import Decimal
import pytest

from engine.core.events import Fill, Side
from engine.core.portfolio import Portfolio


def f(side, qty, px, fee=0.0, n=[0]):
    n[0] += 1
    return Fill("c", "BTC", side, qty, px, fee, "taker", 0, fill_id=str(n[0]))


def test_open_add_reduce_flip():
    pf = Portfolio(cash=1000)
    pf.apply_fill(f(Side.BUY, 1, 100))
    pf.apply_fill(f(Side.BUY, 1, 110))
    p = pf.pos("BTC")
    assert p.qty == 2 and float(p.avg_px) == pytest.approx(105)
    r = pf.apply_fill(f(Side.SELL, 1, 120, fee=1))
    assert float(r) == pytest.approx(15) and float(pf.cash) == pytest.approx(1014)
    pf.apply_fill(f(Side.SELL, 3, 100))                  # flip to short 2 at 100
    assert p.qty == -2 and p.avg_px == 100
    assert float(pf.cash) == pytest.approx(1014 - 5)
    pf.mark("BTC", 90)
    assert pf.equity() == pytest.approx(1009 + 20)


def test_funding_sign():
    pf = Portfolio(cash=1000)
    pf.apply_fill(f(Side.BUY, 1, 100))
    assert pf.apply_funding("BTC", 0.0001, 100) == Decimal("-0.01")          # long pays positive funding (exact)
    pf.apply_fill(f(Side.SELL, 2, 100))
    assert pf.apply_funding("BTC", 0.0001, 100) == Decimal("0.01")           # short receives it


def test_round_trip_through_dict():
    pf = Portfolio(cash=500)
    pf.apply_fill(f(Side.BUY, 0.5, 200, fee=0.1))
    pf2 = Portfolio.from_dict(pf.to_dict())
    assert pf2.equity() == pytest.approx(pf.equity())
    assert pf2.positions["BTC"].qty == 0.5

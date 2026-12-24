"""Indicators and market structure: correct values, sensible behaviour, and no lookahead."""
import math
import random

import pytest

from engine.analysis import indicators as ind
from engine.analysis.structure import (active_at, equal_levels, fair_value_gaps, structure, support_resistance,
                                       swings)


def walk(n, drift=0.0, vol=0.01, seed=1):
    rng = random.Random(seed)
    px, c = 100.0, []
    for _ in range(n):
        px *= math.exp(drift + rng.gauss(0, vol))
        c.append(px)
    o = [c[0]] + c[:-1]
    h = [max(a, b) * (1 + abs(rng.gauss(0, vol / 3))) for a, b in zip(o, c)]
    l = [min(a, b) * (1 - abs(rng.gauss(0, vol / 3))) for a, b in zip(o, c)]
    v = [1000 + rng.random() * 500 for _ in c]
    return o, h, l, c, v


# ---------------------------------------------------------------- indicators
def test_moving_averages():
    x = [1, 2, 3, 4, 5, 6]
    assert ind.sma(x, 3)[2:] == [2, 3, 4, 5]
    e = ind.ema(x, 3)
    assert e[2] == 2 and e[3] == pytest.approx(0.5 * 4 + 0.5 * 2)
    assert all(v == pytest.approx(7.0) for v in ind.ema([7.0] * 30, 9)[8:])


def test_rsi_matches_an_independent_wilder_calculation():
    c = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
         46.00, 46.03, 46.41, 46.22, 45.64]
    n = 14
    d = [c[i] - c[i - 1] for i in range(1, len(c))]
    ag = sum(max(x, 0) for x in d[:n]) / n
    al = sum(max(-x, 0) for x in d[:n]) / n
    ref = [100 - 100 / (1 + ag / al)]
    for x in d[n:]:
        ag, al = (ag * (n - 1) + max(x, 0)) / n, (al * (n - 1) + max(-x, 0)) / n
        ref.append(100 - 100 / (1 + ag / al))
    got = [v for v in ind.rsi(c, n) if v is not None]
    assert got == pytest.approx(ref)
    assert ind.rsi(list(range(1, 40)))[-1] == 100.0


def test_macd_bollinger_atr_adx_stoch():
    _, h, l, c, _ = walk(300, drift=0.004, vol=0.004, seed=2)   # steady uptrend
    line, sig, hist = ind.macd(c)
    assert line[-1] > 0 and sig[-1] is not None and hist[-1] == pytest.approx(line[-1] - sig[-1])
    bb = ind.bollinger([5.0] * 30)
    assert bb["width"][-1] == 0 and bb["pct_b"][-1] == 0.5
    flat_h, flat_l, flat_c = [11.0] * 40, [9.0] * 40, [10.0] * 40
    assert ind.atr(flat_h, flat_l, flat_c, 14)[-1] == pytest.approx(2.0)
    a = ind.adx(h, l, c, 14)
    assert a["adx"][-1] > 25 and a["plus_di"][-1] > a["minus_di"][-1]
    _, h2, l2, c2, _ = walk(300, vol=0.01, seed=3)
    assert ind.adx(h2, l2, c2, 14)["adx"][-1] < a["adx"][-1]
    s = ind.stoch_rsi(c2)
    vals = [v for v in s["k"] + s["d"] if v is not None]
    assert vals and all(0 <= v <= 100 for v in vals)


def test_vwap_volume_profile_fib_delta():
    day = 86_400_000
    t = [0, 3_600_000, day, day + 3_600_000]
    vw = ind.vwap(t, [11, 12, 21, 22], [9, 10, 19, 20], [10, 11, 20, 21], [1, 1, 1, 3])
    assert vw[0] == 10 and vw[1] == pytest.approx(10.5) and vw[2] == 20          # resets on a new day
    vp = ind.volume_profile([10.5, 10.5, 10.5, 12], [10, 10, 10, 11], [100, 100, 100, 10], bins=10)
    assert 10 <= vp["poc"] <= 10.5 and vp["val"] <= vp["poc"] <= vp["vah"]
    f = ind.fibonacci(100, 200)
    assert f["0.618"] == pytest.approx(138.2) and f["0.000"] == 200
    assert ind.volume_delta([(2, "buy"), (0.5, "sell")]) == 1.5


def test_no_indicator_looks_ahead():
    o, h, l, c, v = walk(400, seed=4)
    t = [i * 3_600_000 for i in range(400)]
    cut = 250
    def series(o, h, l, c, v, t):
        out = {"rsi": ind.rsi(c), "ema": ind.ema(c, 21), "atr": ind.atr(h, l, c), "vwap": ind.vwap(t, h, l, c, v)}
        out.update({"macd": ind.macd(c)[2], "bb": ind.bollinger(c)["pct_b"], "adx": ind.adx(h, l, c)["adx"],
                    "srsi": ind.stoch_rsi(c)["d"]})
        return out
    full = series(o, h, l, c, v, t)
    part = series(o[:cut], h[:cut], l[:cut], c[:cut], v[:cut], t[:cut])
    for k in full:
        assert full[k][:cut] == pytest.approx(part[k], nan_ok=True), k


# ---------------------------------------------------------------- structure
def candles(path):
    """Candles from a list of closes; highs/lows a touch beyond the bodies."""
    o = [path[0]] + path[:-1]
    h = [max(a, b) + 0.1 for a, b in zip(o, path)]
    l = [min(a, b) - 0.1 for a, b in zip(o, path)]
    return o, h, l, list(path)


def test_swings_are_known_late():
    o, h, l, c = candles([1, 2, 3, 5, 3, 2, 1, 2, 3, 4, 3, 2])
    sw = swings(h, l, 2, 2)
    top = next(s for s in sw if s.kind == "high")
    assert top.index == 3 and top.known == 5                      # confirmed only 2 candles later


def test_bos_choch_order_block_and_sweep():
    path = [10, 11, 12, 13, 12, 11, 12, 13, 14, 15, 14, 13, 14,      # higher highs: bullish BOS
            12, 11, 10, 9, 8, 7]                                     # breaks the last low: bearish CHOCH
    o, h, l, c = candles(path)
    r = structure(o, h, l, c, 2, 2)
    kinds = [(e.kind, e.direction) for e in r["events"]]
    assert ("BOS", 1) in kinds and ("CHOCH", -1) in kinds
    assert kinds.index(("BOS", 1)) < kinds.index(("CHOCH", -1))
    ob = next(e for e in r["events"] if e.kind == "OB" and e.direction == -1)
    assert c[ob.index] > o[ob.index]                              # last up-candle before the bearish break
    assert r["trend"][-1] == -1
    # sweep: wick above a swing high, close back below it
    o2, h2, l2, c2 = candles([10, 11, 12, 11, 10, 10.5, 11.0, 11.5])
    h2[-1] = 12.5                                                 # takes the liquidity above 12.1 ...
    c2[-1] = 11.5                                                 # ... and closes back inside
    r2 = structure(o2, h2, l2, c2, 2, 2)
    assert any(e.kind == "SWEEP" and e.direction == -1 for e in r2["events"])


def test_fair_value_gaps_and_fill():
    h = [10, 11, 15, 16, 14, 11]
    l = [9, 10, 12, 14, 12, 9]
    c = [10, 11, 14, 15, 13, 10]
    g = fair_value_gaps(h, l, c)
    bull = next(x for x in g if x.direction == 1)
    assert (bull.index, bull.top, bull.bottom) == (2, 12, 10)
    assert bull.info["filled_at"] == 5
    assert bull in active_at(g, 4) and bull not in active_at(g, 5)
    assert all(e.known <= 3 for e in active_at(g, 3))


def test_equal_highs_and_levels():
    o, h, l, c = candles([1, 3, 5, 3, 1, 3, 5.05, 3, 1, 3, 5.02, 3, 1])
    sw = swings(h, l, 2, 2)
    eq = equal_levels(sw, tol=0.1)
    assert any(e.kind == "EQH" for e in eq) and any(e.kind == "EQL" for e in eq)
    lv = support_resistance(sw, tol=0.2, min_touches=3)
    assert any(abs(x["price"] - 5.1) < 0.2 and x["touches"] == 3 for x in lv)


def test_structure_has_no_lookahead():
    o, h, l, c, _ = walk(300, seed=7)
    cut = 200
    full = structure(o, h, l, c)
    part = structure(o[:cut], h[:cut], l[:cut], c[:cut])
    f = [(e.kind, e.direction, e.index, e.known) for e in full["events"] if e.known < cut]
    p = [(e.kind, e.direction, e.index, e.known) for e in part["events"]]
    assert f == p and full["trend"][:cut] == part["trend"]

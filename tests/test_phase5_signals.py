"""Phase 5: microstructure features, regimes, the unified SignalEvent, the combiner."""
import math
import random

import pytest

from helpers import T0, book, cfg, inst, make_bars
from engine.core.clock import SimClock
from engine.core.events import Direction, Signal
from engine.signals.combiner import combine
from engine.signals.history import LookaheadError
from engine.signals.micro import VPIN, FeatureStore, microprice, obi
from engine.signals.regime import (HIGH_VOL_CHOP, ILLIQUID_SHOCK, MEAN_REVERTING, TRENDING, LiquidityMonitor,
                                   classify_bars, variance_ratio)
from engine.system import System


# ---------------------------------------------------------------- microstructure
def test_obi_and_microprice():
    assert obi([(99, 3)], [(101, 1)]) == pytest.approx(0.5)
    assert obi([(99, 1), (98, 1)], [(101, 1), (102, 3)], k=1) == 0
    assert microprice(99, 101, 3, 1) == pytest.approx(100.5)        # more bids: fair price leans to the ask
    assert microprice(99, 101, 0, 0) == 100


def test_vpin_sees_one_sided_flow():
    v = VPIN(bucket_volume=10, n_buckets=10)
    for _ in range(100):
        v.add(1, "buy")
    assert v.value() == pytest.approx(1.0)                          # all buying: maximally toxic
    v2 = VPIN(bucket_volume=10, n_buckets=10)
    for i in range(100):
        v2.add(1, "buy" if i % 2 else "sell")
    assert v2.value() == pytest.approx(0.0)


def test_feature_store_is_lookahead_safe_and_drops_late_events():
    fs = FeatureStore(vol_windows_ms=(60_000,), flow_window_ms=10_000)
    fs.on_book("BTC", 1_000, [(99.9, 5)], [(100.1, 1)])
    fs.on_trade("BTC", 2_000, 2.0, "buy")
    fs.on_trade("BTC", 3_000, 1.0, "sell")
    fs.on_book("BTC", 4_000, [(100.9, 1)], [(101.1, 1)])
    snap = fs.snapshot("BTC", 5_000)
    assert snap["signed_volume"] == 1.0 and snap["flow_imbalance"] == pytest.approx(1 / 3)
    assert snap["rv_60s"] > 0 and snap["obi"] == 0
    with pytest.raises(LookaheadError):
        fs.snapshot("BTC", 3_500)                                   # can't answer for a past moment
    fs.on_trade("BTC", 3_500, 9.0, "buy")                            # arrives late: dropped, not mixed in
    assert fs.dropped == 1 and fs.snapshot("BTC", 5_000)["signed_volume"] == 1.0
    assert fs.snapshot("BTC", 20_000)["signed_volume"] == 0         # trades older than the window fall out


# ---------------------------------------------------------------- regimes
def _walk(n, drift, vol, seed, mean_revert=0.0):
    rng = random.Random(seed)
    px, x, out = 100.0, 0.0, []
    for _ in range(n):
        x = x * (1 - mean_revert) + rng.gauss(0, vol)
        px *= math.exp(drift + (x if mean_revert else rng.gauss(0, vol)))
        out.append(px)
    return out


def test_regime_labels():
    trend = _walk(400, 0.004, 0.004, 1)
    assert classify_bars(trend, 42, 0.25, 180, 0.9).label == TRENDING
    calm = _walk(400, 0.0, 0.01, 2)
    assert classify_bars(calm, 42, 0.25, 180, 0.9).label == MEAN_REVERTING
    chop = calm[:-30] + [calm[-31] * (1 + (0.08 if i % 2 else -0.08)) for i in range(30)]   # violent, no direction
    assert classify_bars(chop, 42, 0.25, 180, 0.9).label == HIGH_VOL_CHOP
    rng = random.Random(3)
    lvl, rev = 0.0, []
    for _ in range(800):                                     # log price pulled back to its mean every bar
        lvl = lvl * 0.5 + rng.gauss(0, 0.01)
        rev.append(100 * math.exp(lvl))
    assert variance_ratio(rev) < 0.8
    assert 0.8 < variance_ratio(calm) < 1.25


def test_liquidity_shock_and_strategy_stands_aside():
    lm = LiquidityMonitor(min_obs=20)
    for _ in range(30):
        assert lm.on_book("BTC", 1.0, 1e6) is None
    assert lm.on_book("BTC", 3.0, 1e6) is None                 # 3x but only 3 bps: noise, not a shock
    assert "spread" in lm.on_book("BTC", 9.0, 1e6)
    assert lm.shocked("BTC")
    assert "depth" in lm.on_book("BTC", 1.0, 1e5)
    assert lm.on_book("BTC", 1.1, 9e5) is None and not lm.shocked("BTC")   # back to normal


# ---------------------------------------------------------------- SignalEvent
def test_signal_event_schema():
    s = Signal("BTC", T0, "trend", 1, 0.5, 0.7, 3_600_000, 12.5, TRENDING, max_slippage_bps=6)
    assert s.direction is Direction.LONG and s.reason_code == "TREND_LONG"
    assert s.to_event() == {"strategy_id": "trend", "symbol": "BTC", "direction": "LONG", "expected_edge_bps": 12.5,
                            "confidence": 0.7, "horizon_ms": 3_600_000, "max_slippage_bps": 6, "regime": TRENDING,
                            "reason_code": "TREND_LONG"}
    for bad in (dict(confidence=1.5), dict(strength=-0.1), dict(horizon_ms=-1)):
        kw = dict(symbol="BTC", t=T0, strategy_id="x", direction="FLAT", strength=0.0, confidence=0.0,
                  horizon_ms=0, expected_edge_bps=0.0, regime="UNKNOWN")
        kw.update(bad)
        with pytest.raises(ValueError):
            Signal(**kw)


# ---------------------------------------------------------------- combiner
def sig(sid, d, conf=1.0, strength=1.0, edge=20.0, slip=0.0):
    return Signal("BTC", T0, sid, d, strength, conf, 3_600_000, edge, TRENDING, max_slippage_bps=slip)


def test_combiner_agrees_conflicts_and_shares_correlated_weight():
    c = combine([sig("a", 1, slip=8), sig("b", 1, slip=5)])
    assert c.direction is Direction.LONG and c.confidence == 1.0 and c.max_slippage_bps == 5
    half = combine([sig("a", 1), sig("b", 1), sig("c", -1, conf=0.5)])
    assert half.direction is Direction.LONG and half.confidence < 0.8          # conflict costs confidence
    assert half.expected_edge_bps < 20                                         # and expected edge
    assert combine([sig("a", 1), sig("b", -1)]).direction is Direction.FLAT   # dead even: no trade
    # a and b are the same idea (corr 0.95); c disagrees. Without the correlation a+b outvote c 2:1;
    # counted as ~one opinion they barely outweigh it, so the combined view is much weaker.
    free = combine([sig("a", 1), sig("b", 1), sig("c", -1, conf=0.6)])
    crowded = combine([sig("a", 1), sig("b", 1), sig("c", -1, conf=0.6)], corr={("a", "b"): 0.95})
    assert free.direction is Direction.LONG
    assert crowded.confidence < free.confidence


def test_component_signals_are_not_traded_alone():
    c = cfg()
    clock = SimClock(T0)
    s = System(c, clock.now, {"BTC": inst("BTC")}, ["BTC"], raise_errors=True, alert_send=lambda t: None)
    s.bus.publish(Signal("BTC", T0, "x", 1, 1.0, 1.0, 1, 50.0, TRENDING, component=True))
    assert "BTC" not in s.portfolio.signals
    s.bus.publish(Signal("BTC", T0, "combo", 1, 1.0, 1.0, 1, 50.0, TRENDING))
    assert s.portfolio.signals["BTC"].strategy_id == "combo"


def test_imbalance_study_uses_train_cutoffs_and_measures_out_of_sample():
    from engine.research_micro import analyse
    rows, mid = [], 100.0
    rng = random.Random(5)
    for i in range(4000):
        x = rng.uniform(-1, 1)
        rows.append((i * 500, mid, x, 1.0))
        mid *= 1 + 0.0002 * x                               # the imbalance really predicts the next tick
    r = analyse(rows, [1])
    assert r["obi_lo"] < 0 < r["obi_hi"]
    assert r["h"][1]["move_bps"] > 0.5 and r["h"][1]["hit"] > 0.9
    flat = [(t, 100.0 * (1 + 0.0001 * rng.gauss(0, 1)), x, 1.0) for t, _, x, _ in rows]   # imbalance means nothing
    assert abs(analyse(flat, [1])["h"][1]["move_bps"]) < 0.3

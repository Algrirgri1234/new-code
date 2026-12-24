"""The fast screen must compute exactly the engine's features, never look ahead, and pay its costs."""
import math
import random

import pytest

from engine.backtest.fast import calibrate_beta, decide, features, raw_signal, simulate, stats
from engine.signals.features import efficiency_ratio, ewma_vol, log_returns, momentum, rolling_vol_percentile


def walk(n, drift=0.0, vol=0.01, seed=1):
    rng = random.Random(seed)
    px, out = 100.0, []
    for _ in range(n):
        px *= math.exp(drift + rng.gauss(0, vol))
        out.append(px)
    return out


def test_features_match_the_engine_bar_by_bar():
    c = walk(700, seed=3)
    f = features(c, [6, 18, 42, 90], 30, 42, 180)
    for i in (300, 450, 699):
        hist = c[:i + 1]
        r = log_returns(hist)
        assert f["vol"][i] == pytest.approx(ewma_vol(r, 30), rel=1e-4)
        assert f["er"][i] == pytest.approx(efficiency_ratio(hist, 42), rel=1e-9)
        assert f["vp"][i] == pytest.approx(rolling_vol_percentile(r, 180), abs=1e-9)
        assert f["mom"][42][i] == pytest.approx(momentum(hist, 42), rel=1e-12)


def test_no_lookahead_in_features():
    c = walk(600, seed=4)
    f1 = features(c, [18], 30, 42, 180)
    c2 = c[:400] + [x * 3 for x in c[400:]]               # change the future only
    f2 = features(c2, [18], 30, 42, 180)
    for k in ("vol", "er", "vp"):
        assert f1[k][:400] == f2[k][:400]


def _data(series):
    return {"syms": list(series), "closes": series, "times": list(range(len(next(iter(series.values()))))),
            "tf": "4h", "sector": {s: "x" for s in series}}


P = {"horizon": 42, "high_vol_pct": 0.9, "exit_er_frac": 0.6, "min_agreement": 0.5, "min_edge_bps": 5,
     "allow_short": True, "er_min": 0.25, "lookbacks": [6, 18, 42, 90]}
RISK = {"target_vol": 0.2, "kelly_fraction": 0.25, "kelly_cap": 1.0, "max_asset": 1.0, "max_sector": 1.5,
        "max_gross": 2.5, "band": 0.4, "min_trade": 0.02, "resize_every": 6}


def test_trend_pays_and_noise_does_not():
    trend = {"A": walk(1500, drift=0.003, vol=0.01, seed=5)}
    d = _data(trend)
    d["feats"] = {tuple(P["lookbacks"]): {"A": features(trend["A"], P["lookbacks"], 30, 42, 180)}}
    f = d["feats"][tuple(P["lookbacks"])]["A"]
    beta = calibrate_beta(f, trend["A"], P["lookbacks"], 42, 0, 1000, 250)
    assert beta > 0
    up = simulate(d, P, RISK, {"A": beta}, 0, 1500, 250, 6.5, 0.3)
    assert up["curve"][-1][1] > 1.2 and up["trades"] > 0
    noise_rets = []
    for seed in range(6):
        nz = {"A": walk(1500, vol=0.01, seed=100 + seed)}
        dn = _data(nz)
        dn["feats"] = {tuple(P["lookbacks"]): {"A": features(nz["A"], P["lookbacks"], 30, 42, 180)}}
        fn = dn["feats"][tuple(P["lookbacks"])]["A"]
        b = calibrate_beta(fn, nz["A"], P["lookbacks"], 42, 0, 1000, 250)
        res = simulate(dn, P, RISK, {"A": b}, 1000, 1500, 250, 6.5, 0.3)   # out of sample
        noise_rets.append(res["curve"][-1][1] - 1)
    assert sum(noise_rets) / len(noise_rets) < 0.02                   # no edge on random walks


def test_costs_are_charged():
    trend = {"A": walk(1500, drift=0.003, vol=0.01, seed=5)}
    d = _data(trend)
    d["feats"] = {tuple(P["lookbacks"]): {"A": features(trend["A"], P["lookbacks"], 30, 42, 180)}}
    cheap = simulate(d, P, RISK, {"A": 0.1}, 0, 1500, 250, 0.0, 0.3)
    dear = simulate(d, P, RISK, {"A": 0.1}, 0, 1500, 250, 10.0, 0.3)
    assert dear["cost"] > 0 and dear["curve"][-1][1] < cheap["curve"][-1][1]
    out = simulate(d, P, RISK, {"A": 0.1}, 0, 1500, 250, 500.0, 0.3)      # costs eat any edge: stays out
    assert out["trades"] == 0 and out["curve"][-1][1] == 1.0
    assert stats(cheap["curve"], "4h", 1.0)["max_dd"] >= 0

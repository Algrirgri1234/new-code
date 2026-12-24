"""Trade-quality ideas in the fast screen: hooks change only what they claim, never look ahead, and the ML filter
trains only on trades that closed before the window it is used in."""
import math
import random

from engine.backtest.fast import features, simulate
from engine.backtest.meta import MIN_TRADES, context, entry_features, make_gate, train_gate
from engine.research_ideas import quiet_mask, trade_stats

P = {"horizon": 42, "high_vol_pct": 0.9, "exit_er_frac": 0.6, "min_agreement": 0.5, "min_edge_bps": 5,
     "allow_short": True, "er_min": 0.25, "lookbacks": [6, 18, 42, 90]}
RISK = {"target_vol": 0.2, "kelly_fraction": 0.25, "kelly_cap": 1.0, "max_asset": 1.0, "max_sector": 1.5,
        "max_gross": 2.5, "band": 0.4, "min_trade": 0.02, "resize_every": 6}
H = 3_600_000


def walk(n, drift=0.0, vol=0.01, seed=1):
    rng = random.Random(seed)
    px, out = 100.0, []
    for k in range(n):
        d = drift(k) if callable(drift) else drift
        px *= math.exp(d + rng.gauss(0, vol))
        out.append(px)
    return out


def _data(series, start=0):
    n = len(next(iter(series.values())))
    d = {"syms": list(series), "closes": series, "times": [start + (k + 1) * H for k in range(n)], "tf": "1h",
         "sector": {s: "x" for s in series}, "vols": {s: [1.0] * n for s in series}}
    d["feats"] = {tuple(P["lookbacks"]): {s: features(c, P["lookbacks"], 30, 42, 180) for s, c in series.items()}}
    return d


def _trendy(seed=5, n=2500):
    # trends that switch direction: many trades, some winners, some losers
    return walk(n, drift=lambda k: 0.003 if (k // 400) % 2 == 0 else -0.003, vol=0.01, seed=seed)


def test_no_hooks_is_the_strategy_and_logs_its_trades():
    d = _data({"A": _trendy()})
    a = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3)
    b = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {})
    assert a["curve"] == b["curve"] and a["log"] == b["log"]
    assert len(a["log"]) >= 2
    for t in a["log"]:
        c = d["closes"]["A"]
        assert t["i1"] < 2500 - 1
        assert math.isclose(t["ret"], t["dir"] * (c[t["i1"]] / c[t["i0"]] - 1) - 13 / 1e4)


def test_quiet_everywhere_means_no_trades_and_gate_true_changes_nothing():
    d = _data({"A": _trendy()})
    base = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3)
    q = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"quiet": [True] * 2500})
    assert q["trades"] == 0 and q["curve"][-1][1] == 1.0 and q["log"] == []
    g = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"gate": lambda s, i, dd: True})
    assert g["curve"] == base["curve"]
    no = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"gate": lambda s, i, dd: False})
    assert no["trades"] == 0 and no["log"] == []


def test_quiet_entry_waits_for_the_first_open_bar():
    d = _data({"A": _trendy()})
    base = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3)
    first = base["log"][0]["i0"]
    mask = [first <= k < first + 5 for k in range(2500)]
    q = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"quiet": mask})
    assert q["log"][0]["i0"] == first + 5


def test_stop_ends_the_trade_early_and_stays_flat_until_a_new_signal():
    d = _data({"A": _trendy()})
    base = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3)
    mg = {"r_mult": 0.2, "scale_at": 50.0, "scale_frac": 0.5, "be_bps": 13, "stop": True}
    s = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"mgmt": mg})
    early = [t for t, b in zip(s["log"], base["log"]) if t["i1"] < b["i1"]]
    assert early, "a tight stop must cut at least one trade short"
    assert all(x["ret"] > -0.2 for x in s["log"])


def test_scale_out_keeps_half_after_the_target():
    up = walk(1500, drift=0.003, vol=0.005, seed=9)
    d = _data({"A": up})
    mg = {"r_mult": 0.5, "scale_at": 1.5, "scale_frac": 0.5, "be_bps": 13, "stop": False}
    base = simulate(d, P, RISK, {"A": 0.05}, 0, 1500, 250, 6.5, 0.3)
    s = simulate(d, P, RISK, {"A": 0.05}, 0, 1500, 250, 6.5, 0.3, {"mgmt": mg})
    assert s["curve"][-1][1] > 1.0
    assert s["curve"][-1][1] - 1 < base["curve"][-1][1] - 1      # half the position rode the trend


def test_throttle_cuts_size_after_a_losing_streak():
    d = _data({"A": _trendy()})
    base = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3)
    thr = {"n": 20, "min_win": 0.45, "factor": 0.25, "history": [-0.01] * 20}
    t = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3, {"throttle": thr})
    i0 = base["log"][0]["i0"]
    step_b = [e for tt, e in base["curve"]][i0 - 250 + 3] - 1
    step_t = [e for tt, e in t["curve"]][i0 - 250 + 3] - 1
    assert abs(step_t) < abs(step_b) * 0.3
    good = simulate(d, P, RISK, {"A": 0.05}, 0, 2500, 250, 6.5, 0.3,
                    {"throttle": {**thr, "history": [0.01] * 20}})
    assert good["curve"][:i0 - 250 + 5] == base["curve"][:i0 - 250 + 5]


def test_quiet_mask_weekends_and_quietest_hours():
    n = 24 * 14
    d = {"syms": ["A"], "times": [k * H for k in range(n)],                 # day 0 = Thursday 1970-01-01
         "vols": {"A": [(0.1 if (k % 24) in (3, 4) else 1.0) for k in range(n)]}}
    m = quiet_mask(d, 0, n, True, 2)
    sat = 2 * 24 + 10                                                       # Saturday 10:00
    assert m[sat] and m[sat + 24] and not m[sat + 48]                       # Sat, Sun yes; Monday no
    assert m[3] and m[4] and not m[5]
    assert quiet_mask(d, 0, n, False, 0) == [False] * n


def test_entry_features_do_not_look_ahead():
    a, b = _trendy(seed=11), _trendy(seed=12)
    d1 = _data({"BTC": a, "B": b})
    a2 = a[:1200] + [x * 2 for x in a[1200:]]
    d2 = _data({"BTC": a2, "B": b})
    f1, f2 = d1["feats"][tuple(P["lookbacks"])], d2["feats"][tuple(P["lookbacks"])]
    c1, c2 = context(d1, f1, P["lookbacks"]), context(d2, f2, P["lookbacks"])
    for i in (500, 900, 1199):
        assert entry_features(d1, f1["BTC"], c1, "BTC", i, 1, P, 0.05, 6.5, 8760) == \
            entry_features(d2, f2["BTC"], c2, "BTC", i, 1, P, 0.05, 6.5, 8760)


def test_ml_gate_needs_enough_trades_and_must_beat_taking_everything():
    assert train_gate([[0.0]] * (MIN_TRADES - 1), [0.01] * (MIN_TRADES - 1)) is None
    rng = random.Random(3)
    rows, rets = [], []
    for _ in range(800):                     # feature 0 tells winners from losers; feature 1 is noise
        x = rng.random()
        rows.append([x, rng.random()])
        rets.append((0.02 if x > 0.6 else -0.01) + rng.gauss(0, 0.002))
    tr = train_gate(rows, rets)
    assert tr["model"] is not None and tr["val"]["val_kept"] > tr["val"]["val_all"]
    gate = make_gate(tr, lambda s, i, dd: rows[i])
    kept = [i for i in range(600, 800) if gate("A", i, 1)]
    assert kept and sum(rets[i] for i in kept) / len(kept) > 0.01
    noise = [[rng.random(), rng.random()] for _ in range(800)]
    nr = [rng.gauss(0, 0.01) for _ in range(800)]
    t2 = train_gate(noise, nr)
    assert t2 is None or t2["model"] is None or t2["val"]["val_kept"] > t2["val"]["val_all"]


def test_trade_stats():
    s = trade_stats([{"ret": 0.02}, {"ret": -0.01}, {"ret": -0.01}, {"ret": 0.04}])
    assert s["n"] == 4 and s["win"] == 0.5 and math.isclose(s["avg_win"], 0.03) and math.isclose(s["avg_loss"], -0.01)

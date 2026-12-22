import pytest

from helpers import cfg, inst, make_bars
from engine.backtest.engine import run_backtest
from engine.backtest.metrics import metrics
from engine.backtest.walkforward import calibrate_beta, walk_forward


def test_trend_is_followed_and_costs_are_counted():
    c = cfg()
    c.strategy.warmup_bars = 120
    data = {"BTC": make_bars("BTC", 500, drift=0.003, vol=0.008, seed=2)}
    r = run_backtest(c, data, {"BTC": inst("BTC")})
    m = r["metrics"]
    assert r["bus_errors"] == 0
    assert m["trades"] > 0 and m["fees"] > 0
    assert m["return"] > 0                                    # a clean up-trend is caught
    assert r["system"].pf.qty("BTC") > 0


def test_noise_market_mostly_stays_out():
    c = cfg()
    c.strategy.warmup_bars = 120
    data = {"BTC": make_bars("BTC", 500, drift=0.0, vol=0.01, seed=9)}
    r = run_backtest(c, data, {"BTC": inst("BTC")})
    assert r["metrics"]["max_dd"] < 0.10


def test_funding_is_paid_by_longs():
    c = cfg()
    c.strategy.warmup_bars = 120
    bars = make_bars("BTC", 300, drift=0.003, vol=0.006, seed=4)
    fund = {"BTC": [(b.t + 1000, 0.001) for b in bars[150::2]]}      # 0.1% every 8h-ish, longs pay
    r0 = run_backtest(c, {"BTC": bars}, {"BTC": inst("BTC")})
    r1 = run_backtest(c, {"BTC": bars}, {"BTC": inst("BTC")}, funding=fund)
    assert r1["metrics"]["funding"] < 0
    assert r1["metrics"]["return"] < r0["metrics"]["return"]


def test_metrics_basics():
    curve = [(i * 86_400_000, 100 * (1.001 ** i)) for i in range(366)]
    m = metrics(curve)
    assert m["return"] == pytest.approx(1.001 ** 365 - 1, rel=1e-6)
    assert m["max_dd"] == 0.0
    dd = metrics([(0, 100), (1, 120), (2, 90), (3, 130)])
    assert dd["max_dd"] == pytest.approx(0.25)


def test_calibration_and_walk_forward_run_out_of_sample():
    c = cfg()
    c.strategy.warmup_bars = 120
    data = {"BTC": make_bars("BTC", 2400, drift=0.0015, vol=0.01, seed=11),
            "ETH": make_bars("ETH", 2400, drift=-0.001, vol=0.012, seed=12)}
    ins = {"BTC": inst("BTC"), "ETH": inst("ETH")}
    first, last = data["BTC"][0].t, data["BTC"][-1].t
    assert calibrate_beta(c, data, first, last) > 0              # persistent drifts are predictable
    res = walk_forward(c, data, ins, train_days=150, test_days=60, grid={"er_min": [0.15, 0.3]}, log=lambda s: None)
    assert res["windows"]
    for w in res["windows"]:
        assert w["train"][1] == w["test"][0]                     # chosen on the past, tested on what follows
    assert res["oos_curve"][0][0] >= res["windows"][0]["test"][0]


def test_pure_noise_has_no_edge_and_fills_are_honest():
    """The check professionals run first: on random walks a correct backtest can't make money, and every
    fill must sit at the open of the candle it happened in (plus costs), never at an older price."""
    import bisect
    syms = ["A", "B", "C", "D", "E", "F", "G"]
    data = {s: make_bars(s, 2190, drift=0.0, vol=0.012, seed=i + 50) for i, s in enumerate(syms)}
    ins = {s: inst(s, "crypto-alt") for s in syms}
    r = run_backtest(cfg(), data, ins, audit_memory=True)
    m = r["metrics"]
    assert m["sharpe"] < 1.5 and m["return"] < 0.5
    ts = {s: [b.t for b in data[s]] for s in syms}
    for rec in r["system"].audit.memory:
        if rec["kind"] != "fill":
            continue
        f = rec["e"]
        i = bisect.bisect_right(ts[f["symbol"]], f["t"]) - 1
        assert abs(float(f["px"]) / data[f["symbol"]][i].o - 1) < 0.002

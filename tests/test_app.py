"""The live paper runner, end to end, with the exchange replaced by a fake (no network)."""
import time

import pytest

from helpers import make_bars
import engine.app as app
from engine.config import EngineCfg
from engine.core.events import TF_MS, Bar, Book
from engine.core.instruments import Instrument

STEP = TF_MS["4h"]
NOW = [0]


class FakeREST:
    def __init__(self, coins, *a, **k):
        self.coins = coins
        start = (1_760_000_000_000 // STEP) * STEP - 400 * STEP
        self.bars = {n: make_bars(n, 420, start=start, drift=0.003 if n == "BTC" else -0.002, vol=0.008, seed=i)
                     for i, n in enumerate(coins)}
        self.calls = 0

    def instruments(self, sectors):
        return {n: Instrument(n, sz_decimals=4, lot_size=1e-4, venue_rule="hyperliquid", sector=sectors[n])
                for n in self.coins}

    def candles(self, name, tf, start, end):
        self.calls += 1
        return [b for b in self.bars[name] if start <= b.t < end]

    def book(self, name, depth_bps=10.0):
        b = [x for x in self.bars[name] if x.t + STEP <= NOW[0]][-1]
        return Book(name, NOW[0], b.c * 0.9999, b.c * 1.0001, 1, 1, 1e7, 1e7)

    def meta(self):
        return {c: {"funding": 0.0000125, "mark": 100.0, "szDecimals": 4, "maxLeverage": 20} for c in self.coins.values()}


class FakeWS:
    def __init__(self, coins, tf, out, *a, **k):
        self.out, self.last_msg_ms = out, 0

    def start(self):
        pass

    def stop(self):
        pass


@pytest.fixture
def engine_cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "HyperliquidREST", FakeREST)
    monkeypatch.setattr(app, "HyperliquidWS", FakeWS)
    c = EngineCfg()
    c.data_dir = str(tmp_path)
    c.markets = ["BTC", "ETH"]
    c.equity = 10_000
    c.telegram_token = c.telegram_chat = ""
    return c


def run_until(eng, rest, upto_index):
    for i in range(380, upto_index):
        bar = rest.bars["BTC"][i]
        NOW[0] = bar.t + STEP + 30_000
        eng.clock.now = lambda: NOW[0]
        for n in rest.coins:
            b = rest.bars[n][i + 1]
            eng.q.put(("bar", Bar(**{**b.__dict__, "closed": False})))
            eng.q.put(("book", Book(n, NOW[0], b.o * 0.9999, b.o * 1.0001, 1, 1, 1e7, 1e7)))
        eng.ws.last_msg_ms = NOW[0]
        eng.tick()
        NOW[0] += 61_000
        eng.tick()
        NOW[0] += 5 * 60_000
        eng.tick()


def test_paper_engine_runs_and_recovers(engine_cfg, monkeypatch):
    first = FakeREST({"BTC": "BTC", "ETH": "ETH"})
    NOW[0] = first.bars["BTC"][380].t + STEP + 1000
    monkeypatch.setattr(app, "HyperliquidREST", lambda coins, *a, **k: first)
    monkeypatch.setattr(app.LiveClock, "now", lambda self: NOW[0])
    eng = app.PaperEngine(engine_cfg)
    eng.recover()
    eng.warm_up()
    eng.sys.oms.reconcile()
    run_until(eng, first, 410)
    assert eng.sys.bus.errors == 0
    signals = [r for r in eng.sys.audit.memory or []] if eng.sys.audit.memory else []
    pf = eng.sys.pf
    assert pf.traded_notional > 0                       # it traded on live-like data
    eq_before = pf.equity()
    pos_before = {s: p.qty for s, p in pf.positions.items()}
    eng.snapshot()
    eng.sys.record("noop", {})
    del eng                                             # crash
    eng2 = app.PaperEngine(engine_cfg)
    eng2.recover()
    assert {s: p.qty for s, p in eng2.sys.pf.positions.items()} == pos_before          # exact, to the last digit
    assert eng2.sys.venue.positions() == {s: q for s, q in pos_before.items() if q}
    eng2.warm_up()
    rep = eng2.sys.oms.reconcile()
    assert rep["positions"] == {}                       # engine and venue agree after the restart
    assert eng2.sys.pf.equity() == pytest.approx(eq_before, rel=0.02)

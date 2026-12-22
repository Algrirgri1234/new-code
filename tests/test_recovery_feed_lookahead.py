from decimal import Decimal
import copy
import json

import pytest

from helpers import T0, book, cfg, inst, make_bars
from engine.core.clock import SimClock
from engine.core.events import TF_MS, Bar, DataGap, OrderIntent, Side, Timer
from engine.core.portfolio import Portfolio
from engine.core.store import StateStore
from engine.data.feed import BarAssembler, find_gaps
from engine.recovery import apply_record, empty_state
from engine.signals.history import HistoryView, LookaheadError
from engine.system import System

STEP = TF_MS["4h"]


# ---------------------------------------------------------------- crash recovery
def session(tmp_path):
    store = StateStore(str(tmp_path / "state"))
    clock = SimClock(T0)
    c = cfg()
    s = System(c, clock.now, {"BTC": inst("BTC")}, ["BTC"], raise_errors=True, alert_send=lambda t: None,
               record=lambda k, d: store.record(k, d, clock.now()))
    s.bus.publish(book("BTC", clock.now(), 100.0))
    for i, q in enumerate((1.0, 0.5, -0.7)):
        side = Side.BUY if q > 0 else Side.SELL
        s.oms.submit(OrderIntent(f"i{i}", "BTC", side, abs(q), algo="market", urgency=1.0), abs(q))
        clock.set(clock.now() + 2000)
        s.bus.publish(book("BTC", clock.now(), 100.0 + 0.01 * i))
        s.bus.publish(Timer(clock.now()))
    return store, s


def test_state_rebuilt_after_crash(tmp_path):
    store, s = session(tmp_path)
    before = s.pf.to_dict()
    del s                                                       # "power cut": all objects gone
    st = StateStore(str(tmp_path / "state")).load(apply_record, initial=empty_state(10_000))
    pf = Portfolio.from_dict(st["portfolio"])
    assert pf.positions["BTC"].qty == Decimal(before["positions"]["BTC"]["qty"])   # exact after the crash
    assert pf.cash == Decimal(before["cash"])
    assert len(st["fills"]) == 3


def test_torn_last_line_and_snapshot(tmp_path):
    store, s = session(tmp_path)
    with open(store.journal.path, "a") as f:
        f.write('{"seq": 999, "kind": "fill", "da')            # crash in the middle of a write
    st = StateStore(str(tmp_path / "state")).load(apply_record, initial=empty_state(10_000))
    assert len(st["fills"]) == 3
    store2 = StateStore(str(tmp_path / "state"))
    store2.snapshot(json.loads(json.dumps(st)), T0)
    st2 = StateStore(str(tmp_path / "state")).load(apply_record, initial=empty_state(10_000))
    assert Decimal(st2["portfolio"]["positions"]["BTC"]["qty"]) == Decimal(st["portfolio"]["positions"]["BTC"]["qty"])


def test_replayed_fill_not_double_counted(tmp_path):
    store, s = session(tmp_path)
    recs = list(store.journal.read())
    fill = next(r for r in recs if r["kind"] == "fill")
    store.record("fill", fill["data"], T0)                     # same fill journaled twice
    st = StateStore(str(tmp_path / "state")).load(apply_record, initial=empty_state(10_000))
    assert len(st["fills"]) == 3


# ---------------------------------------------------------------- gaps
def test_find_gaps():
    bars = make_bars(n=10)
    holed = bars[:3] + bars[5:]
    assert find_gaps(holed, STEP) == [(bars[3].t, bars[4].t)]
    assert find_gaps(bars, STEP, end=bars[-1].t + 3 * STEP) == [(bars[-1].t + STEP, bars[-1].t + 2 * STEP)]


def test_assembler_closes_bars_and_backfills_gaps():
    bars = make_bars(n=20)
    closed, gaps = [], []
    asm = BarAssembler("4h", lambda s, tf, a, b: [x for x in bars if a <= x.t < b], closed.append, gaps.append)
    asm.seed("BTC", bars[:10])
    live = lambda i: Bar(**{**bars[i].__dict__, "closed": False})
    asm.on_update(live(10), bars[10].t + 60_000)
    asm.on_update(live(11), bars[11].t + 60_000)              # bar 10 closed
    assert [b.t for b in closed] == [bars[10].t] and not gaps
    asm.on_update(live(15), bars[15].t + 60_000)              # stream skipped 12..14
    assert [b.t for b in closed][-4:] == [bars[i].t for i in (11, 12, 13, 14)]
    assert gaps and gaps[0].filled


def test_assembler_reports_unfilled_gap_and_closes_on_timer():
    bars = make_bars(n=20)
    closed, gaps = [], []
    missing = {bars[12].t}
    asm = BarAssembler("4h", lambda s, tf, a, b: [x for x in bars if a <= x.t < b and x.t not in missing],
                       closed.append, gaps.append)
    asm.seed("BTC", bars[:10])
    asm.on_timer(bars[14].t + 10_000)                         # quiet stream: timer closes 10..13
    assert any(not g.filled for g in gaps)
    assert bars[12].t not in [b.t for b in closed]


# ---------------------------------------------------------------- lookahead
def test_history_refuses_future_and_open_bars():
    clock = SimClock(T0)
    v = HistoryView(clock.now)
    b = make_bars(n=1)[0]
    with pytest.raises(LookaheadError):
        v.add(b)                                               # closes at T0+4h, it is T0
    with pytest.raises(LookaheadError):
        v.add(Bar(**{**b.__dict__, "closed": False}))
    clock.set(b.t_close)
    v.add(b)
    assert len(v.bars("BTC", "4h")) == 1


def test_changing_the_future_never_changes_past_decisions():
    from engine.backtest.engine import run_backtest
    c = cfg()
    c.strategy.warmup_bars = 120
    data = {"BTC": make_bars("BTC", 400, drift=0.004, vol=0.01, seed=5)}
    cut = data["BTC"][300].t
    other = copy.deepcopy(data)
    for b in other["BTC"][300:]:                               # rewrite the future completely
        b.o, b.h, b.l, b.c = b.o * 0.5, b.h * 0.5, b.l * 0.5, b.c * 0.5
    ins = {"BTC": inst("BTC")}
    r1 = run_backtest(c, data, ins, audit_memory=True)
    r2 = run_backtest(c, other, ins, audit_memory=True)
    d1 = [(r["kind"], r["t"], json.dumps(r["e"], sort_keys=True)) for r in r1["system"].audit.memory if r["t"] <= cut]
    d2 = [(r["kind"], r["t"], json.dumps(r["e"], sort_keys=True)) for r in r2["system"].audit.memory if r["t"] <= cut]
    assert d1 and d1 == d2
    assert r1["curve"][:299] == r2["curve"][:299]


def test_orders_fill_only_after_the_signal():
    from engine.backtest.engine import run_backtest
    c = cfg()
    c.strategy.warmup_bars = 120
    data = {"BTC": make_bars("BTC", 300, drift=0.004, vol=0.01, seed=7)}
    r = run_backtest(c, data, {"BTC": inst("BTC")}, audit_memory=True)
    mem = r["system"].audit.memory
    risk_t = {rec["e"]["intent_id"]: rec["t"] for rec in mem if rec["kind"] == "risk" and rec["e"]["approved"]}
    fills = [rec for rec in mem if rec["kind"] == "fill"]
    assert fills
    for f in fills:
        iid = f["e"]["client_id"].rsplit(".", 1)[0]
        assert f["t"] > risk_t[iid]
        bar = next(b for b in data["BTC"] if b.t <= f["t"] < b.t + STEP)
        assert bar.t >= risk_t[iid]                            # filled on a candle that opened after the decision

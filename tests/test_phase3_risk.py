"""Phase 3 additions: new pre-trade checks, queue position, the independent loss-window and orphan guards,
Monte Carlo."""
import json
import os
from decimal import Decimal as Dec

import pytest

from helpers import T0, book, cfg, inst
from engine.backtest.stress import daily_returns, monte_carlo, stressed
from engine.core.clock import SimClock
from engine.core.events import Book, DataGap, Fill, OrderIntent, OrderStatus, OrderType, Side, Timer, Trade
from engine.system import System
from engine.watchdog import Watchdog, loss_window, read_halt, write_halt


def build(**risk):
    c = cfg()
    for k, v in risk.items():
        setattr(c.risk, k, v)
    clock = SimClock(T0)
    s = System(c, clock.now, {"BTC": inst("BTC"), "ETH": inst("ETH")}, ["BTC", "ETH"], raise_errors=True,
               alert_send=lambda t: None)
    for sym in ("BTC", "ETH"):
        s.bus.publish(book(sym, clock.now(), 100.0, spread_bps=2))
        s.pf.mark(sym, 100.0)
    return s, clock


def intent(sym="BTC", side=Side.BUY, qty=1.0, edge=0.0, iid="i"):
    return OrderIntent(iid, sym, side, qty, OrderType.LIMIT, expected_edge_bps=edge)


def deep_book(t, mid=100.0, sizes=(1, 1, 1, 1, 1), step=0.05, rt=0):
    bids = [(mid - 0.01 - i * step, sz) for i, sz in enumerate(sizes)]
    asks = [(mid + 0.01 + i * step, sz) for i, sz in enumerate(sizes)]
    return Book("BTC", t, bids[0][0], asks[0][0], bids[0][1], asks[0][1], 1e7, 1e7, rt=rt, bids=bids, asks=asks)


# ---------------------------------------------------------------- pre-trade checks
def test_net_exposure_cap_shrinks_one_sided_books():
    s, clock = build(max_net=0.5, max_asset_frac=5, max_sector_frac=5, max_gross=5, max_corr_cluster=5)
    eq = s.pf.equity()                                   # 10k$
    d = s.risk.check(intent(qty=80))                     # 8k$ long > 0.5x net
    assert d.approved and float(d.qty) == pytest.approx(0.5 * eq / s.risk.books["BTC"].ask, rel=1e-3)
    assert any("net exposure" in r for r in d.reasons)


def test_top5_depth_and_slippage_vs_edge():
    s, clock = build()
    s.bus.publish(deep_book(clock.now()))
    assert not s.risk.check(intent(qty=6)).approved                       # 5 levels x 1 can't absorb 6
    d = s.risk.check(intent(qty=4.5, edge=5.0))                           # walking 5 levels ~ 10bps > 5bps edge
    assert not d.approved and "expected edge" in d.reasons[0]
    assert s.risk.check(intent(qty=0.5, edge=5.0)).approved               # first level only: ~1bp


def test_latency_and_unfilled_gap_block_new_risk_but_not_exits():
    s, clock = build(max_latency_ms=1000)
    s.bus.publish(deep_book(clock.now(), sizes=(50,) * 5, rt=clock.now() + 1500))   # arrived 1.5 s late
    d = s.risk.check(intent(qty=1))
    assert not d.approved and "latency" in d.reasons[0]
    s.bus.publish(deep_book(clock.now(), sizes=(50,) * 5))
    assert s.risk.check(intent(qty=1)).approved
    s.bus.publish(DataGap("BTC", "4h", T0 - 100, T0, filled=False, t=T0))
    assert not s.risk.check(intent(qty=1)).approved
    s.pf.apply_fill(Fill("x", "BTC", Side.BUY, 1, 100, 0, "taker", T0))
    assert s.risk.check(intent(side=Side.SELL, qty=1)).approved          # getting out is always allowed
    s.bus.publish(DataGap("BTC", "4h", T0 - 100, T0, filled=True, t=T0))
    assert s.risk.check(intent(qty=1)).approved


# ---------------------------------------------------------------- queue position
def test_resting_order_waits_for_the_queue_in_front():
    s, clock = build()
    v = s.venue
    clock.set(clock.now() + 1000)
    b = deep_book(clock.now(), sizes=(3, 5, 5, 5, 5))
    s.bus.publish(b)
    s.oms.submit(OrderIntent("q", "BTC", Side.BUY, 1, OrderType.LIMIT, algo="passive"), 1)
    clock.set(clock.now() + 1000)
    s.bus.publish(deep_book(clock.now(), sizes=(3, 5, 5, 5, 5)))
    o = s.oms.orders["q.1"]
    assert o.status is OrderStatus.ACK and v.queue["q.1"] == Dec("3")    # 3 lots in front of us at the bid
    px = float(o.limit_px)
    s.bus.publish(Trade("BTC", clock.now() + 10, px, 2.0, "sell"))
    assert s.pf.qty("BTC") == 0 and v.queue["q.1"] == Dec("1")
    s.bus.publish(Trade("BTC", clock.now() + 20, px, 1.5, "sell"))     # 1 ahead, 0.5 reaches us
    assert s.pf.qty("BTC") == Dec("0.5")
    s.bus.publish(Trade("BTC", clock.now() + 30, px - 0.05, 0.1, "sell"))   # trades through: rest fills
    assert s.pf.qty("BTC") == Dec("1")


# ---------------------------------------------------------------- independent guards
def test_loss_window_rule():
    mk = lambda pnls: [[i + 1, "BTC", str(p)] for i, p in enumerate(pnls)]
    assert loss_window(mk([1, -1, -1, -1, -1, -1]), 0, 5, 20, 0.25).startswith("5 losing")
    assert loss_window(mk([1, -1, -1, -1, -1, -1]), 3, 5, 20, 0.25) is None     # older losers already paused for
    assert "win rate" in loss_window(mk([1, -1, -1, -1] * 5), 0, 5, 20, 0.3)
    assert loss_window(mk([1, -1] * 10), 0, 5, 20, 0.25) is None


def test_watchdog_pauses_after_losers_and_cancels_working_orders(tmp_path):
    d = str(tmp_path)
    now = [T0]
    st = {"cash": "1000", "pos": {}, "avg": {}, "orders": {}, "closed": [[T0 - i, "BTC", "-1"] for i in range(5)]}
    json.dump(st, open(os.path.join(d, "venue_paper.json"), "w"))
    json.dump({"t": T0}, open(os.path.join(d, "engine_heartbeat.json"), "w"))
    wd = Watchdog(d, 0.03, 0.15, prices=lambda: {}, now=lambda: now[0], max_streak=5, pause_h=1)
    assert wd.step() == "loss_window"
    h = read_halt(d)
    assert h["cancel_all"] and h["until"] == T0 + 3_600_000
    now[0] = T0 + 3_600_001
    json.dump({"t": now[0]}, open(os.path.join(d, "engine_heartbeat.json"), "w"))
    assert wd.step() is None and read_halt(d) is None                     # pause over, old losers forgotten


def test_orphan_guard_when_the_engine_goes_silent(tmp_path):
    d = str(tmp_path)
    now = [T0]
    st = {"cash": "1000", "pos": {}, "avg": {}, "orders": {"a.1": {}}, "closed": []}
    json.dump(st, open(os.path.join(d, "venue_paper.json"), "w"))
    json.dump({"t": T0 - 200_000}, open(os.path.join(d, "engine_heartbeat.json"), "w"))
    wd = Watchdog(d, 0.03, 0.15, prices=lambda: {}, now=lambda: now[0], heartbeat_timeout_s=90)
    assert wd.step() == "orphan" and read_halt(d)["kind"] == "orphan"
    json.dump({"t": T0}, open(os.path.join(d, "engine_heartbeat.json"), "w"))
    assert wd.step() is None and read_halt(d) is None                     # engine back: lifted


def test_venue_cancels_working_orders_on_halt_but_keeps_exits(tmp_path):
    from engine.venues.paper import PaperVenue
    s, clock = build()
    v = PaperVenue(s.cfg.exec, s.bus, clock.now, s.inst, cash=1000, state_path=str(tmp_path / "venue_paper.json"))
    v.books["BTC"] = book("BTC", clock.now(), 100.0)
    v.pos["BTC"], v.avg["BTC"] = Dec(1), Dec(100)
    from engine.core.events import Order
    v.submit(Order("open.1", "o", "BTC", Side.BUY, 1, OrderType.LIMIT, limit_px=90, post_only=True))
    v.submit(Order("exit.1", "e", "BTC", Side.SELL, 1, OrderType.LIMIT, limit_px=120, post_only=True, reduce_only=True))
    clock.set(clock.now() + 1000)
    v.books["BTC"] = book("BTC", clock.now(), 100.0)
    v.on_timer(Timer(clock.now()))
    assert v.orders["open.1"].status is OrderStatus.ACK
    write_halt(str(tmp_path), "test", "daily", clock.now())
    v.on_timer(Timer(clock.now()))
    assert v.orders["open.1"].status is OrderStatus.CANCELED
    assert v.orders["exit.1"].status is OrderStatus.ACK                   # the way out stays open


# ---------------------------------------------------------------- Monte Carlo / stress
def test_monte_carlo_spreads_and_flags_a_coin_flip():
    rets = [0.01 if i % 2 else -0.0099 for i in range(200)]               # ~zero edge
    m = monte_carlo(rets, n_paths=500, seed=1)
    assert m["return_p5"] < 0 < m["return_p95"] and 0.2 < m["p_loss"] < 0.8
    good = monte_carlo([0.002] * 100, n_paths=200)
    assert good["p_loss"] == 0 and good["max_dd_p95"] == 0
    assert daily_returns([(0, 100.0), (3_600_000, 101.0), (86_400_000, 102.0), (2 * 86_400_000, 99.96)]) == \
        pytest.approx([102 / 101 - 1, 99.96 / 102 - 1])
    c = stressed(cfg())
    assert c.exec.taker_fee_bps == 2 * cfg().exec.taker_fee_bps and c.exec.latency_ms == 4 * cfg().exec.latency_ms


def test_correlated_same_direction_count_limit():
    from helpers import make_bars
    s, clock = build(max_corr_same_dir=1, max_asset_frac=5, max_sector_frac=5, max_gross=5, max_corr_cluster=5)
    for sym in ("BTC", "ETH"):                                    # identical paths: correlation 1
        for b in make_bars(sym, 200, start=T0 - 200 * 14_400_000, seed=1):
            s.view.add(b)
    s.pf.apply_fill(Fill("x", "BTC", Side.BUY, 1, 100, 0, "taker", T0))
    d = s.risk.check(intent("ETH", Side.BUY, 1))
    assert not d.approved and "correlated" in d.reasons[0]
    assert s.risk.check(intent("ETH", Side.SELL, 1)).approved      # the other direction is not stacking
    s.cfg.risk.max_corr_same_dir = 0                                # off (default): only the size caps apply
    assert s.risk.check(intent("ETH", Side.BUY, 1)).approved

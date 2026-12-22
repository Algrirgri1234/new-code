import pytest

from helpers import T0, book, cfg, inst
from engine.core.clock import SimClock
from engine.core.events import (Fill, Order, OrderIntent, OrderStatus, OrderType, OrderUpdate, Side, Timer)
from engine.oms.orders import TransitionError, apply_update, client_id
from engine.system import System


def build(**ex):
    c = cfg()
    for k, v in ex.items():
        setattr(c.exec, k, v)
    clock = SimClock(T0)
    instruments = {"BTC": inst("BTC")}
    s = System(c, clock.now, instruments, ["BTC"], raise_errors=True, alert_send=lambda t: None)
    s.bus.publish(book("BTC", clock.now(), 100.0, spread_bps=2))
    return s, clock


def tick(s, clock, ms, mid=None, **kw):
    clock.set(clock.now() + ms)
    if mid is not None:
        s.bus.publish(book("BTC", clock.now(), mid, **kw))
    s.bus.publish(Timer(clock.now()))


def test_state_machine_rules():
    o = Order("a.1", "a", "BTC", Side.BUY, 1.0, OrderType.LIMIT)
    assert o.status is OrderStatus.VALIDATED
    with pytest.raises(TransitionError):
        apply_update(o, OrderStatus.ACK, 0, 0, 1)                    # must be SENT before the venue can ack it
    apply_update(o, OrderStatus.SENT, 0, 0, 1)
    apply_update(o, OrderStatus.PARTIAL_FILL, 0.4, 100, 1)
    apply_update(o, OrderStatus.FILLED, 1.0, 100, 2)
    with pytest.raises(TransitionError):
        apply_update(o, OrderStatus.EXPIRED, 1.0, 100, 3)
    o2 = Order("b.1", "b", "BTC", Side.BUY, 1.0, OrderType.LIMIT, status=OrderStatus.ACK)
    with pytest.raises(TransitionError):
        apply_update(o2, OrderStatus.FILLED, 0.5, 100, 1)            # FILLED means all of it
    apply_update(o2, OrderStatus.PARTIAL_FILL, 0.5, 100, 1)
    with pytest.raises(TransitionError):
        apply_update(o2, OrderStatus.PARTIAL_FILL, 0.3, 100, 2)      # fills never go down
    with pytest.raises(TransitionError):
        apply_update(o2, OrderStatus.PARTIAL_FILL, 1.5, 100, 2)      # never more than ordered
    assert client_id("t-BTC", 3) == "t-BTC.3"


def test_idempotent_intents_and_orders():
    s, clock = build()
    it = OrderIntent("i1", "BTC", Side.BUY, 1.0, OrderType.LIMIT, algo="market", urgency=1.0)
    s.oms.submit(it, 1.0)
    s.oms.submit(it, 1.0)                                   # same intent again: ignored
    assert len(s.oms.orders) == 1
    o = next(iter(s.oms.orders.values()))
    s.venue.submit(o)                                       # same client id again at the venue: ignored
    tick(s, clock, 1000, 100.0)
    assert float(s.pf.qty("BTC")) == pytest.approx(1.0)


def test_taker_fill_has_fee_slippage_and_latency():
    s, clock = build(latency_ms=500, slippage_bps=2.0, taker_fee_bps=4.5, impact_bps_per_depth=0)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 1.0, algo="market", urgency=1.0), 1.0)
    tick(s, clock, 100, 100.0)
    assert s.pf.qty("BTC") == 0                             # still in flight
    tick(s, clock, 500, 100.0)
    ask = 100.0 * (1 + 1e-4)
    px = ask * (1 + 2e-4)
    p = s.pf.positions["BTC"]
    assert p.qty == 1 and float(p.avg_px) == pytest.approx(px)
    assert float(s.pf.fees_total) == pytest.approx(px * 4.5e-4)


def test_ioc_never_pays_past_its_limit():
    s, clock = build(max_cross_bps=5, slippage_bps=10, impact_bps_per_depth=0)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 1.0, algo="market", urgency=1.0), 1.0)
    tick(s, clock, 1000, 100.0)
    o = next(iter(s.oms.orders.values()))
    assert o.status is OrderStatus.EXPIRED and s.pf.qty("BTC") == 0
    assert not s.oms.algos["i1"]["active"]


def test_passive_rests_then_reprices_then_crosses():
    s, clock = build(passive_timeout_s=60, passive_reprices=1, latency_ms=100)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 1.0, algo="passive"), 1.0)
    tick(s, clock, 200, 100.0)
    first = s.oms.orders["i1.1"]
    assert first.post_only and first.status is OrderStatus.ACK
    tick(s, clock, 61_000, 100.5)                           # market moved up, timeout -> cancel + reprice
    assert first.status is OrderStatus.CANCELED and "i1.2" in s.oms.orders
    tick(s, clock, 200, 100.5)
    tick(s, clock, 61_000, 101.0)                           # second timeout -> cross
    tick(s, clock, 200, 101.0)
    last = s.oms.orders[max(s.oms.orders)]
    assert last.order_type is OrderType.MARKET and last.status is OrderStatus.FILLED
    assert float(s.pf.qty("BTC")) == pytest.approx(1.0)


def test_resting_order_fills_as_maker_on_trade_through():
    s, clock = build(maker_fee_bps=1.5, latency_ms=100)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 1.0, algo="passive"), 1.0)
    tick(s, clock, 200, 100.0)
    bid = float(s.oms.orders["i1.1"].limit_px)
    tick(s, clock, 1000, bid)                               # ask touches our bid: not through yet
    assert s.pf.qty("BTC") == 0
    tick(s, clock, 1000, bid * 0.998)                       # trades through
    assert float(s.pf.qty("BTC")) == pytest.approx(1.0)
    assert float(s.pf.positions["BTC"].avg_px) == pytest.approx(bid)
    assert float(s.pf.fees_total) == pytest.approx(bid * 1.5e-4)


def test_post_only_that_would_cross_is_rejected_and_repriced():
    s, clock = build(latency_ms=1000, passive_reprices=2)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 1.0, algo="passive"), 1.0)
    tick(s, clock, 1100, 95.0)                              # price fell below our bid before arrival
    assert s.oms.orders["i1.1"].status is OrderStatus.REJECTED
    assert "i1.2" in s.oms.orders and s.oms.orders["i1.2"].limit_px < 95.0


def test_twap_splits_the_order():
    s, clock = build(twap_slices=4, twap_minutes=8, passive_timeout_s=30, latency_ms=100)
    s.oms.submit(OrderIntent("i1", "BTC", Side.BUY, 4.0, algo="twap"), 4.0)
    for _ in range(40):
        tick(s, clock, 20_000, 100.0)
    qtys = [o.qty for o in s.oms.orders.values()]
    assert max(qtys) <= 1.0 + 1e-9
    assert float(s.pf.qty("BTC")) == pytest.approx(4.0)


def test_each_fill_is_applied_once():
    s, clock = build()
    f = Fill("x.1", "BTC", Side.BUY, 1.0, 100.0, 0.05, "taker", clock.now(), fill_id="x.1#1")
    s.bus.publish(f)
    s.bus.publish(f)
    assert s.pf.qty("BTC") == 1.0


def test_reconciliation_adopts_venue_truth():
    s, clock = build()
    s.venue.pos["BTC"] = 2.0                                # venue says 2, engine says 0
    ghost = Order("ghost.1", "ghost", "BTC", Side.SELL, 1.0, OrderType.LIMIT, limit_px=120.0)
    s.venue.orders["ghost.1"] = ghost                       # order the engine does not know
    lost = Order("lost.1", "lost", "BTC", Side.BUY, 1.0, OrderType.LIMIT, limit_px=90.0)
    s.oms.orders["lost.1"] = lost                           # order the venue does not have
    rep = s.oms.reconcile()
    assert s.pf.qty("BTC") == 2.0
    assert rep["orphans"] == ["ghost.1"] and s.venue.orders["ghost.1"].status is OrderStatus.CANCELED
    assert rep["lost"] == ["lost.1"] and lost.status is OrderStatus.CANCELED


def test_reduce_only_enforced_by_venue():
    s, clock = build()
    o = Order("r.1", "r", "BTC", Side.SELL, 1.0, OrderType.MARKET, limit_px=50.0, reduce_only=True)
    s.oms.orders["r.1"] = o
    s.venue.submit(o)
    tick(s, clock, 1000, 100.0)
    assert s.oms.orders["r.1"].status is OrderStatus.REJECTED


def test_paper_venue_state_survives_restart(tmp_path):
    from engine.venues.paper import PaperVenue
    s, clock = build()
    v = PaperVenue(s.cfg.exec, s.bus, clock.now, s.inst, cash=1000, state_path=str(tmp_path / "v.json"))
    o = Order("p.1", "p", "BTC", Side.BUY, 1.0, OrderType.MARKET, limit_px=200.0)
    v.submit(o)
    clock.set(clock.now() + 1000)
    v.books["BTC"] = book("BTC", clock.now(), 100.0)
    v._arrivals()
    v2 = PaperVenue(s.cfg.exec, s.bus, clock.now, s.inst, cash=0, state_path=str(tmp_path / "v.json"))
    assert v2.positions() == {"BTC": 1.0}
    v2.submit(o)                                            # still idempotent after the restart
    assert not v2.inflight

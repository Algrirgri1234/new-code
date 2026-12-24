"""Phase 4 additions: SENT journaling and recovery, Iceberg, Safe Mode, implementation shortfall, daily report,
tamper-evident audit."""
import json
from decimal import Decimal as Dec

import pytest

from helpers import T0, book, cfg, inst
from engine.core.clock import SimClock
from engine.core.events import EquityMark, ExecutionReport, OrderIntent, OrderStatus, OrderType, Side, Timer
from engine.core.store import StateStore
from engine.obs.audit import AuditLog, verify_chain
from engine.obs.report import DailyReport, day_stats
from engine.recovery import apply_record, empty_state
from engine.system import System


def build(tmp_path=None, **ex):
    c = cfg()
    for k, v in ex.items():
        setattr(c.exec, k, v)
    clock = SimClock(T0)
    rec = []
    s = System(c, clock.now, {"BTC": inst("BTC")}, ["BTC"], raise_errors=True, alert_send=lambda t: None,
               record=lambda k, d: rec.append((k, json.loads(json.dumps(d, default=str)))))
    s.bus.publish(book("BTC", clock.now(), 100.0, spread_bps=2))
    s.pf.mark("BTC", 100.0)
    return s, clock, rec


def tick(s, clock, ms, mid=100.0):
    clock.set(clock.now() + ms)
    s.bus.publish(book("BTC", clock.now(), mid, spread_bps=2))
    s.bus.publish(Timer(clock.now()))


def test_validated_then_sent_are_both_journaled_before_the_venue_sees_it():
    s, clock, rec = build()
    s.oms.submit(OrderIntent("j", "BTC", Side.BUY, 1, algo="market", urgency=1.0), 1)
    kinds = [k for k, _ in rec]
    assert kinds.index("order_new") < kinds.index("order_sent")
    assert dict(rec)["order_new"]["status"] == "VALIDATED"
    assert "book" in dict(rec)["order_sent"] and dict(rec)["order_sent"]["book"]["bid"] > 0


def test_crash_between_validated_and_sent(tmp_path):
    """Order journaled as VALIDATED, process dies before sending: recovery marks it never-sent, no duplicate."""
    store = StateStore(str(tmp_path))
    s, clock, _ = build()
    o = {"client_id": "k.1", "intent_id": "k", "symbol": "BTC", "side": "buy", "qty": "1", "order_type": "limit",
         "limit_px": "99", "post_only": True, "reduce_only": False, "status": "VALIDATED", "filled_qty": "0",
         "avg_px": "0", "fees": "0", "venue_id": "", "created_t": T0, "updated_t": T0, "reject_reason": "",
         "parent_id": ""}
    store.record("order_new", o, T0)
    st = StateStore(str(tmp_path)).load(apply_record, initial=empty_state(10_000))
    s.oms.load(st["orders"], st["algos"], set(st["fills"]))
    rep = s.oms.reconcile()
    assert rep["lost"] == ["k.1"] and s.oms.orders["k.1"].reject_reason == "never sent"
    assert s.oms.orders["k.1"].status is OrderStatus.CANCELED and not s.venue.open_orders()


def test_iceberg_shows_slices_and_completes():
    s, clock, rec = build(iceberg_display_frac=0.25, latency_ms=100)
    s.oms.submit(OrderIntent("ice", "BTC", Side.BUY, 2, algo="iceberg"), 2)
    shown = []
    for _ in range(40):
        live = [o for o in s.oms.orders.values() if not o.status.terminal]
        if live:
            shown.append(live[0].qty)
            px = float(live[0].limit_px)
            tick(s, clock, 200)                              # the slice reaches the book and rests
            tick(s, clock, 200, px - 0.5)                    # then the market trades through our bid: it fills
        else:
            tick(s, clock, 200)
        if s.pf.qty("BTC") == 2:
            break
    assert s.pf.qty("BTC") == Dec(2)
    assert max(shown) == Dec("0.5")                          # never more than 25% visible at once
    assert all(o.order_type is OrderType.LIMIT and o.post_only for o in s.oms.orders.values())


def test_position_mismatch_puts_the_oms_in_safe_mode():
    s, clock, rec = build()
    s.venue.pos["BTC"] = Dec(2)                              # venue says 2, we say 0
    rep = s.oms.reconcile()
    assert rep["positions"] and s.oms.safe_mode and s.pf.qty("BTC") == 2
    s.oms.submit(OrderIntent("new", "BTC", Side.BUY, 1, algo="market", urgency=1.0), 1)
    assert "new" not in s.oms.algos                          # new risk blocked
    s.oms.submit(OrderIntent("out", "BTC", Side.SELL, 2, algo="market", urgency=1.0, reduce_only=True), 2)
    assert "out" in s.oms.algos                              # getting out still works
    s.oms.clear_safe_mode()
    assert not s.oms.safe_mode and ("safe_mode", {"reason": "", "on": False}) in rec


def test_execution_report_measures_shortfall_against_the_decision_mid():
    s, clock, rec = build(slippage_bps=2.0, taker_fee_bps=4.5, impact_bps_per_depth=0, latency_ms=100)
    reps = []
    s.bus.subscribe(ExecutionReport, reps.append)
    s.oms.submit(OrderIntent("sf", "BTC", Side.BUY, 1, algo="market", urgency=1.0), 1)
    tick(s, clock, 200, 100.0)
    r = reps[-1]
    # ask = 100.01 (1bp half spread) + 2bps slippage = ~3bps above the decision mid
    assert r.fill_ratio == 1 and r.shortfall_bps == pytest.approx(3.0, abs=0.05)
    assert r.fees_bps == pytest.approx(4.5, abs=0.01) and r.book_at_send["ask"] > r.book_at_send["bid"]


def test_daily_report_numbers_and_message(tmp_path):
    s = day_stats([100, 101, 99, 102], [{"shortfall_bps": 2, "fees_bps": 4.5, "fill_ratio": 1, "filled_notional": 300},
                                        {"shortfall_bps": 5, "fees_bps": 1.5, "fill_ratio": 0.5, "filled_notional": 100}])
    assert s["pnl"] == 2 and s["max_dd"] == pytest.approx(1 - 99 / 101)
    assert s["slippage_bps"] == pytest.approx(2.75) and s["fill_ratio"] == 0.75
    from engine.core.bus import EventBus
    from engine.core.events import Alert
    bus, sent = EventBus(raise_errors=True), []
    bus.subscribe(Alert, sent.append)
    DailyReport(bus, str(tmp_path / "r.json"), 1000)
    day = 86_400_000
    for i, e in enumerate([1000, 1010, 990]):
        bus.publish(EquityMark(T0 - T0 % day + i * 3_600_000, e))
    bus.publish(EquityMark(T0 - T0 % day + day, 1005))       # first mark of the next day closes the report
    assert len(sent) == 1 and "PnL +5.00$" in sent[0].text and "Sharpe" in sent[0].text
    r2 = DailyReport(EventBus(), str(tmp_path / "r.json"), 1000)    # survives a restart mid-day
    assert r2.st["equity"] == [1005]


def test_audit_chain_detects_edits(tmp_path):
    s, clock, _ = build()
    a = AuditLog(s.bus, str(tmp_path))
    s.oms.submit(OrderIntent("au", "BTC", Side.BUY, 1, algo="market", urgency=1.0), 1)
    tick(s, clock, 1000)
    path = next(p for p in (tmp_path).iterdir() if p.name.startswith("audit-"))
    assert verify_chain(str(path)) is None
    a2 = AuditLog(s.bus, str(tmp_path))                     # a restart continues the same chain
    tick(s, clock, 1000)
    a2.write("note", {"x": 1}, t=clock.now())
    assert verify_chain(str(path)) is None
    lines = path.read_text().splitlines()
    lines[1] = lines[1].replace('"kind"', '"kind" ', 1)      # someone edits one past line
    path.write_text("\n".join(lines) + "\n")
    assert verify_chain(str(path)) == 3                      # the line after the edit no longer matches


def test_live_trade_feed_in_arabic():
    from engine.core.events import Alert, Signal
    s, clock, rec = build(latency_ms=100)
    sent = []
    s.bus.subscribe(Alert, lambda a: sent.append(a.text))
    old = Signal("BTC", T0 - 10, "trend", 1, 1.0, 1.0, 1, 30.0, "TRENDING")
    s.bus.publish(old)                                       # history before start: silent
    s.bus.publish(Signal("BTC", T0 + 1, "trend", 1, 1.0, 1.0, 1, 30.0, "TRENDING"))   # same view: silent
    assert not [t for t in sent if "قرار" in t]
    s.bus.publish(Signal("BTC", T0 + 2, "trend", 0, 0.0, 0.0, 1, 0.0, "MEAN_REVERTING", reason="flat: range"))
    assert any("قرار BTC" in t and "خارج السوق" in t for t in sent)
    s.oms.submit(OrderIntent("tf", "BTC", Side.BUY, 1, algo="market", urgency=1.0), 1)
    tick(s, clock, 200)
    msg = [t for t in sent if "صفقة تجريبية" in t]
    assert msg and "شراء BTC" in msg[0] and "المركز الآن: +1 BTC" in msg[0]

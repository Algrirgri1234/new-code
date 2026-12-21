import json
import os

import pytest

from helpers import T0, book, cfg, inst, make_bars
from engine.backtest.registry import dataset_hash, record
from engine.core.clock import SimClock
from engine.core.events import Order, OrderStatus, OrderType, Side, Timer
from engine.core.store import atomic_write_json
from engine.watchdog import Watchdog, clear_halt, read_halt, venue_equity, write_halt

DAY = 86_400_000


def test_equity_from_the_venue_alone():
    st = {"cash": 1000.0, "pos": {"BTC": 2.0, "ETH": -1.0}, "avg": {"BTC": 100.0, "ETH": 50.0}}
    assert venue_equity(st, {"BTC": 110.0, "ETH": 55.0}) == pytest.approx(1000 + 20 - 5)
    with pytest.raises(ValueError):
        venue_equity(st, {"BTC": 110.0})                       # can't value it -> no silent guess


def test_watchdog_trips_daily_then_clears_next_day(tmp_path):
    now = [T0 - T0 % DAY + 3_600_000]
    px = {"BTC": 100.0}
    alerts = []
    atomic_write_json(str(tmp_path / "venue_paper.json"), {"cash": 1000.0, "pos": {"BTC": 10.0}, "avg": {"BTC": 100.0}})
    wd = Watchdog(str(tmp_path), 0.03, 0.15, lambda: px, alert=lambda l, t: alerts.append((l, t)), now=lambda: now[0])
    assert wd.step() is None
    px["BTC"] = 96.5                                           # -35$ on 1000$: -3.5%
    assert wd.step() == "daily" and read_halt(str(tmp_path))["kind"] == "daily"
    assert any(l == "critical" for l, _ in alerts)
    now[0] += DAY                                              # next day: lifted automatically
    assert wd.step() is None and read_halt(str(tmp_path)) is None


def test_watchdog_peak_limit_needs_manual_reset(tmp_path):
    now = [T0]
    px = {"BTC": 100.0}
    atomic_write_json(str(tmp_path / "venue_paper.json"), {"cash": 1000.0, "pos": {"BTC": 10.0}, "avg": {"BTC": 100.0}})
    wd = Watchdog(str(tmp_path), 0.5, 0.15, lambda: px, now=lambda: now[0])
    wd.step()
    for i in range(10):                                        # slow bleed, never 50% in a day
        now[0] += DAY
        px["BTC"] -= 2.0
        wd.step()
    assert read_halt(str(tmp_path))["kind"] == "max_dd"
    now[0] += 5 * DAY
    wd.step()
    assert read_halt(str(tmp_path))["kind"] == "max_dd"         # stays until a person removes it
    clear_halt(str(tmp_path))
    assert read_halt(str(tmp_path)) is None


def test_venue_refuses_new_risk_while_halted_but_lets_you_get_out(tmp_path):
    from engine.config import EngineCfg
    from engine.system import System
    c = cfg()
    clock = SimClock(T0)
    s = System(c, clock.now, {"BTC": inst("BTC")}, ["BTC"], raise_errors=True, alert_send=lambda t: None,
               venue_state=str(tmp_path / "venue_paper.json"))
    s.bus.publish(book("BTC", clock.now(), 100.0))
    s.venue.pos["BTC"], s.venue.avg["BTC"] = 1.0, 100.0
    write_halt(str(tmp_path), "test", "manual", T0)
    s.venue.submit(Order("a.1", "a", "BTC", Side.BUY, 1.0, OrderType.MARKET, limit_px=200.0))
    assert s.venue.orders["a.1"].status is OrderStatus.REJECTED          # even though nothing else checked it
    s.venue.submit(Order("b.1", "b", "BTC", Side.SELL, 1.0, OrderType.MARKET, limit_px=50.0, reduce_only=True))
    clock.set(T0 + 1000)
    s.bus.publish(book("BTC", clock.now(), 100.0))
    assert s.venue.orders["b.1"].status is OrderStatus.FILLED and s.venue.positions() == {}


def test_unreadable_halt_file_fails_closed(tmp_path):
    (tmp_path / "HALT").write_text("{not json")
    assert read_halt(str(tmp_path))["kind"] == "manual"


def test_dataset_hash_and_experiment_record(tmp_path):
    a = {"BTC": make_bars("BTC", 50, seed=1)}
    b = {"BTC": make_bars("BTC", 50, seed=1)}
    assert dataset_hash(a) == dataset_hash(b)
    b["BTC"][10].c *= 1.000001                                  # one candle slightly different
    assert dataset_hash(a) != dataset_hash(b)
    assert dataset_hash(a, {"BTC": [(1, 0.0001)]}) != dataset_hash(a)
    c = cfg()
    c.telegram_token = "123:SECRET"
    path = record("t", c, a, None, {"return": 0.01, "sharpe": 0.5, "max_dd": 0.02}, directory=str(tmp_path))
    e = json.load(open(path))
    assert e["data"]["hash"] == dataset_hash(a) and e["code_hash"] and "SECRET" not in open(path).read()
    assert e["config"]["risk"]["daily_dd_kill"] == c.risk.daily_dd_kill

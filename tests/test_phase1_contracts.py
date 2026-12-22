"""Phase 1 contracts: exact numbers, the order state machine, the three clocks, the strict settings schema."""
import json
from decimal import Decimal as Dec

import pytest

from engine import config as config_mod
from engine.core.events import Book, Fill, Order, OrderStatus, OrderType, Side
from engine.core.num import D, json_default
from engine.core.portfolio import Portfolio
from engine.core.store import StateStore
from engine.oms.orders import TransitionError, apply_update
from engine.recovery import apply_record, empty_state


# ---------------------------------------------------------------- exact numbers
def test_decimal_conversion_is_exact_and_refuses_garbage():
    assert D(0.1) == Dec("0.1") and D("2.50") == Dec("2.50") and D(3) == 3
    for bad in (float("nan"), float("inf"), "nan", "abc", True):
        with pytest.raises((ValueError, TypeError)):
            D(bad)


def test_float_and_ledger_numbers_never_mix_silently():
    o = Order("a.1", "a", "BTC", Side.BUY, 1, OrderType.LIMIT)
    with pytest.raises(TypeError):
        o.qty + 0.1                                     # an estimate can't leak into an order size unconverted


def test_open_and_close_leave_no_dust():
    """The float version left 5.5e-17 BTC behind after this sequence; the ledger is now exactly zero."""
    pf = Portfolio(cash=1000)
    for q in (0.1, 0.2):
        pf.apply_fill(Fill("x", "BTC", Side.BUY, q, 100, 0, "taker", 1))
    pf.apply_fill(Fill("y", "BTC", Side.SELL, 0.3, 110, 0, "taker", 2))
    p = pf.positions["BTC"]
    assert p.qty == 0 and p.avg_px == 0
    assert pf.cash == Dec("1003.0")                     # 0.3 * 10 exactly


def test_ledger_survives_the_journal_exactly(tmp_path):
    store = StateStore(str(tmp_path))
    store.record("fill", {"client_id": "a.1", "symbol": "BTC", "side": "buy", "qty": D("0.123456789"),
                          "px": D("97123.5"), "fee": D("0.00543"), "liq": "taker", "t": 1, "fill_id": "f1"}, 1)
    st = StateStore(str(tmp_path)).load(apply_record, initial=empty_state(1000))
    pf = Portfolio.from_dict(json.loads(json.dumps(st["portfolio"], default=json_default)))
    assert pf.positions["BTC"].qty == Dec("0.123456789")
    assert pf.cash == Dec("1000") - Dec("0.00543")


# ---------------------------------------------------------------- order states
def test_full_state_path_and_illegal_moves():
    o = Order("b.1", "b", "BTC", Side.BUY, "2", OrderType.LIMIT, limit_px="100")
    for st, fq in ((OrderStatus.SENT, 0), (OrderStatus.ACK, 0), (OrderStatus.PARTIAL_FILL, 1),
                   (OrderStatus.FILLED, 2)):
        apply_update(o, st, fq, 100, 1)
    assert o.status.terminal
    for st in OrderStatus:
        with pytest.raises(TransitionError):
            apply_update(o, st, 2, 100, 2)              # nothing leaves a terminal state
    ioc = Order("c.1", "c", "BTC", Side.BUY, 1, OrderType.MARKET)
    apply_update(ioc, OrderStatus.SENT, 0, 0, 1)
    apply_update(ioc, OrderStatus.EXPIRED, 0, 0, 2)    # IOC that found nothing at its limit
    with pytest.raises(TransitionError):
        apply_update(Order("d.1", "d", "BTC", Side.BUY, 1, OrderType.LIMIT, status=OrderStatus.ACK),
                     OrderStatus.REJECTED, 0, 0, 1)     # the venue can't reject what it already accepted


def test_old_state_files_still_load():
    o = Order.from_dict({**Order("e.1", "e", "BTC", Side.SELL, 1, OrderType.LIMIT).to_dict(), "status": "PARTIAL"})
    assert o.status is OrderStatus.PARTIAL_FILL


# ---------------------------------------------------------------- three clocks
def test_book_carries_exchange_and_receive_time():
    b = Book("BTC", 1_000, 99, 101, rt=1_250)
    assert (b.exchange_ts, b.local_recv_ts) == (1_000, 1_250)
    assert Book("BTC", 1_000, 99, 101).local_recv_ts == 1_000       # backtests: received when it happened


# ---------------------------------------------------------------- settings schema
def test_settings_are_strict():
    c = config_mod.load({"ENGINE_RISK_MAX_NET": "1.2", "ENGINE_EQUITY": "500", "ENGINE_DAILY_DD": "0.02"})
    assert c.risk.max_net == 1.2 and c.equity == 500 and c.risk.daily_dd_kill == 0.02
    bad = [{"ENGINE_RISK_MAX_NETT": "1"},                   # typo
           {"ENGINE_EQUITY": "lots"},                       # not a number
           {"ENGINE_RISK_DAILY_DD_KILL": "0.5"},            # out of range
           {"ENGINE_MODE": "live"},                         # no live adapter
           {"ENGINE_STRATEGY_ALLOW_SHORT": "maybe"},        # not a bool
           {"ENGINE_RISK_MAX_DD_KILL": "0.02"},             # max DD below the daily limit
           {"ENGINE_MARKETS": "BTC,DOGE"},                  # unknown market
           {"ENGINE_TELEGRAM_TOKEN": "x"}]                  # secrets don't come in through ENGINE_*
    for env in bad:
        with pytest.raises(config_mod.ConfigError):
            config_mod.load(env)


def test_all_problems_reported_at_once():
    with pytest.raises(config_mod.ConfigError) as e:
        config_mod.load({"ENGINE_EQUITY": "-5", "ENGINE_RISK_KELLY_FRACTION": "0.9"})
    assert "equity" in str(e.value) and "kelly_fraction" in str(e.value)

import pytest

from helpers import T0, book, cfg, inst, make_bars
from engine.core.clock import SimClock
from engine.core.events import Alert, EquityMark, Fill, Flatten, OrderIntent, OrderType, Side
from engine.system import System

DAY = 86_400_000


def build(**risk):
    c = cfg(**risk)
    clock = SimClock(T0)
    instruments = {"BTC": inst("BTC", "crypto-major"), "ETH": inst("ETH", "crypto-major"),
                   "SOL": inst("SOL", "crypto-alt")}
    s = System(c, clock.now, instruments, list(instruments), raise_errors=True, alert_send=lambda t: None)
    for sym, px in (("BTC", 100.0), ("ETH", 50.0), ("SOL", 10.0)):
        s.bus.publish(book(sym, clock.now(), px))
    return s, clock


def intent(sym="BTC", side=Side.BUY, qty=1.0, reduce_only=False, iid=None):
    return OrderIntent(iid or f"i-{sym}-{side.value}-{qty}", sym, side, qty, OrderType.LIMIT, reduce_only=reduce_only)


def give_position(s, sym, qty, px):
    s.pf.apply_fill(Fill("x", sym, Side.of(qty), abs(qty), px, 0.0, "taker", 0, fill_id=f"seed-{sym}"))
    s.venue.pos[sym] = qty
    s.venue.avg[sym] = px


def test_ok_intent_passes():
    s, _ = build()
    d = s.risk.check(intent(qty=5))
    assert d.approved and d.qty == 5


def test_daily_drawdown_kill_switch_flattens_and_blocks():
    s, clock = build(daily_dd_kill=0.03)
    flats, alerts = [], []
    s.bus.subscribe(Flatten, flats.append)
    s.bus.subscribe(Alert, alerts.append)
    s.bus.publish(EquityMark(T0, 10_000))
    s.bus.publish(EquityMark(T0 + 1000, 9_800))           # -2%: fine
    assert s.risk.state["kill"] is None
    s.bus.publish(EquityMark(T0 + 2000, 9_690))           # -3.1%: trip
    assert s.risk.state["kill"] == "daily" and flats and any(a.level == "critical" for a in alerts)
    assert not s.risk.check(intent(qty=1)).approved
    give_position(s, "BTC", 2.0, 100.0)
    assert s.risk.check(intent(side=Side.SELL, qty=1, reduce_only=True)).approved     # getting out is allowed
    # next day: cleared automatically
    day_end = ((T0 // DAY) + 1) * DAY
    clock.set(day_end + 1)
    s.bus.publish(book("BTC", clock.now(), 100.0))
    s.bus.publish(EquityMark(day_end + 1, 9_690))
    assert s.risk.state["kill"] is None
    assert s.risk.check(intent(qty=1, iid="later")).approved


def test_max_drawdown_needs_manual_reset():
    s, clock = build(daily_dd_kill=0.5, max_dd_kill=0.10)
    s.bus.publish(EquityMark(T0, 10_000))
    s.bus.publish(EquityMark(T0 + DAY, 9_500))
    s.bus.publish(EquityMark(T0 + 2 * DAY, 8_900))        # -11% from peak
    assert s.risk.state["kill"] == "max_dd"
    s.bus.publish(EquityMark(T0 + 5 * DAY, 8_900))        # days pass: still on
    assert s.risk.state["kill"] == "max_dd"
    s.risk.reset_kill()
    assert s.risk.state["kill"] is None


def test_stale_data_blocks_new_risk():
    s, clock = build(stale_after_s=60)
    clock.set(T0 + 61_000)
    d = s.risk.check(intent(qty=1))
    assert not d.approved and "stale" in d.reasons[0]


def test_wide_spread_and_thin_book_rejected():
    s, clock = build(max_spread_bps=10)
    s.bus.publish(book("BTC", clock.now(), 100.0, spread_bps=25))
    d = s.risk.check(intent(qty=1))
    assert not d.approved and "spread" in d.reasons[0]
    s.bus.publish(book("BTC", clock.now(), 100.0, spread_bps=2, depth=200))   # 200$ resting, order 100$
    d = s.risk.check(intent(qty=1))
    assert not d.approved and "thin book" in d.reasons[0]


def test_asset_sector_gross_caps_shrink_orders():
    s, _ = build(max_asset_frac=0.5, max_sector_frac=10, max_gross=10, max_corr_cluster=10)
    d = s.risk.check(intent(qty=100))                      # 10k$ wanted, cap 5k$
    assert d.approved and float(d.qty) == pytest.approx(50, rel=1e-3)
    s2, _ = build(max_asset_frac=10, max_sector_frac=0.6, max_gross=10, max_corr_cluster=10)
    give_position(s2, "ETH", 80, 50.0)                     # 4k$ already in the sector
    d = s2.risk.check(intent(qty=100))
    assert d.approved and float(d.qty) == pytest.approx(20, rel=1e-2)    # 6k$ cap - 4k$ = 2k$
    s3, _ = build(max_asset_frac=10, max_sector_frac=10, max_gross=0.3, max_corr_cluster=10)
    d = s3.risk.check(intent(qty=100))
    assert d.approved and float(d.qty) == pytest.approx(30, rel=1e-2)


def test_correlated_stacking_is_limited():
    s, _ = build(max_asset_frac=10, max_sector_frac=10, max_gross=10, max_corr_cluster=0.5, corr_threshold=0.7)
    a = make_bars("BTC", 200, seed=3, start=T0 - 200 * 14_400_000)
    for b in a:                                            # ETH moves exactly like BTC
        s.view._bars[("BTC", "4h")].append(b)
        s.view._bars[("ETH", "4h")].append(type(b)(**{**b.__dict__, "symbol": "ETH"}))
    give_position(s, "ETH", 80, 50.0)                      # 4k$ long ETH
    d = s.risk.check(intent("BTC", qty=100))               # wants 10k$ long BTC
    assert d.approved and d.qty * 100 <= 1_000 + 1e-6      # only 5k$ cluster - 4k$ = 1k$ left
    d = s.risk.check(intent("BTC", side=Side.SELL, qty=10, iid="short"))   # the other way is not stacking
    assert d.approved and d.qty == 10


def test_reduce_only_cannot_increase():
    s, _ = build()
    give_position(s, "BTC", 1.0, 100.0)
    d = s.risk.check(intent(side=Side.BUY, qty=1, reduce_only=True))
    assert not d.approved


def test_order_rate_limit():
    s, _ = build(max_orders_per_min=3)
    ok = [s.risk.check(intent(qty=1, iid=f"r{i}")).approved for i in range(5)]
    assert ok == [True, True, True, False, False]


def test_fixed_dollars_per_coin():
    import pytest as _pt
    from engine.config import ConfigError, load, parse_budgets
    from engine.core.events import Signal
    c = load({"ENGINE_RISK_SIZING": "fixed_usd", "ENGINE_RISK_COIN_BUDGET_USD": "100",
              "ENGINE_RISK_COIN_BUDGETS": "ZEC:50"})
    assert parse_budgets(c.risk.coin_budgets) == {"ZEC": 50.0}
    for bad in ({"ENGINE_RISK_SIZING": "martingale"}, {"ENGINE_RISK_COIN_BUDGETS": "DOGE:100"},
                {"ENGINE_RISK_COIN_BUDGETS": "BTC:-5"}, {"ENGINE_RISK_COIN_BUDGETS": "BTC=5"}):
        with _pt.raises(ConfigError):
            load(bad)
    s, clock = build()
    s.cfg.risk.sizing, s.cfg.risk.coin_budget_usd, s.cfg.risk.coin_budgets = "fixed_usd", 100.0, "ETH:50"
    eq = s.pf.equity()
    for sym, d in (("BTC", 1), ("ETH", -1)):
        s.portfolio.signals[sym] = Signal(sym, T0, "trend", d, 0.3, 0.4, 3_600_000, 25.0, "TRENDING")
    w = s.portfolio.target_weights()
    assert w["BTC"] * eq == _pt.approx(100.0) and w["ETH"] * eq == _pt.approx(-50.0)   # strength doesn't scale it
    s.portfolio.signals["BTC"] = Signal("BTC", T0, "trend", 0, 0.0, 0.0, 3_600_000, 0.0, "MEAN_REVERTING")
    assert s.portfolio.target_weights()["BTC"] == 0.0

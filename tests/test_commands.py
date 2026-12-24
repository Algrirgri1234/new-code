"""Telegram command center: owner-only, confirmation before closing everything, pause switches that survive a
restart, and the paper engine actually closing positions and refusing new ones."""
import json

import pytest

from test_app import FakeREST, NOW, STEP, engine_cfg, run_until  # noqa: F401  (fixture reused)
import engine.app as app
from engine.core.events import Book, OrderIntent, OrderType, Side
from engine.obs.control import Control
from engine.obs.telegram_bot import CommandCenter, Poller, TelegramClient, performance_text

OWNER = "555"


class FakeTG:
    def __init__(self, updates=None):
        self.updates, self.calls = list(updates or []), []

    def __call__(self, method, payload, timeout):
        self.calls.append((method, payload))
        if method == "getUpdates":
            out = [u for u in self.updates if u["update_id"] >= payload["offset"]]
            return {"ok": True, "result": out}
        return {"ok": True, "result": {"message_id": 1}}


def msg(uid, chat, text):
    return {"update_id": uid, "message": {"chat": {"id": int(chat)}, "text": text}}


def press(uid, chat, data, user=None):
    return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "data": data, "from": {"id": int(user or chat)},
                                                 "message": {"message_id": 9, "chat": {"id": int(chat)}}}}


def test_only_the_owner_can_command(tmp_path):
    import queue
    tg = FakeTG([msg(1, OWNER, "/menu"), msg(2, "999", "/menu"), press(3, "999", "panic"),
                 press(4, OWNER, "panic", user="999"), press(5, OWNER, "report")])
    q = queue.Queue()
    p = Poller(TelegramClient("t", post=tg), OWNER, q, str(tmp_path / "off"))
    assert p.poll_once(0) == 5
    got = [q.get_nowait() for _ in range(q.qsize())]
    assert [g["kind"] for g in got] == ["text", "button"] and got[1]["data"] == "report"
    assert p.ignored == 3                                   # stranger's message, button, and a forged user id
    p2 = Poller(TelegramClient("t", post=tg), OWNER, queue.Queue(), str(tmp_path / "off"))
    assert p2.offset == 6 and p2.poll_once(0) == 0          # an old press never runs twice after a restart


def test_panic_needs_confirmation_within_two_minutes(tmp_path):
    tg = FakeTG()
    ctl = Control(str(tmp_path / "control.json"))
    fired = []
    cc = CommandCenter(TelegramClient("t", post=tg), OWNER, ctl,
                       {"panic": lambda: fired.append(1) or {"orders": 2, "positions": 1}, "report": lambda: "r",
                        "status": lambda: "s", "has_market": lambda m: m == "futures"})
    assert cc.handle({"kind": "button", "data": "panic_yes", "callback_id": "x", "message_id": 9}, 0) == "panic_expired"
    assert cc.handle({"kind": "button", "data": "panic", "callback_id": "x", "message_id": 9}, 1_000) == "panic_asked"
    assert not fired and not ctl.paused("futures")
    assert cc.handle({"kind": "button", "data": "panic_yes", "callback_id": "y", "message_id": 9}, 200_000) == "panic_expired"
    cc.handle({"kind": "button", "data": "panic", "callback_id": "x", "message_id": 9}, 300_000)
    assert cc.handle({"kind": "button", "data": "panic_yes", "callback_id": "z", "message_id": 9}, 310_000) == "panic_done"
    assert fired == [1] and ctl.paused("futures") and ctl.paused("spot")
    assert Control(str(tmp_path / "control.json")).paused("futures")        # survives a restart
    assert cc.handle({"kind": "button", "data": "pause_futures", "callback_id": "a", "message_id": 9}, 0) == "futures_resumed"
    assert not ctl.paused("futures")
    assert any(m == "answerCallbackQuery" for m, _ in tg.calls)


def test_unreadable_switch_file_pauses_everything(tmp_path):
    p = tmp_path / "control.json"
    p.write_text("{broken")
    c = Control(str(p))
    assert c.paused("futures") and c.paused("spot")


def test_performance_report_text():
    day = 86_400_000
    closed = [[day + 1, "BTC", "12.5"], [day + 2, "ETH", "-4"], [5, "BTC", "-1"]]
    txt = performance_text(closed, [[0, 1000], [1, 1020], [2, 1005]], 1007.5, 1000, {"SOL": {"upnl": 3.0}},
                           {"العقود الآجلة (تجريبي)": 1007.5}, day + 10)
    assert "اليوم: 2 صفقة مقفلة · نسبة الربح 50%" in txt and "من البداية: 3 صفقة" in txt
    assert "BTC: +11.50$" in txt and "SOL: +3.00$" in txt and "أكبر هبوط 1.47%" in txt


def test_panic_closes_positions_and_pause_blocks_new_ones(engine_cfg, monkeypatch):
    rest = FakeREST({"BTC": "BTC", "ETH": "ETH"})
    NOW[0] = rest.bars["BTC"][380].t + STEP + 1000
    monkeypatch.setattr(app, "HyperliquidREST", lambda coins, *a, **k: rest)
    monkeypatch.setattr(app.LiveClock, "now", lambda self: NOW[0])
    eng = app.PaperEngine(engine_cfg)
    eng.recover()
    eng.warm_up()
    eng.sys.oms.reconcile()
    run_until(eng, rest, 410)
    assert any(p.qty != 0 for p in eng.sys.pf.positions.values()), "the trend strategy should hold something"
    res = eng._panic()
    for m in ("futures", "spot"):
        eng.control.set(m, True, "test")
    assert res["positions"] >= 1
    for _ in range(3):                                         # let the closing orders reach the paper exchange
        NOW[0] += 2_000
        eng.clock.now = lambda: NOW[0]
        for n in rest.coins:
            px = rest.bars[n][410].o                           # same quote the closing orders were priced on
            eng.sys.bus.publish(Book(n, NOW[0], px * 0.9999, px * 1.0001, 1, 1, 1e7, 1e7))
        eng.tick()
    assert all(p.qty == 0 for p in eng.sys.pf.positions.values())
    d = eng.sys.risk.check(OrderIntent("new", "BTC", Side.BUY, 0.01, OrderType.LIMIT))
    assert not d.approved and "paused by the owner" in d.reasons[0]
    assert "رأس المال" in eng._status_text() and "⏸️ موقف" in eng._status_text()
    assert "تقرير الأداء" in eng._report()


def test_closing_retries_when_the_market_runs_away(engine_cfg, monkeypatch):
    rest = FakeREST({"BTC": "BTC", "ETH": "ETH"})
    NOW[0] = rest.bars["BTC"][380].t + STEP + 1000
    monkeypatch.setattr(app, "HyperliquidREST", lambda coins, *a, **k: rest)
    monkeypatch.setattr(app.LiveClock, "now", lambda self: NOW[0])
    eng = app.PaperEngine(engine_cfg)
    eng.recover()
    eng.warm_up()
    eng.sys.oms.reconcile()
    run_until(eng, rest, 410)
    assert any(p.qty != 0 for p in eng.sys.pf.positions.values())
    eng._panic()
    for m in ("futures", "spot"):
        eng.control.set(m, True, "test")
    jump = {n: rest.bars[n][410].o * 0.97 for n in rest.coins}      # price gaps 3% away: first IOC expires
    for _ in range(12):
        NOW[0] += 2_000
        for n in rest.coins:
            eng.sys.bus.publish(Book(n, NOW[0], jump[n] * 0.9999, jump[n] * 1.0001, 1, 1, 1e7, 1e7))
        eng.tick()
    assert all(p.qty == 0 for p in eng.sys.pf.positions.values())   # retried at the new price until flat
    assert eng.flatten_tries >= 2 and eng.flatten_pending == ""

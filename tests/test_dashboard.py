"""Dashboard: secret-link login, read-only API, history parsing, live snapshot."""
import http.client
import http.server
import json
import os
import stat
import threading

import pytest

from helpers import T0, book, cfg, inst
from engine.core.clock import SimClock
from engine.core.events import Fill, Side
from engine.dashboard.server import URL_RE, History, load_token, make_handler, session_value
from engine.obs.live import LiveWriter, snapshot
from engine.system import System


def demo_dir(d):
    os.makedirs(os.path.join(d, "audit"), exist_ok=True)
    json.dump({"t": T0, "mode": "paper", "start_equity": 1000, "equity": 1012.5, "cash": 1000, "fees": 0.4,
               "funding": 0, "gross": 500, "net": 500, "positions": [], "orders": [], "markets": [],
               "connected": True, "kill": None, "safe_mode": "", "halt": None, "tf": "4h",
               "next_decision_t": T0 + 3_600_000, "daily_limit": 0.03}, open(os.path.join(d, "live.json"), "w"))
    json.dump({"t": T0}, open(os.path.join(d, "engine_heartbeat.json"), "w"))
    with open(os.path.join(d, "equity.jsonl"), "w") as f:
        for i in range(2000):
            f.write(json.dumps([T0 + i * 60_000, 1000 + i * 0.01]) + "\n")
    lines = [
        {"kind": "signal", "t": T0, "e": {"symbol": "BTC", "t": T0, "direction": "FLAT", "regime": "MEAN_REVERTING"}},
        {"kind": "signal", "t": T0 + 1, "e": {"symbol": "BTC", "t": T0 + 1, "direction": "LONG", "regime": "TRENDING",
                                            "confidence": 0.7, "reason": "long: trend"}},
        {"kind": "signal", "t": T0 + 2, "e": {"symbol": "BTC", "t": T0 + 2, "direction": "LONG", "component": True}},
        {"kind": "execution", "t": T0 + 3, "e": {"t": T0 + 3, "symbol": "BTC", "side": "buy", "filled": "0.01",
                                               "avg_px": "97000", "shortfall_bps": 1.5, "fees_bps": 4.5, "algo": "passive",
                                               "fill_ratio": 1.0}},
        {"kind": "execution", "t": T0 + 4, "e": {"t": T0 + 4, "symbol": "ETH", "side": "buy", "filled": "0",
                                               "avg_px": "0", "shortfall_bps": 0, "fees_bps": 0}},
    ]
    with open(os.path.join(d, "audit", "audit-2025-11-14.jsonl"), "w") as f:
        for r in lines:
            f.write(json.dumps(r) + "\n")


@pytest.fixture
def server(tmp_path):
    d = str(tmp_path)
    demo_dir(d)
    token = load_token(d)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(d, token))
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv.server_address[1], token, d
    srv.shutdown()


def req(port, method, path, body=None, cookie=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Content-Type": "application/json"}
    if cookie:
        h["Cookie"] = cookie
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    data = r.read()
    return r, data


def test_secret_is_strong_private_and_stable(tmp_path):
    t = load_token(str(tmp_path))
    assert len(t) >= 32 and load_token(str(tmp_path)) == t
    assert stat.S_IMODE(os.stat(tmp_path / "dashboard_token").st_mode) == 0o600
    assert session_value(t) != t and len(session_value(t)) == 64


def test_nothing_without_the_secret(server):
    port, token, _ = server
    r, body = req(port, "GET", "/")
    assert r.status == 200 and "تلقرام".encode() in body            # login page, no data
    assert req(port, "GET", "/api/live")[0].status == 401
    assert req(port, "GET", "/api/history")[0].status == 401
    assert req(port, "GET", "/static/app.js")[0].status == 401
    assert "script-src 'self'" in r.getheader("Content-Security-Policy")
    assert r.getheader("X-Frame-Options") == "DENY" and r.getheader("Cache-Control") == "no-store"


def test_login_sets_a_strict_cookie_and_wrong_guesses_get_blocked(server):
    port, token, _ = server
    r, _ = req(port, "POST", "/login", {"k": token})
    c = r.getheader("Set-Cookie")
    assert r.status == 204 and "HttpOnly" in c and "Secure" in c and "SameSite=Strict" in c
    cookie = c.split(";")[0]
    r, body = req(port, "GET", "/api/live", cookie=cookie)
    assert r.status == 200 and json.loads(body)["live"]["equity"] == 1012.5
    assert req(port, "GET", "/", cookie=cookie)[1].count(b"app.js") == 1
    assert req(port, "POST", "/api/live", {}, cookie=cookie)[0].status == 404     # read-only: no other POST
    for _ in range(5):
        assert req(port, "POST", "/login", {"k": "wrong"})[0].status == 403
    assert req(port, "POST", "/login", {"k": token})[0].status == 429           # blocked even with the right one


def test_history_parsing(server):
    port, token, d = server
    h = History(d).get(days=100_000)
    assert len(h["equity"]) == 600 and h["equity"][-1][1] == pytest.approx(1000 + 1999 * 0.01)
    assert [t["symbol"] for t in h["trades"]] == ["BTC"]                       # unfilled ones left out
    assert len(h["decisions"]) == 1 and h["decisions"][0]["view"] == "LONG"   # change only, components ignored


def test_live_snapshot_from_the_engine(tmp_path):
    c = cfg()
    clock = SimClock(T0)
    s = System(c, clock.now, {"BTC": inst("BTC")}, ["BTC"], raise_errors=True, alert_send=lambda t: None)
    s.bus.publish(book("BTC", T0, 100.0))
    s.pf.apply_fill(Fill("x", "BTC", Side.BUY, 2, 99, 0, "taker", T0))
    snap = snapshot(s, c, T0, True, None)
    assert snap["positions"][0]["qty"] == 2 and snap["positions"][0]["upnl"] == pytest.approx(2.0)
    assert snap["markets"][0]["symbol"] == "BTC" and snap["next_decision_t"] > T0
    w = LiveWriter(str(tmp_path))
    assert w.maybe_write(s, c, T0, True, None) and not w.maybe_write(s, c, T0 + 1000, True, None)
    json.load(open(tmp_path / "live.json"))
    w.equity(T0, 1001.5)
    assert open(tmp_path / "equity.jsonl").read().strip() == f"[{T0}, 1001.5]"


def test_tunnel_address_pattern():
    line = "2026-12-24T00:30:00Z INF |  https://quiet-river-1234.trycloudflare.com                           |"
    assert URL_RE.search(line).group(0) == "https://quiet-river-1234.trycloudflare.com"
    assert URL_RE.search("https://evil.com/?x=trycloudflare.com") is None

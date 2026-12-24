"""Live dashboard: a read-only web page over the engine's own state files.

Security model
- The server listens on 127.0.0.1 only. Nothing on the server is opened to the internet.
- A Cloudflare quick tunnel (cloudflared, outbound connection) gives the page an https://....trycloudflare.com
  address with a valid certificate. The address changes if the tunnel restarts; every new address is sent to
  the owner's Telegram.
- Access needs a 192-bit secret. The link sent to Telegram carries it after "#", which browsers never send to any
  server (so it can't end up in a log or a Referer header); the page's script posts it once to /login and gets an
  HttpOnly, Secure, SameSite=Strict cookie. `bash engine.sh dashboard-newkey` replaces the secret and logs
  everyone out.
- Read-only: the dashboard reads live.json, equity.jsonl, the audit log and heartbeat files. It has no code path
  that writes to the engine, sends an order or changes a setting.
- Strict Content-Security-Policy (scripts only from this server), no inline scripts, values rendered as text.
"""
from __future__ import annotations

import glob
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import defaultdict
from typing import Callable, Dict, List, Optional

log = logging.getLogger("engine.dashboard")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
COOKIE = "s"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


# ---------------------------------------------------------------- secrets
def load_token(data_dir: str) -> str:
    p = os.path.join(data_dir, "dashboard_token")
    if os.path.exists(p):
        with open(p) as f:
            t = f.read().strip()
        if len(t) >= 32:
            return t
    t = secrets.token_urlsafe(24)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(t)
    return t


def session_value(token: str) -> str:
    return hmac.new(token.encode(), b"dashboard-session-v1", hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- data
def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _age_s(path: str, now_ms: int, key: str = "t") -> Optional[float]:
    d = _read_json(path)
    if not d:
        return None
    t = d.get(key) or d.get("rt")
    return None if not t else max(0.0, (now_ms - t) / 1000)


def live_payload(data_dir: str, now_ms: Optional[int] = None) -> dict:
    now_ms = now_ms or int(time.time() * 1000)
    live = _read_json(os.path.join(data_dir, "live.json")) or {}
    halt = _read_json(os.path.join(data_dir, "HALT"))
    md = os.path.join(data_dir, "md", "heartbeat.json")
    md_age = None
    if os.path.exists(md):
        md_age = max(0.0, time.time() - os.path.getmtime(md))
    return {"live": live, "now": now_ms,
            "engine_age_s": _age_s(os.path.join(data_dir, "engine_heartbeat.json"), now_ms),
            "live_age_s": (now_ms - live["t"]) / 1000 if live.get("t") else None,
            "recorder_age_s": md_age,
            "halt": {"kind": halt.get("kind"), "reason": halt.get("reason"), "until": halt.get("until")} if halt else None}


def _downsample(points: List[list], n: int = 600) -> List[list]:
    if len(points) <= n:
        return points
    step = len(points) / n
    out = [points[int(i * step)] for i in range(n)]
    out[-1] = points[-1]
    return out


class History:
    """Equity curve, trades and decision changes, re-read only when the files change."""

    def __init__(self, data_dir: str):
        self.dir = data_dir
        self._key, self._cache = None, None

    def _files(self) -> List[str]:
        return sorted(glob.glob(os.path.join(self.dir, "audit", "audit-*.jsonl")))[-14:]

    def get(self, days: int = 30) -> dict:
        files = self._files()
        eq_path = os.path.join(self.dir, "equity.jsonl")
        key = tuple((p, os.path.getmtime(p)) for p in files + ([eq_path] if os.path.exists(eq_path) else []))
        if key == self._key and self._cache is not None:
            return self._cache
        since = int(time.time() * 1000) - days * 86_400_000
        eq: List[list] = []
        if os.path.exists(eq_path):
            with open(eq_path) as f:
                for line in f:
                    try:
                        t, e = json.loads(line)
                    except ValueError:
                        continue
                    if t >= since:
                        eq.append([t, e])
        trades, decisions, last_view = [], [], {}
        for p in files:
            with open(p) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    k, d = r.get("kind"), r.get("e") or {}
                    if k == "execution" and float(d.get("filled", 0) or 0) > 0:
                        trades.append({"t": d["t"], "symbol": d["symbol"], "side": d["side"], "qty": float(d["filled"]),
                                       "px": float(d["avg_px"]), "slip_bps": d.get("shortfall_bps", 0.0),
                                       "fees_bps": d.get("fees_bps", 0.0), "algo": d.get("algo", ""),
                                       "fill_ratio": d.get("fill_ratio", 1.0)})
                    elif k == "signal" and not d.get("component"):
                        sym, view = d.get("symbol"), d.get("direction")
                        if sym and last_view.get(sym) not in (None, view):
                            decisions.append({"t": d.get("t"), "symbol": sym, "view": view, "regime": d.get("regime"),
                                              "confidence": d.get("confidence"), "reason": d.get("reason", "")})
                        last_view[sym] = view
        self._key = key
        self._cache = {"equity": _downsample(eq), "trades": trades[-100:][::-1], "decisions": decisions[-60:][::-1]}
        return self._cache


# ---------------------------------------------------------------- web
class Failures:
    """Slow down guessing: after 5 wrong secrets from one address, refuse it for 15 minutes."""

    def __init__(self):
        self.n: Dict[str, List[float]] = defaultdict(list)

    def blocked(self, ip: str) -> bool:
        now = time.time()
        self.n[ip] = [t for t in self.n[ip] if now - t < 900]
        return len(self.n[ip]) >= 5

    def add(self, ip: str) -> None:
        self.n[ip].append(time.time())


def make_handler(data_dir: str, token: str):
    session = session_value(token)
    hist = History(data_dir)
    fails = Failures()
    files = {"/static/app.js": ("app.js", "application/javascript", True),
             "/static/login.js": ("login.js", "application/javascript", False),
             "/static/style.css": ("style.css", "text/css", False)}

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "dashboard"
        sys_version = ""

        def log_message(self, fmt, *args):          # never log paths or headers (no secrets in logs)
            pass

        def _ip(self) -> str:
            return self.headers.get("CF-Connecting-IP") or self.client_address[0]

        def _authed(self) -> bool:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE and hmac.compare_digest(v, session):
                    return True
            return False

        def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Strict-Transport-Security", "max-age=31536000")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json; charset=utf-8")

        def _static(self, name: str, ctype: str) -> None:
            with open(os.path.join(STATIC, name), "rb") as f:
                self._send(200, f.read(), f"{ctype}; charset=utf-8")

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                return self._static("index.html" if self._authed() else "login.html", "text/html")
            if path in files:
                name, ctype, need = files[path]
                if need and not self._authed():
                    return self._send(401, b"", "text/plain")
                return self._static(name, ctype)
            if path == "/favicon.ico":
                return self._send(204, b"", "text/plain")
            if not self._authed():
                return self._json({"error": "login"}, 401)
            if path == "/api/live":
                return self._json(live_payload(data_dir))
            if path == "/api/history":
                return self._json(hist.get())
            return self._send(404, b"", "text/plain")

        def do_POST(self):
            if self.path != "/login":
                return self._send(404, b"", "text/plain")
            ip = self._ip()
            if fails.blocked(ip):
                return self._json({"error": "too many tries"}, 429)
            try:
                n = min(int(self.headers.get("Content-Length", "0")), 512)
                k = str(json.loads(self.rfile.read(n) or b"{}").get("k", ""))
            except (ValueError, AttributeError):
                k = ""
            if k and hmac.compare_digest(k, token):
                cookie = f"{COOKIE}={session}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=2592000"
                return self._send(204, b"", "text/plain", {"Set-Cookie": cookie})
            fails.add(ip)
            time.sleep(1)
            return self._json({"error": "wrong link"}, 403)

    return H


# ---------------------------------------------------------------- tunnel
def send_telegram(token: str, chat: str, text: str) -> bool:
    if not token or not chat:
        return False
    try:
        import requests
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text, "disable_web_page_preview": True}, timeout=15)
        return r.ok
    except Exception as e:
        log.warning("telegram failed: %s", type(e).__name__)
        return False


def link_message(url: str, secret: str) -> str:
    return (f"🔗 لوحة البوت المباشرة (تداول تجريبي):\n{url}/#k={secret}\n\n"
            f"الرابط خاص فيك، لا ترسله لأحد. افتحه مرة من جوالك ويتذكرك 30 يوم.\n"
            f"إذا تغيّر الرابط يوصلك الجديد هنا تلقائيًا.")


class Tunnel(threading.Thread):
    """Runs cloudflared and reports each new public address. Restarts it with backoff if it dies."""

    def __init__(self, binary: str, port: int, on_url: Callable[[str], None]):
        super().__init__(daemon=True)
        self.binary, self.port, self.on_url = binary, port, on_url
        self.url: Optional[str] = None

    def run(self) -> None:
        backoff = 5
        while True:
            started = time.time()
            try:
                p = subprocess.Popen([self.binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                for line in p.stderr:
                    m = URL_RE.search(line)
                    if m and m.group(0) != self.url:
                        self.url = m.group(0)
                        self.on_url(self.url)
                p.wait()
            except OSError as e:
                log.error("cloudflared failed to start: %s", e)
            if time.time() - started > 600:
                backoff = 5
            time.sleep(backoff)
            backoff = min(300, backoff * 2)


# ---------------------------------------------------------------- main
def _settings():
    from .. import config as config_mod
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError:
        cfg = config_mod.EngineCfg()
        cfg.telegram_token, cfg.telegram_chat = os.getenv("TELEGRAM_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
    return cfg


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s")
    cfg = _settings()
    d = cfg.data_dir
    os.makedirs(d, exist_ok=True)
    secret = load_token(d)
    url_file = os.path.join(d, "dashboard_url")
    if len(sys.argv) > 1 and sys.argv[1] == "resend":
        url = open(url_file).read().strip() if os.path.exists(url_file) else ""
        ok = url and send_telegram(cfg.telegram_token, cfg.telegram_chat, link_message(url, secret))
        print("link sent to Telegram" if ok else "no link yet (is the dashboard running?)")
        return
    port = int(os.getenv("DASH_PORT", "8088"))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), make_handler(d, secret))
    binary = os.path.join(os.path.dirname(d), "bin", "cloudflared")

    def on_url(url: str) -> None:
        with open(url_file, "w") as f:
            f.write(url)
        sent = send_telegram(cfg.telegram_token, cfg.telegram_chat, link_message(url, secret))
        log.info("public address ready: %s (link %s)", url, "sent to Telegram" if sent else "NOT sent")

    if os.path.exists(binary):
        Tunnel(binary, port, on_url).start()
    else:
        log.warning("cloudflared not installed: dashboard only on 127.0.0.1:%d", port)
    log.info("dashboard on 127.0.0.1:%d (read-only)", port)
    srv.serve_forever()


if __name__ == "__main__":
    main()

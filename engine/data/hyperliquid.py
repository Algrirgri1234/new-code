"""Hyperliquid market data: REST (history, book, contexts) and a self-healing WebSocket."""
from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
from typing import Dict, Iterable, List, Optional

import requests

from ..core.events import Bar, Book, TF_MS, Trade
from ..core.instruments import Instrument

log = logging.getLogger("engine.data.hl")
INFO_URL = "https://api.hyperliquid.xyz/info"
WS_URL = "wss://api.hyperliquid.xyz/ws"


def book_from_levels(symbol: str, t: int, levels, depth_bps: float = 10.0, source: str = "hyperliquid",
                     rt: int = 0, keep: int = 5) -> Optional[Book]:
    """levels = [bids, asks], each a list of {"px": str, "sz": str} best first."""
    try:
        bids, asks = levels[0], levels[1]
        if not bids or not asks:
            return None
        bid, ask = float(bids[0]["px"]), float(asks[0]["px"])
        mid = (bid + ask) / 2
        lo, hi = mid * (1 - depth_bps / 1e4), mid * (1 + depth_bps / 1e4)
        bdep = sum(float(x["px"]) * float(x["sz"]) for x in bids if float(x["px"]) >= lo)
        adep = sum(float(x["px"]) * float(x["sz"]) for x in asks if float(x["px"]) <= hi)
        return Book(symbol, t, bid, ask, float(bids[0]["sz"]), float(asks[0]["sz"]), bdep, adep, depth_bps, source,
                    rt=rt or t, bids=[(float(x["px"]), float(x["sz"])) for x in bids[:keep]],
                    asks=[(float(x["px"]), float(x["sz"])) for x in asks[:keep]])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


class HyperliquidREST:
    def __init__(self, coins: Dict[str, str], url: str = INFO_URL, timeout: float = 10.0):
        """coins: canonical name -> Hyperliquid coin (e.g. "NVDA" -> "xyz:NVDA")."""
        self.coins = coins
        self.by_coin = {v: k for k, v in coins.items()}
        self.url, self.timeout = url, timeout
        self.s = requests.Session()

    def _post(self, body):
        for attempt in range(4):
            try:
                r = self.s.post(self.url, json=body, timeout=self.timeout)
                if r.status_code == 429:
                    raise requests.HTTPError("rate limited")
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError) as e:
                if attempt == 3:
                    raise
                wait = 0.5 * 2 ** attempt + random.random() * 0.3
                log.warning("hyperliquid %s failed (%s), retry in %.1fs", body.get("type"), e, wait)
                time.sleep(wait)

    def _dexes(self) -> List[str]:
        needed = sorted({c.split(":")[0] for c in self.coins.values() if ":" in c})
        return [""] + needed

    def meta(self) -> Dict[str, dict]:
        """coin -> {szDecimals, maxLeverage, funding (hourly), mark}"""
        out = {}
        for dex in self._dexes():
            body = {"type": "metaAndAssetCtxs"}
            if dex:
                body["dex"] = dex
            try:
                meta, ctxs = self._post(body)
            except Exception as e:
                if not dex:
                    raise
                log.warning("dex %s unavailable: %s", dex, e)
                continue
            for a, c in zip(meta["universe"], ctxs):
                name = a["name"] if (":" in a["name"] or not dex) else f"{dex}:{a['name']}"
                if a.get("isDelisted"):
                    continue
                out[name] = {"szDecimals": int(a.get("szDecimals", 0)), "maxLeverage": float(a.get("maxLeverage", 1)),
                             "funding": float(c.get("funding") or 0.0),
                             "mark": float(c.get("markPx") or c.get("oraclePx") or 0.0)}
        return out

    def instruments(self, sectors: Dict[str, str]) -> Dict[str, Instrument]:
        meta = self.meta()
        out = {}
        for name, coin in self.coins.items():
            m = meta.get(coin)
            if not m:
                log.warning("%s (%s) not listed on Hyperliquid, skipped", name, coin)
                continue
            out[name] = Instrument(symbol=name, sz_decimals=m["szDecimals"], lot_size=10.0 ** -m["szDecimals"],
                                   min_notional=10.0, max_leverage=m["maxLeverage"], sector=sectors.get(name, "other"),
                                   venue_rule="hyperliquid")
        return out

    def candles(self, name: str, tf: str, start: int, end: int) -> List[Bar]:
        """Closed and open candles with open time in [start, end), oldest first. Hyperliquid keeps the last 5000."""
        coin, step = self.coins[name], TF_MS[tf]
        out: Dict[int, Bar] = {}
        since = start
        while since < end:
            rows = self._post({"type": "candleSnapshot",
                               "req": {"coin": coin, "interval": tf, "startTime": since, "endTime": end}}) or []
            if not rows:
                break
            for r in rows:
                t = int(r["t"])
                if start <= t < end:
                    out[t] = Bar(name, tf, t, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]),
                                 float(r["v"]), closed=t + step <= int(time.time() * 1000), source="hyperliquid")
            last = int(rows[-1]["t"])
            if last + step <= since or len(rows) < 2:
                break
            since = last + step
        return [out[t] for t in sorted(out)]

    def book(self, name: str, depth_bps: float = 10.0) -> Optional[Book]:
        d = self._post({"type": "l2Book", "coin": self.coins[name]})
        return book_from_levels(name, int(d.get("time") or time.time() * 1000), d.get("levels"), depth_bps)


class HyperliquidWS:
    """Background WebSocket: candles and order books for every coin, pushed into `out` as Bar/Book events.

    Reconnects with exponential backoff, re-subscribes, pings every 30 s (the server drops quiet sockets after
    60 s) and reports ("status", "connected"/"disconnected") so the engine can treat data as stale.
    """

    def __init__(self, coins: Dict[str, str], tf: str, out: "queue.Queue", depth_bps: float = 10.0,
                 url: str = WS_URL, book_every_ms: int = 1000, channels=("candle", "l2Book"), raw: bool = False):
        self.coins, self.tf, self.out, self.depth_bps, self.url = coins, tf, out, depth_bps, url
        self.channels, self.raw = tuple(channels), raw
        self.by_coin = {v: k for k, v in coins.items()}
        self.book_every_ms = book_every_ms
        self._last_book: Dict[str, int] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ws = None
        self.last_msg_ms = 0
        self.opened_ms = 0
        self.reconnects = 0

    def start(self):
        self._thread = threading.Thread(target=self._run, name="hl-ws", daemon=True)
        self._thread.start()

    def reconnect(self):
        """Drop the socket; the run loop reconnects (with backoff) and subscribes again: a fresh set of snapshots."""
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def stop(self):
        self._stop.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass

    def _subscriptions(self) -> Iterable[dict]:
        for coin in self.coins.values():
            if "candle" in self.channels:
                yield {"type": "candle", "coin": coin, "interval": self.tf}
            if "l2Book" in self.channels:
                yield {"type": "l2Book", "coin": coin}                   # 20 levels, throttled by the exchange
            if "l2BookFast" in self.channels:
                yield {"type": "l2Book", "coin": coin, "fast": True}     # 5 levels, more often
            if "bbo" in self.channels:
                yield {"type": "bbo", "coin": coin}                      # best bid/ask when it changes
            if "trades" in self.channels:
                yield {"type": "trades", "coin": coin}

    def _run(self):
        import websocket  # websocket-client
        backoff = 1.0
        while not self._stop.is_set():
            opened = threading.Event()

            def on_open(ws):
                opened.set()
                self.opened_ms = int(time.time() * 1000)
                for sub in self._subscriptions():
                    ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
                self.out.put(("status", "connected"))

            def on_message(ws, msg):
                self.last_msg_ms = int(time.time() * 1000)
                try:
                    self._handle(json.loads(msg))
                except Exception:
                    log.exception("bad websocket message")

            def on_error(ws, err):
                log.warning("websocket error: %s", err)

            self._ws = websocket.WebSocketApp(self.url, on_open=on_open, on_message=on_message, on_error=on_error)
            pinger = threading.Thread(target=self._ping_loop, args=(self._ws, opened), daemon=True)
            pinger.start()
            try:
                self._ws.run_forever(ping_interval=0)
            except Exception as e:
                log.warning("websocket crashed: %s", e)
            self.out.put(("status", "disconnected"))
            if self._stop.is_set():
                break
            if opened.is_set() and time.time() * 1000 - self.opened_ms > 60_000:
                backoff = 1.0                  # only a connection that held for a minute resets the backoff
            self.reconnects += 1
            wait = min(60.0, backoff) * (0.8 + 0.4 * random.random())
            log.info("websocket reconnect in %.1fs", wait)
            self._stop.wait(wait)
            backoff = min(60.0, backoff * 2)

    def _ping_loop(self, ws, opened):
        while not self._stop.is_set() and ws.keep_running:
            if opened.is_set():
                try:
                    ws.send(json.dumps({"method": "ping"}))
                except Exception:
                    return
            self._stop.wait(30)

    def _handle(self, m: dict):
        ch, data = m.get("channel"), m.get("data")
        if self.raw:                       # collector: every message as received, with our own receive time
            if ch in ("l2Book", "trades", "candle", "bbo"):
                self.out.put(("raw", ch, data, int(time.time() * 1000)))
            return
        if ch == "candle" and isinstance(data, dict):
            name = self.by_coin.get(data.get("s"))
            if name:
                self.out.put(("bar", Bar(name, data.get("i", self.tf), int(data["t"]), float(data["o"]), float(data["h"]),
                                         float(data["l"]), float(data["c"]), float(data["v"]), closed=False,
                                         source="hyperliquid-ws")))
        elif ch == "l2Book" and isinstance(data, dict):
            name = self.by_coin.get(data.get("coin"))
            if not name:
                return
            rt = int(time.time() * 1000)
            t = int(data.get("time") or rt)
            if t - self._last_book.get(name, 0) < self.book_every_ms:
                return
            self._last_book[name] = t
            b = book_from_levels(name, t, data.get("levels"), self.depth_bps, "hyperliquid-ws", rt=rt)
            if b:
                self.out.put(("book", b))
        elif ch == "trades" and isinstance(data, list):
            rt = int(time.time() * 1000)
            for x in data:
                name = self.by_coin.get(x.get("coin"))
                if name:
                    self.out.put(("trade", Trade(name, int(x["time"]), float(x["px"]), float(x["sz"]),
                                                 "buy" if x.get("side") == "B" else "sell", rt=rt,
                                                 tid=int(x.get("tid", 0)))))


def probe(seconds: float = 20.0, coins=("BTC", "ETH")) -> None:
    """Count raw websocket messages per channel and coin for a few seconds (diagnostics)."""
    import collections
    q: "queue.Queue" = queue.Queue()
    ws = HyperliquidWS({c: c for c in coins}, "1m", q, channels=("l2Book", "l2BookFast", "bbo", "trades"), raw=True)
    ws.start()
    end = time.time() + seconds
    counts, gaps, last = collections.Counter(), collections.defaultdict(list), {}
    while time.time() < end:
        try:
            item = q.get(timeout=0.5)
        except queue.Empty:
            continue
        if item[0] != "raw":
            print("status:", item[1])
            continue
        _, ch, data, rt = item
        coin = data.get("coin") if isinstance(data, dict) else (data[0].get("coin") if data else "?")
        if ch == "l2Book":
            ch = f"l2Book{len((data.get('levels') or [[]])[0])}"          # l2Book20 / l2Book5
        counts[(ch, coin)] += 1
        key = (ch, coin)
        if key in last:
            gaps[key].append(rt - last[key])
        last[key] = rt
    ws.stop()
    for (ch, coin), n in sorted(counts.items()):
        g = sorted(gaps.get((ch, coin), []))
        med = g[len(g) // 2] if g else None
        print(f"{ch:9} {coin:6} {n:6d} msgs in {seconds:.0f}s" + (f", median gap {med}ms" if med is not None else ""))


if __name__ == "__main__":
    import sys
    probe(float(sys.argv[1]) if len(sys.argv) > 1 else 20.0)

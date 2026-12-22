"""Turns raw Hyperliquid messages into recorded data, and watches the data's health.

No network code here (that lives in hyperliquid.py), so every rule below is unit-tested with fake messages.
"""
from __future__ import annotations

import logging
from collections import OrderedDict, defaultdict
from typing import Callable, Dict, List, Optional

from .bookcheck import BookChecker, FrozenDetector, OrderGuard
from .store import DayFiles

log = logging.getLogger("engine.data.collector")


class Collector:
    def __init__(self, files: DayFiles, coin_to_name: Dict[str, str], book_levels: int = 20, book_every_ms: int = 0,
                 silence_ms: int = 60_000, alert: Optional[Callable[[str, str, str], None]] = None,
                 stale_ms: int = 10_000, frozen_ms: int = 120_000):
        self.files, self.names = files, coin_to_name
        self.book_levels, self.book_every_ms, self.silence_ms = book_levels, book_every_ms, silence_ms
        self.alert = alert or (lambda level, text, key: None)
        self.last_book: Dict[str, int] = {}          # last recorded book (receive time)
        self.last_msg: Dict[str, int] = {}           # last message of any kind per market
        self.silent: Dict[str, int] = {}             # market -> when it went quiet
        self.tids: Dict[str, "OrderedDict[int, None]"] = defaultdict(OrderedDict)
        self.counts = defaultdict(lambda: defaultdict(int))     # day -> "BTC.book" -> n
        self.down_since: Optional[int] = None
        self.max_lag_ms: Dict[str, int] = {}
        self.stale_ms = stale_ms                     # the 5-level book comes every ~0.5 s: 10 s without it is stale
        self.last_fast: Dict[str, int] = {}
        self.stale: Dict[str, int] = {}
        self.order = OrderGuard()
        self.checker = BookChecker(self._check_result)
        self.frozen = FrozenDetector(frozen_ms)

    # ------------------------------------------------------------ messages
    def on_message(self, channel: str, data, rt: int) -> None:
        if channel == "l2Book":
            self._book(data, rt)
        elif channel == "bbo":
            self._bbo(data, rt)
        elif channel == "trades":
            self._trades(data, rt)

    def _book(self, data: dict, rt: int) -> None:
        """Two book feeds arrive on the same channel: 5 levels about every 0.5 s ("book5") and 20 levels every
        few seconds ("book"). They are told apart by depth and stored separately."""
        name = self.names.get(data.get("coin"))
        if not name:
            return
        self._seen(name, rt)
        levels = data.get("levels") or [[], []]
        if len(levels) < 2 or not levels[0] or not levels[1]:
            self.files.event({"type": "bad_book", "market": name}, rt)
            return
        stream = "book" if max(len(levels[0]), len(levels[1])) > 5 else "book5"
        key = f"{name}.{stream}"
        if rt - self.last_book.get(key, -10**15) < self.book_every_ms:
            return
        t = int(data.get("time") or rt)
        if not self.order.ok(name, stream, t):
            self.files.event({"type": "out_of_order", "market": name, "stream": stream, "t": t}, rt)
            return
        bids = [[float(x["px"]), float(x["sz"]), int(x.get("n", 0))] for x in levels[0][:self.book_levels]]
        asks = [[float(x["px"]), float(x["sz"]), int(x.get("n", 0))] for x in levels[1][:self.book_levels]]
        if bids[0][0] >= asks[0][0]:
            self.files.event({"type": "crossed_book", "market": name, "bid": bids[0][0], "ask": asks[0][0]}, rt)
            return
        self.last_book[key] = rt
        self.max_lag_ms[name] = max(self.max_lag_ms.get(name, 0), rt - t)
        self.files.write(name, stream, {"t": t, "rt": rt, "b": bids, "a": asks}, rt)
        if stream == "book5":
            self.last_fast[name] = rt
            if self.stale.pop(name, None) is not None:
                self.files.event({"type": "stale_end", "market": name}, rt)
            self.frozen.on_book(name, tuple(map(tuple, bids[:5] + asks[:5])), rt)
        self.counts[_day(rt)][key] += 1

    def _bbo(self, data: dict, rt: int) -> None:
        name = self.names.get(data.get("coin"))
        if not name:
            return
        self._seen(name, rt)
        bbo = data.get("bbo") or [None, None]
        if len(bbo) < 2 or not bbo[0] or not bbo[1]:
            return                                          # one side empty: nothing to record
        bid, ask = float(bbo[0]["px"]), float(bbo[1]["px"])
        t = int(data.get("time") or rt)
        if not self.order.ok(name, "bbo", t):
            self.files.event({"type": "out_of_order", "market": name, "stream": "bbo", "t": t}, rt)
            return
        self.checker.on_ws(name, t, bid, ask)
        if bid >= ask:
            self.files.event({"type": "crossed_book", "market": name, "bid": bid, "ask": ask, "feed": "bbo"}, rt)
            return
        self.files.write(name, "bbo", {"t": int(data.get("time") or rt), "rt": rt, "bid": bid, "bsz": float(bbo[0]["sz"]),
                                       "ask": ask, "asz": float(bbo[1]["sz"])}, rt)
        self.counts[_day(rt)][f"{name}.bbo"] += 1

    def _trades(self, data, rt: int) -> None:
        for tr in data or []:
            name = self.names.get(tr.get("coin"))
            if not name:
                continue
            self._seen(name, rt)
            tid = int(tr.get("tid", 0))
            seen = self.tids[name]
            if tid and tid in seen:
                continue                                  # re-sent after a reconnect: keep one copy
            if tid:
                seen[tid] = None
                if len(seen) > 50_000:
                    seen.popitem(last=False)
            rec = {"t": int(tr["time"]), "rt": rt, "px": float(tr["px"]), "sz": float(tr["sz"]),
                   "side": "buy" if tr.get("side") == "B" else "sell", "tid": tid}
            self.files.write(name, "trades", rec, rt)
            self.counts[_day(rt)][f"{name}.trades"] += 1
            self.frozen.on_trade(name)

    def _seen(self, name: str, rt: int) -> None:
        self.last_msg[name] = rt
        if name in self.silent:
            start = self.silent.pop(name)
            self.files.event({"type": "gap", "kind": "silent", "market": name, "start": start, "end": rt,
                              "seconds": round((rt - start) / 1000, 1)}, rt)

    # ------------------------------------------------------------ connection and health
    def on_status(self, status: str, rt: int) -> None:
        self.files.event({"type": status}, rt)
        if status == "disconnected" and self.down_since is None:
            self.down_since = rt
        elif status == "connected" and self.down_since is not None:
            secs = (rt - self.down_since) / 1000
            self.files.event({"type": "gap", "kind": "ws_down", "market": "*", "start": self.down_since, "end": rt,
                              "seconds": round(secs, 1)}, rt)
            if secs > 120:
                self.alert("warn", f"market data was down {secs / 60:.1f} min (gap recorded)", "ws")
            self.down_since = None

    # ------------------------------------------------------------ integrity
    def on_rest_book(self, name: str, t: int, bid: float, ask: float, rt: int) -> None:
        """A REST snapshot to check the websocket against (see bookcheck.py)."""
        self.checker.on_rest(name, t, bid, ask)

    def _check_result(self, market: str, result: str, info: dict) -> None:
        if result == "mismatch":
            self.files.event({"type": "book_mismatch", "market": market, **info}, info.get("t", 0))
            if self.checker.needs_resync(market):
                self.alert("error", f"{market}: websocket book disagrees with the exchange's REST snapshot "
                                    f"{self.checker.streak[market]} times in a row - reconnecting", "mismatch")

    def needs_resync(self) -> List[str]:
        return [m for m in list(self.checker.streak) if self.checker.needs_resync(m)]

    def check(self, rt: int, markets: List[str]) -> List[str]:
        """Markets with no book for longer than `silence_ms` (while the socket is up). Also flags a fast book
        that went stale and a book frozen while trades print."""
        quiet = []
        if self.down_since is not None:
            if rt - self.down_since > 120_000:
                self.alert("error", "market data disconnected for over 2 min", "ws")
            return quiet
        stale = [m for m in markets if m in self.last_fast and rt - self.last_fast[m] > self.stale_ms
                 and m not in self.stale]
        for m in stale:
            self.stale[m] = self.last_fast[m]
            self.files.event({"type": "stale_feed", "market": m, "since": self.last_fast[m]}, rt)
        if stale:
            self.alert("warn", f"5-level book stale (> {self.stale_ms // 1000}s): {', '.join(stale)}", "stale")
        for m in self.frozen.frozen(rt):
            self.files.event({"type": "frozen_book", "market": m}, rt)
            self.alert("warn", f"{m}: order book hasn't changed for {self.frozen.frozen_ms // 1000}s while trades "
                               f"print - feed looks frozen", "frozen")
        for m in markets:
            last = self.last_msg.get(m)
            if last is not None and rt - last > self.silence_ms and m not in self.silent:
                self.silent[m] = last
                quiet.append(m)
        if quiet:
            self.alert("warn", f"no data for {self.silence_ms // 1000}s: {', '.join(quiet)}", "silent")
        return quiet

    def record_candles(self, name: str, candles: List[dict], rt: int, have: set) -> int:
        """1-minute candles from REST, written once each (by open time)."""
        n = 0
        for c in candles:
            t = int(c["t"])
            if t in have:
                continue
            have.add(t)
            self.files.write(name, "candles", {"t": t, "rt": rt, "o": float(c["o"]), "h": float(c["h"]),
                                               "l": float(c["l"]), "c": float(c["c"]), "v": float(c["v"])}, rt)
            n += 1
        return n


def _day(rt: int) -> str:
    from .store import day_of
    return day_of(rt)

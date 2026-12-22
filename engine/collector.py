"""Phase 1 service: record real Hyperliquid market data (order book + every trade + 1m candles). No trading.

    python -m engine.collector           run
    python -m engine.data.replay [day]   data-quality report
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import time

from . import config as config_mod
from .app import setup_logging
from .config import MARKETS
from .core.bus import EventBus
from .core.events import Alert
from .data.collector import Collector
from .data.hyperliquid import HyperliquidREST, HyperliquidWS
from .data.store import DayFiles, day_of, read_lines
from .obs.alerts import AlertSink

log = logging.getLogger("engine.collector")
KEEP_DAYS = int(os.getenv("MD_KEEP_DAYS", "14"))
MIN_FREE = float(os.getenv("MD_MIN_FREE_GB", "3")) * 1e9
BOOK_LEVELS = int(os.getenv("MD_BOOK_LEVELS", "20"))
BOOK_EVERY_MS = int(os.getenv("MD_BOOK_EVERY_MS", "0"))   # 0 = keep every snapshot the exchange sends


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = os.path.join(cfg.data_dir, "md")
        self.files = DayFiles(self.root)
        self.bus = EventBus()
        self.alerts = AlertSink(self.bus, cfg.telegram_token, cfg.telegram_chat)
        names = [m for m in cfg.markets if m in MARKETS]
        self.rest = HyperliquidREST({m: MARKETS[m][0] for m in names})
        listed = self.rest.meta()
        self.coins = {m: MARKETS[m][0] for m in names if MARKETS[m][0] in listed}
        skipped = sorted(set(names) - set(self.coins))
        if skipped:
            log.warning("not listed, skipped: %s", skipped)
        self.col = Collector(self.files, {c: m for m, c in self.coins.items()}, BOOK_LEVELS, BOOK_EVERY_MS,
                             alert=lambda lvl, text, key: self.bus.publish(Alert(lvl, text, _now(), key)))
        self.q: "queue.Queue" = queue.Queue()
        self.ws = HyperliquidWS(self.coins, "1m", self.q, channels=("l2Book", "l2BookFast", "bbo", "trades"), raw=True)
        self.candle_seen = {}
        self.last = {"flush": 0, "check": 0, "candles": 0, "prune": 0, "report_day": day_of(_now())}

    def _load_candle_seen(self, day: str):
        if self.candle_seen.get("_day") != day:
            self.candle_seen = {"_day": day}
            for m in self.coins:
                self.candle_seen[m] = {r["t"] for r in read_lines(os.path.join(self.root, day, f"{m}.candles.jsonl"))}

    def verify(self, now: int) -> None:
        _verify(self, now)

    def candles(self, now: int) -> None:
        day = day_of(now)
        self._load_candle_seen(day)
        day_start = now - now % 86_400_000
        for m in self.coins:
            try:
                rows = self.rest._post({"type": "candleSnapshot", "req": {"coin": self.coins[m], "interval": "1m",
                                        "startTime": max(day_start, now - 3 * 3_600_000), "endTime": now}}) or []
            except Exception as e:
                log.warning("candles %s failed: %s", m, e)
                continue
            closed = [r for r in rows if int(r["t"]) + 60_000 <= now]
            self.col.record_candles(m, closed, now, self.candle_seen[m])

    def report(self, day: str) -> None:
        from .data.replay import events, quality
        q = quality(self.root, day)
        gaps = [e for e in events(self.root, day) if e.get("type") == "gap"]
        size = self.files.size_bytes(day) / 1e6 if os.path.isdir(os.path.join(self.root, day)) else 0
        worst = min(q.items(), key=lambda kv: kv[1]["coverage"]) if q else None
        text = (f"data report {day}: {len(q)} markets, {sum(v['books'] for v in q.values()):,} book snapshots, "
                f"{sum(v['trades'] for v in q.values()):,} trades, {len(gaps)} gaps "
                f"({sum(g.get('seconds', 0) for g in gaps):.0f}s), {size:.0f} MB")
        if worst:
            text += f", lowest coverage {worst[0]} {100 * worst[1]['coverage']:.1f}%"
        self.files.event({"type": "report", "day": day, "quality": q, "gaps": len(gaps)}, _now())
        self.bus.publish(Alert("info", text, _now(), f"report-{day}"))

    def run(self) -> None:
        self.files.compress_old(day_of(_now()))     # anything left plain from earlier days
        self.ws.start()
        self.files.event({"type": "start", "markets": list(self.coins)}, _now())
        self.bus.publish(Alert("info", f"data recorder started · {len(self.coins)} markets · best bid/ask on every "
                                       f"change, order book 5 levels (~0.5s) and {BOOK_LEVELS} levels (exchange pace), "
                                       f"every trade · no trading", _now(), "start"))
        try:
            while True:
                self.tick()
                time.sleep(0.5)
        finally:
            self.ws.stop()
            self.files.close()

    def tick(self) -> None:
        now = _now()
        while True:
            try:
                item = self.q.get_nowait()
            except queue.Empty:
                break
            if item[0] == "status":
                self.col.on_status(item[1], now)
            elif item[0] == "raw":
                _, ch, data, rt = item
                self.col.on_message(ch, data, rt)
        L = self.last
        if now - L["flush"] >= 10_000:
            L["flush"] = now
            self.files.flush()
            with open(os.path.join(self.root, "heartbeat.json"), "w") as f:
                json.dump({"rt": now, "counts": self.col.counts.get(day_of(now), {})}, f)
        if now - L["check"] >= 30_000:
            L["check"] = now
            self.col.check(now, list(self.coins))
        if now - L.get("verify", 0) >= VERIFY_EVERY_MS and self.coins:
            L["verify"] = now
            self.verify(now)
        if now - L["candles"] >= 3_600_000:
            L["candles"] = now
            self.candles(now)
        if now - L["prune"] >= 600_000:
            L["prune"] = now
            removed = self.files.prune(KEEP_DAYS, MIN_FREE, day_of(now))
            free = shutil.disk_usage(self.root).free
            if removed:
                self.files.event({"type": "pruned", "days": removed}, now)
            if free < MIN_FREE:
                self.bus.publish(Alert("error", f"disk almost full ({free / 1e9:.1f} GB free)", now, "disk"))
        today = day_of(now)
        if today != L["report_day"]:
            self.candles(now - 60_000)
            self.files.flush()
            self.report(L["report_day"])
            L["report_day"] = today
            self.files.close()                       # yesterday's files are finished...
            self.files.compress_old(today)           # ...so compress them in the background


def _now() -> int:
    return int(time.time() * 1000)


VERIFY_EVERY_MS = int(os.getenv("MD_VERIFY_EVERY_MS", "5000"))     # one market per call, round robin


def _verify(self, now: int) -> None:
    """Pull one market's REST snapshot and check the websocket against it (one market every 5 s = each market
    about once a minute, far below the exchange's request budget)."""
    names = sorted(self.coins)
    i = self.last.get("verify_i", 0) % len(names)
    self.last["verify_i"] = i + 1
    name = names[i]
    try:
        d = self.rest._post({"type": "l2Book", "coin": self.coins[name]})
        lv = d.get("levels") or [[], []]
        if lv[0] and lv[1]:
            self.col.on_rest_book(name, int(d["time"]), float(lv[0][0]["px"]), float(lv[1][0]["px"]), now)
    except Exception as e:
        log.warning("REST book check for %s failed: %s", name, e)
    bad = self.col.needs_resync()
    if bad and self.ws is not None:
        self.files.event({"type": "resync", "markets": bad}, now)
        for m in bad:
            self.col.checker.resynced(m)
        self.ws.reconnect()


def main() -> None:
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        # The recorder never trades, so a bad trading setting must not stop data collection.
        # It falls back to defaults (plus the Telegram settings) and says so in the log.
        cfg = config_mod.EngineCfg()
        cfg.telegram_token, cfg.telegram_chat = os.getenv("TELEGRAM_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
        print(f"collector: ignoring trading settings: {e}", flush=True)
    setup_logging(cfg.data_dir, "collector.log")
    while True:
        try:
            Service(cfg).run()
        except KeyboardInterrupt:
            return
        except Exception:
            log.exception("collector crashed - restarting in 20s")
            time.sleep(20)


if __name__ == "__main__":
    main()

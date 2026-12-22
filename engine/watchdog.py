"""External kill switch: a separate process that does not trust the trading engine.

It reads the account straight from the venue's own records (for paper: the paper venue's state file; for a real
exchange: its own read-only API connection), prices it with its own market-data request, and when the daily or
peak drawdown limit is hit it writes a HALT file. The venue layer refuses every order that adds risk while that
file exists, whatever the engine's own logic thinks, and the engine closes positions when it sees it.
It keeps working if the engine hangs, crashes or has a bug.

    python -m engine.watchdog                 run (service)
    python -m engine.watchdog halt "why"      stop new risk by hand
    python -m engine.watchdog unhalt          remove the halt
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Callable, Dict, Optional

from .core.store import atomic_write_json

log = logging.getLogger("engine.watchdog")
DAY = 86_400_000


def halt_path(data_dir: str) -> str:
    return os.path.join(data_dir, "HALT")


def read_halt(data_dir: str) -> Optional[dict]:
    p = halt_path(data_dir)
    if not os.path.exists(p):
        return None
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"reason": "unreadable HALT file", "kind": "manual"}   # fail closed


def write_halt(data_dir: str, reason: str, kind: str, t: int, until: int = 0) -> None:
    os.makedirs(data_dir, exist_ok=True)
    atomic_write_json(halt_path(data_dir), {"reason": reason, "kind": kind, "t": t, "until": until})


def clear_halt(data_dir: str) -> None:
    try:
        os.remove(halt_path(data_dir))
    except FileNotFoundError:
        pass


def venue_equity(state: dict, marks: Dict[str, float]) -> float:
    """cash + unrealized PnL, from the venue's own numbers."""
    eq = float(state.get("cash", 0.0))
    for sym, q in state.get("pos", {}).items():
        q = float(q)
        if q:
            px = marks.get(sym)
            if px is None:
                raise ValueError(f"no price for {sym}")
            eq += q * (px - float(state.get("avg", {}).get(sym, px)))
    return eq


class Watchdog:
    def __init__(self, data_dir: str, daily_limit: float, max_dd: float, prices: Callable[[], Dict[str, float]],
                 alert: Callable[[str, str], None] = lambda level, text: None, now: Callable[[], int] = None):
        self.dir, self.daily, self.max_dd = data_dir, daily_limit, max_dd
        self.prices, self.alert = prices, alert
        self.now = now or (lambda: int(time.time() * 1000))
        self.state_path = os.path.join(data_dir, "watchdog.json")
        self.state = {"day": None, "day_start": None, "peak": None}
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                self.state.update(json.load(f))

    def step(self) -> Optional[str]:
        now = self.now()
        day = now // DAY
        h = read_halt(self.dir)
        if h and h.get("kind") == "daily" and h.get("until") and now >= h["until"]:
            clear_halt(self.dir)
            self.alert("info", "daily loss halt lifted: new day")
            h = None
        try:
            with open(os.path.join(self.dir, "venue_paper.json")) as f:
                vstate = json.load(f)
            eq = venue_equity(vstate, self.prices())
        except FileNotFoundError:
            return None                                  # nothing traded yet
        except Exception as e:
            self.alert("error", f"watchdog can't value the account: {e}")
            return None
        s = self.state
        if s["day"] != day:
            s["day"], s["day_start"] = day, eq
        s["peak"] = max(s["peak"] or eq, eq)
        atomic_write_json(self.state_path, s)
        if h:
            return h["kind"]
        if eq <= s["day_start"] * (1 - self.daily):
            why = f"down {100 * (1 - eq / s['day_start']):.1f}% today (limit {100 * self.daily:.0f}%)"
            write_halt(self.dir, why, "daily", now, until=(day + 1) * DAY)
            self.alert("critical", f"EXTERNAL KILL SWITCH: {why}. No new orders until tomorrow; positions are being closed.")
            return "daily"
        if eq <= s["peak"] * (1 - self.max_dd):
            why = f"down {100 * (1 - eq / s['peak']):.1f}% from the peak (limit {100 * self.max_dd:.0f}%)"
            write_halt(self.dir, why, "max_dd", now)
            self.alert("critical", f"EXTERNAL KILL SWITCH: {why}. Trading stopped until you remove the halt.")
            return "max_dd"
        return None


def main() -> None:
    from . import config as config_mod
    from .app import setup_logging
    from .config import MARKETS
    from .core.bus import EventBus
    from .core.events import Alert
    from .data.hyperliquid import HyperliquidREST
    from .obs.alerts import AlertSink
    cfg = config_mod.load()
    if len(sys.argv) > 1 and sys.argv[1] == "halt":
        write_halt(cfg.data_dir, " ".join(sys.argv[2:]) or "manual", "manual", int(time.time() * 1000))
        print("halted: no new orders")
        return
    if len(sys.argv) > 1 and sys.argv[1] == "unhalt":
        clear_halt(cfg.data_dir)
        print("halt removed")
        return
    setup_logging(cfg.data_dir, "watchdog.log")
    names = [m for m in cfg.markets if m in MARKETS]
    rest = HyperliquidREST({m: MARKETS[m][0] for m in names})
    bus = EventBus()
    AlertSink(bus, cfg.telegram_token, cfg.telegram_chat, min_gap_s=1800)

    def prices():
        mids = rest._post({"type": "allMids"}) or {}
        out = {}
        for m in names:
            coin = MARKETS[m][0]
            if coin in mids:
                out[m] = float(mids[coin])
            elif ":" in coin:                                     # builder-deployed markets live on their own dex
                d = rest._post({"type": "allMids", "dex": coin.split(":")[0]}) or {}
                if coin in d:
                    out[m] = float(d[coin])
        return out

    wd = Watchdog(cfg.data_dir, cfg.risk.daily_dd_kill, cfg.risk.max_dd_kill, prices,
                  alert=lambda level, text: bus.publish(Alert(level, text, int(time.time() * 1000), "watchdog")))
    log.info("watchdog running: daily limit %.0f%%, peak limit %.0f%%", 100 * wd.daily, 100 * wd.max_dd)
    while True:
        try:
            wd.step()
        except Exception:
            log.exception("watchdog step failed")
        time.sleep(30)


if __name__ == "__main__":
    main()

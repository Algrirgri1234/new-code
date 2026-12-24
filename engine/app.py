"""Live paper trading (dry-run): real Hyperliquid prices, simulated fills, every decision recorded.

    python -m engine.app            run
    python -m engine.app status     print positions, equity, kill switch, last decisions
    python -m engine.app reset-kill clear a kill switch that needs a manual reset
"""
from __future__ import annotations

import json
import logging
import os
import queue
import sys
import time
from logging.handlers import RotatingFileHandler

from . import config as config_mod
from .config import MARKETS, EngineCfg
from .core.clock import LiveClock
from .core.events import TF_MS, Alert, Bar, DataGap, Flatten, Timer
from .core.num import json_default
from .core.portfolio import Portfolio
from .core.store import StateStore, atomic_write_json
from .data.feed import BarAssembler
from .data.hyperliquid import HyperliquidREST, HyperliquidWS
from .data.recorder import TickRecorder
from .obs.control import Control
from .obs.live import LiveWriter
from .obs.telegram_bot import CommandCenter, Poller, TelegramClient, performance_text
from .obs.report import DailyReport
from .recovery import apply_record, empty_state, trim
from .system import System
from .watchdog import read_halt

log = logging.getLogger("engine.app")


def setup_logging(d: str, filename: str = "engine.log") -> None:
    os.makedirs(d, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s | %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(os.path.join(d, filename), maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.handlers = [fh, sh]
    for noisy in ("urllib3", "websocket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class PaperEngine:
    def __init__(self, cfg: EngineCfg):
        if cfg.mode != "paper":
            raise SystemExit("Only paper mode exists. A live exchange adapter must be written and tested first.")
        self.cfg = cfg
        self.clock = LiveClock()
        d = cfg.data_dir
        self.store = StateStore(os.path.join(d, "state"))
        self.recorder = TickRecorder(os.path.join(d, "ticks"), cfg.tick_retention_days) if cfg.record_ticks else None
        names = [m for m in cfg.markets if m in MARKETS]
        self.rest = HyperliquidREST({m: MARKETS[m][0] for m in names})
        self.instruments = self.rest.instruments({m: MARKETS[m][2] for m in names})
        self.control = Control(os.path.join(d, "control.json"))
        self.sys = System(cfg, self.clock.now, self.instruments, list(self.instruments),
                          record=self._record, audit_dir=os.path.join(d, "audit"),
                          venue_state=os.path.join(d, "venue_paper.json"), paused=self.control.paused)
        self.q: "queue.Queue" = queue.Queue()
        tf = cfg.strategy.tf
        self.ws = HyperliquidWS({m: MARKETS[m][0] for m in self.instruments}, tf, self.q, book_every_ms=0,
                                channels=("candle", "l2BookFast", "trades"))      # 5 levels ~0.5 s + every trade
        self.assembler = BarAssembler(tf, self._backfill, self._on_closed_bar, self._on_gap)
        self.connected = False
        self.down_since = 0
        self.cancelled_on_disconnect = False
        self.halted = False
        self.last_heartbeat = 0
        self.report = DailyReport(self.sys.bus, os.path.join(d, "report_state.json"), cfg.equity)
        self.live = LiveWriter(d)
        self.halt_info = None
        self.flatten_pending, self.flatten_tries, self.last_flatten = "", 0, 0
        self.commands: "queue.Queue" = queue.Queue()
        self.poller = self.center = None
        if cfg.telegram_token and cfg.telegram_chat:
            client = TelegramClient(cfg.telegram_token)
            self.poller = Poller(client, cfg.telegram_chat, self.commands, os.path.join(d, "telegram_offset"))
            self.center = CommandCenter(client, cfg.telegram_chat, self.control, {
                "panic": self._panic, "report": self._report, "status": self._status_text,
                "has_market": lambda m: any(i.market == m for i in self.instruments.values())})
        self.last_reconcile = self.last_snapshot = self.last_equity = self.last_funding_hour = 0
        self.started = self.clock.now()

    # ------------------------------------------------------------ journal / recovery
    def _record(self, kind: str, data: dict) -> None:
        self.store.record(kind, data, self.clock.now())

    def recover(self) -> None:
        state = self.store.load(apply_record, initial=empty_state(self.cfg.equity))
        pf = Portfolio.from_dict(state["portfolio"])
        self.sys.pf.__dict__.update(pf.__dict__)
        self.sys.oms.load(state["orders"], state["algos"], set(state["fills"]), state.get("safe_mode", ""))
        self.sys.risk.state.update(state["risk"])
        n_open = len(state["orders"])
        log.info("recovered: equity %.2f, %d positions, %d open orders", self.sys.pf.equity(),
                 sum(1 for p in pf.positions.values() if p.qty), n_open)

    def snapshot(self) -> None:
        pf = self.sys.pf
        state = {"portfolio": pf.to_dict(), "orders": {c: o.to_dict() for c, o in self.sys.oms.orders.items()},
                 "algos": self.sys.oms.algos, "fills": list(self.sys.oms.seen_fills),
                 "risk": dict(self.sys.risk.state), "last_bar_t": self.sys.portfolio.last_t}
        state["safe_mode"] = self.sys.oms.safe_mode
        self.store.snapshot(trim(json.loads(json.dumps(state, default=json_default))), self.clock.now())

    # ------------------------------------------------------------ data
    def _backfill(self, sym: str, tf: str, start: int, end: int):
        return self.rest.candles(sym, tf, start, end)

    def _on_closed_bar(self, b: Bar) -> None:
        if self.recorder:
            self.recorder.record("bar", b, self.clock.now())
        self.sys.bus.publish(b)

    def _on_gap(self, g: DataGap) -> None:
        self.sys.bus.publish(g)
        level = "info" if g.filled else "error"
        self.sys.bus.publish(Alert(level, f"data gap {g.symbol} {g.tf}: "
                                          f"{'filled from REST' if g.filled else 'NOT filled'}", g.t, f"gap-{g.symbol}"))

    def warm_up(self) -> None:
        tf, step = self.cfg.strategy.tf, TF_MS[self.cfg.strategy.tf]
        now = self.clock.now()
        open_now = now - now % step
        n = self.cfg.strategy.warmup_bars + max(self.cfg.strategy.lookbacks) + 50
        last = 0
        for sym in list(self.instruments):
            try:
                bars = [b for b in self.rest.candles(sym, tf, open_now - n * step, open_now) if b.t + step <= now]
            except Exception as e:
                log.warning("history %s failed: %s", sym, e)
                continue
            for b in bars:
                b.closed = True
                self.sys.bus.publish(b)
            self.assembler.seed(sym, bars)
            if bars:
                last = max(last, bars[-1].t + step)
            try:
                bk = self.rest.book(sym)
                if bk:
                    self.sys.bus.publish(bk)
            except Exception as e:
                log.warning("book %s failed: %s", sym, e)
        self.sys.portfolio.last_t = max(self.sys.portfolio.last_t, last)   # never trade on history at start
        log.info("warm-up done: %d markets, last close %s", len(self.instruments),
                 time.strftime("%Y-%m-%d %H:%M", time.gmtime(last / 1000)))

    def funding(self, now: int) -> None:
        hour = now // 3_600_000
        if hour == self.last_funding_hour:
            return
        first = self.last_funding_hour == 0
        self.last_funding_hour = hour
        if first:
            return
        try:
            meta = self.rest.meta()
        except Exception as e:
            log.warning("funding fetch failed: %s", e)
            return
        for sym, p in self.sys.pf.positions.items():
            m = meta.get(MARKETS[sym][0]) if sym in MARKETS else None
            if p.qty and m:
                mark = self.sys.pf.marks.get(sym, m["mark"])
                self._record("funding", {"symbol": sym, "rate": m["funding"], "mark": mark})
                self.sys.pf.apply_funding(sym, m["funding"], mark)
                self.sys.venue.apply_funding(sym, m["funding"], mark)

    # ------------------------------------------------------------ loop
    # ------------------------------------------------------------ Telegram command center
    def _panic(self) -> dict:
        now = self.clock.now()
        n = self.sys.oms.cancel_all("panic close from Telegram") + self.sys.venue.cancel_all("panic close from Telegram")
        held = [s for s, p in self.sys.pf.positions.items() if p.qty != 0]
        self._start_flatten("panic close from Telegram", now)
        self.sys.bus.publish(Alert("critical", f"PANIC CLOSE from Telegram: {n} orders canceled, closing {len(held)} "
                                               f"positions, trading paused", now, "panic"))
        return {"orders": n, "positions": len(held)}

    def _start_flatten(self, reason: str, now: int) -> None:
        self.flatten_pending, self.flatten_tries, self.last_flatten = reason, 1, now
        self.sys.bus.publish(Flatten(reason=reason, t=now))

    def _ensure_flat(self, now: int) -> None:
        """A closing order is an IOC capped near the touch; in a fast market it can expire unfilled. Keep sending
        new ones at the new price every few seconds until nothing is left, and say so if it can't be done."""
        if not self.flatten_pending:
            return
        held = [s for s, p in self.sys.pf.positions.items() if p.qty != 0]
        if not held:
            self.sys.bus.publish(Alert("info", f"all positions closed ({self.flatten_pending})", now, "flat-done"))
            self.flatten_pending = ""
            return
        busy = any(a["active"] for a in self.sys.oms.algos.values() if a["symbol"] in held)
        if busy or now - self.last_flatten < 5_000:
            return
        if self.flatten_tries >= 60:
            self.sys.bus.publish(Alert("critical", f"could not close {', '.join(held)} after 60 tries "
                                                   f"({self.flatten_pending}) - check the market", now, "flat-fail"))
            self.flatten_pending = ""
            return
        self.flatten_tries += 1
        self.last_flatten = now
        self.sys.bus.publish(Flatten(reason=self.flatten_pending, t=now))

    def _equity_points(self, days: int = 30) -> list:
        path = os.path.join(self.cfg.data_dir, "equity.jsonl")
        since = self.clock.now() - days * 86_400_000
        out = []
        if os.path.exists(path):
            with open(path) as f:
                for line in f:
                    try:
                        t, e = json.loads(line)
                    except ValueError:
                        continue
                    if t >= since:
                        out.append([t, e])
        return out

    def _report(self) -> str:
        pf = self.sys.pf
        pos = {s: {"upnl": p.unrealized(pf.marks.get(s, float(p.avg_px)))} for s, p in pf.positions.items() if p.qty}
        eq = pf.equity()
        spot = any(i.market == "spot" for i in self.instruments.values())
        balances = {"العقود الآجلة (تجريبي)": eq}
        if spot:
            balances["السبوت (تجريبي)"] = 0.0
        return performance_text(self.sys.venue.closed, self._equity_points(), eq, self.cfg.equity, pos, balances,
                                self.clock.now())

    def _status_text(self) -> str:
        pf = self.sys.pf
        lines = [f"📈 رأس المال {pf.equity():,.2f}$ (تجريبي) · الإطار {self.cfg.strategy.tf}"]
        held = [(s, p) for s, p in pf.positions.items() if p.qty]
        for s, p in held:
            mark = pf.marks.get(s, float(p.avg_px))
            lines.append(f"  {s}: {'شراء' if p.qty > 0 else 'بيع'} {abs(p.qty)} · ربح مفتوح {p.unrealized(mark):+,.2f}$")
        if not held:
            lines.append("ما فيه مراكز مفتوحة")
        for m, name in (("futures", "العقود الآجلة"), ("spot", "السبوت")):
            lines.append(f"{name}: {'⏸️ موقف' if self.control.paused(m) else '▶️ شغّال'}")
        lines.append(f"وقف الخسارة: {self.sys.risk.state.get('kill') or 'مطفي'} · "
                     f"الوضع الآمن: {self.sys.oms.safe_mode or 'مطفي'} · الحارس: {(self.halt_info or {}).get('reason') or 'تمام'}")
        return "\n".join(lines)

    def _heartbeat(self, now: int) -> None:
        atomic_write_json(os.path.join(self.cfg.data_dir, "engine_heartbeat.json"), {"t": now, "pid": os.getpid()})

    def _down_for(self, now: int) -> float:
        """Seconds since the last heartbeat of the previous run (0 if there was none)."""
        try:
            with open(os.path.join(self.cfg.data_dir, "engine_heartbeat.json")) as f:
                return max(0.0, (now - json.load(f)["t"]) / 1000)
        except (OSError, ValueError, KeyError):
            return 0.0

    def run(self) -> None:
        self.recover()
        down = self._down_for(self.clock.now())
        if down > self.cfg.risk.heartbeat_timeout_s:
            n = self.sys.oms.cancel_all(f"engine was down {down:.0f}s") + self.sys.venue.cancel_all("stale after restart")
            if n:
                self.sys.bus.publish(Alert("warn", f"engine was down {down / 60:.0f} min: canceled {n} stale orders",
                                           self.clock.now(), "orphan"))
        self.warm_up()
        self.sys.oms.reconcile()
        self.ws.start()
        if self.poller:
            self.poller.start()
        eq = self.sys.pf.equity()
        self.sys.bus.publish(Alert("info", f"paper engine started · {len(self.instruments)} markets · "
                                           f"{self.cfg.strategy.tf} trend strategy · equity ${eq:,.2f} · "
                                           f"daily loss limit {100 * self.cfg.risk.daily_dd_kill:.0f}%",
                                   self.clock.now(), "start"))
        try:
            while True:
                self.tick()
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            self.ws.stop()
            self.snapshot()
            if self.recorder:
                self.recorder.close()

    def tick(self) -> None:
        now = self.clock.now()
        while True:
            try:
                kind, item = self.q.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                was = self.connected
                self.connected = item == "connected"
                if was and not self.connected:
                    self.down_since = now
                    self.sys.bus.publish(Alert("warn", "market data stream disconnected - reconnecting", now, "ws"))
                elif self.connected:
                    self.down_since, self.cancelled_on_disconnect = 0, False
            elif kind == "bar":
                self.sys.risk.touch(item.symbol, now)
                self.assembler.on_update(item, now)
            elif kind == "book":
                if self.recorder:
                    self.recorder.record("book", item, now)
                self.sys.bus.publish(item)
            elif kind == "trade":
                self.sys.bus.publish(item)                 # queue position for resting paper orders
        self.assembler.on_timer(now)
        self.sys.bus.publish(Timer(now))
        # Cancel-all-on-disconnect: blind orders are orders we can't manage
        if (self.down_since and not self.cancelled_on_disconnect
                and now - self.down_since > self.cfg.risk.disconnect_cancel_s * 1000):
            self.cancelled_on_disconnect = True
            n = self.sys.oms.cancel_all("market data disconnected")
            self.sys.bus.publish(Alert("error", f"market data down {self.cfg.risk.disconnect_cancel_s:.0f}s: "
                                                f"canceled {n} working orders", now, "disconnect"))
        while self.center:
            try:
                cmd = self.commands.get_nowait()
            except queue.Empty:
                break
            try:
                log.info("telegram command: %s", self.center.handle(cmd, now))
            except Exception:
                log.exception("telegram command failed")
        if now - self.last_heartbeat >= 10_000:
            self.last_heartbeat = now
            self._heartbeat(now)
        clear = os.path.join(self.cfg.data_dir, "SAFE_CLEAR")
        if os.path.exists(clear):
            os.remove(clear)
            self.sys.oms.clear_safe_mode()
        if self.ws.last_msg_ms and now - self.ws.last_msg_ms > 90_000:
            self.sys.bus.publish(Alert("error", "no market data for 90s", now, "stale"))
        self.funding(now)
        halt = read_halt(self.cfg.data_dir)
        if halt and not self.halted:
            self.halted = True
            self.sys.bus.publish(Alert("critical", f"external halt: {halt.get('reason')} - closing positions", now, "halt"))
            self._start_flatten(f"external halt: {halt.get('reason')}", now)
        elif not halt:
            self.halted = False
        self._ensure_flat(now)
        if now - self.last_equity >= 60_000:
            self.last_equity = now
            self.live.equity(now, self.sys.mark_equity(now))
        self.halt_info = halt
        try:
            self.live.maybe_write(self.sys, self.cfg, now, self.connected, halt)
        except Exception:
            log.exception("live state for the dashboard failed")     # the dashboard must never stop trading
        self.sys.maybe_rebalance(now, wait_ms=60_000)
        if now - self.last_reconcile >= self.cfg.reconcile_every_s * 1000:
            self.last_reconcile = now
            self.sys.oms.reconcile()
        if now - self.last_snapshot >= self.cfg.snapshot_every_s * 1000:
            self.last_snapshot = now
            self.snapshot()
            if self.recorder:
                self.recorder.flush()


def status(cfg: EngineCfg) -> None:
    store = StateStore(os.path.join(cfg.data_dir, "state"), fsync=False)
    st = store.load(apply_record, initial=empty_state(cfg.equity))
    pf = Portfolio.from_dict(st["portfolio"])
    print(f"equity ~${pf.equity():,.2f} (cash {pf.cash:,.2f}, fees {pf.fees_total:.2f}, funding {pf.funding_total:+.2f})")
    for s, p in pf.positions.items():
        if p.qty:
            print(f"  {s:7} qty {p.qty:+.6g} avg {p.avg_px:.6g} mark {pf.marks.get(s, 0):.6g}")
    print(f"kill switch: {st['risk'].get('kill') or 'off'}")
    print(f"safe mode: {st.get('safe_mode') or 'off'}")
    print(f"open orders: {len(trim(dict(st))['orders'])}")


def main() -> None:
    cfg = config_mod.load()
    setup_logging(cfg.data_dir)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "status":
        status(cfg)
        return
    if cmd == "reset-kill":
        store = StateStore(os.path.join(cfg.data_dir, "state"))
        store.record("risk_state", {"day": None, "day_start_equity": None, "peak": None, "kill": None, "kill_until": 0},
                     int(time.time() * 1000))
        print("kill switch cleared")
        return
    while True:
        try:
            PaperEngine(cfg).run()
            return
        except SystemExit:
            raise
        except Exception:
            log.exception("engine crashed - restarting in 30s (state is recovered from the journal)")
            time.sleep(30)


if __name__ == "__main__":
    main()

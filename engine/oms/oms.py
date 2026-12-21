"""Order management: turns approved intents into child orders (post-only, TWAP, IOC), tracks every order's
state, applies each fill exactly once, and reconciles with the venue."""
from __future__ import annotations

import copy
import logging
from typing import Callable, Dict, Optional

from ..config import ExecCfg
from ..core.bus import EventBus
from ..core.events import (Alert, Book, Fill, Flatten, Order, OrderIntent, OrderStatus, OrderType, OrderUpdate,
                           Side, Timer)
from ..core.instruments import Instrument, SizeError
from ..core.portfolio import Portfolio
from .orders import TransitionError, apply_update, client_id

log = logging.getLogger("engine.oms")


class OMS:
    def __init__(self, cfg: ExecCfg, bus: EventBus, now: Callable[[], int], venue, instruments: Dict[str, Instrument],
                 pf: Portfolio, books: Dict[str, Book], record: Optional[Callable[[str, dict], None]] = None,
                 force_algo: Optional[str] = None):
        self.cfg, self.bus, self.now, self.venue, self.inst, self.pf, self.books = cfg, bus, now, venue, instruments, pf, books
        self.record = record or (lambda kind, data: None)
        self.force_algo = force_algo
        self.orders: Dict[str, Order] = {}
        self.algos: Dict[str, dict] = {}
        self.seen_fills = set()
        self.ready = True                  # False after a restart until the first reconciliation
        bus.subscribe(OrderUpdate, self.on_update)
        bus.subscribe(Fill, self.on_fill)
        bus.subscribe(Timer, self.on_timer)
        bus.subscribe(Flatten, self.on_flatten)

    # ------------------------------------------------------------ intents
    def submit(self, intent: OrderIntent, qty: float) -> None:
        if intent.intent_id in self.algos:
            log.info("intent %s already handled (idempotent)", intent.intent_id)
            return
        if not self.ready and not intent.reduce_only:
            self.bus.publish(Alert("warn", f"order for {intent.symbol} held: waiting for reconciliation", self.now(), "recon"))
            return
        algo = self.force_algo or intent.algo
        if intent.urgency >= 0.8:
            algo = "market"
        a = dict(intent_id=intent.intent_id, symbol=intent.symbol, side=intent.side.value, qty=qty, done=0.0,
                 algo=algo, reduce_only=intent.reduce_only, n=0, reprices=0, child=None, child_t=0,
                 next="cross" if algo == "market" else "passive", slices=0, next_slice_t=self.now(), active=True,
                 created_t=self.now(), reason=intent.reason)
        if algo == "twap":
            a["slice_qty"] = qty / max(1, self.cfg.twap_slices)
            a["slice_ms"] = int(self.cfg.twap_minutes * 60_000 / max(1, self.cfg.twap_slices))
        self.algos[intent.intent_id] = a
        self.record("algo", dict(a))
        self._step(a)

    def pending_qty(self, symbol: str) -> float:
        """Signed quantity still to be traded by active intents for this symbol."""
        tot = 0.0
        for a in self.algos.values():
            if a["active"] and a["symbol"] == symbol:
                tot += (a["qty"] - a["done"]) * (1 if a["side"] == "buy" else -1)
        return tot

    # ------------------------------------------------------------ algo steps
    def _remaining(self, a: dict) -> float:
        return max(0.0, a["qty"] - a["done"])

    def _finish(self, a: dict, why: str) -> None:
        a["active"] = False
        a["child"] = None
        self.record("algo_done", {"intent_id": a["intent_id"], "done": a["done"], "qty": a["qty"], "why": why})

    def _step(self, a: dict) -> None:
        """Send the next child order if the algo needs one."""
        if not a["active"] or a["child"]:
            return
        rem = self._remaining(a)
        inst = self.inst[a["symbol"]]
        book = self.books.get(a["symbol"])
        px_ref = (book.mid if book else self.pf.marks.get(a["symbol"])) or 0
        if rem <= 0 or not px_ref or rem * px_ref < inst.min_notional:
            self._finish(a, "done" if rem <= 0 or not px_ref else "remainder below minimum")
            return
        qty = rem
        if a["algo"] == "twap":
            if a.get("slice_left", 0.0) <= 1e-12:
                if a["slices"] >= self.cfg.twap_slices:            # schedule over: finish what is left now
                    a["slice_left"], a["next"] = rem, "cross"
                else:
                    if self.now() < a["next_slice_t"]:
                        return
                    last = a["slices"] == self.cfg.twap_slices - 1
                    a["slice_left"] = rem if last else min(rem, a["slice_qty"])
                    a["next"], a["reprices"] = "passive", 0
            qty = min(rem, a["slice_left"])
        side = Side(a["side"])
        if a["next"] == "passive" and book:
            px = book.bid if side is Side.BUY else book.ask
            order = self._order(a, qty, OrderType.LIMIT, inst.round_price(px, side.value, passive=True), post_only=True)
        else:
            touch = (book.ask if side is Side.BUY else book.bid) if book else px_ref
            cap = touch * (1 + (1 if side is Side.BUY else -1) * self.cfg.max_cross_bps / 1e4)
            order = self._order(a, qty, OrderType.MARKET, inst.round_price(cap, side.value, passive=False), post_only=False)
        if order is None:
            self._finish(a, "size rounds below minimum")
            return
        a["child"], a["child_t"] = order.client_id, self.now()
        self.venue.submit(copy.deepcopy(order))

    def _order(self, a: dict, qty: float, otype: OrderType, px: float, post_only: bool) -> Optional[Order]:
        inst = self.inst[a["symbol"]]
        try:
            q = inst.check(qty, px)
        except SizeError:
            return None
        a["n"] += 1
        cid = client_id(a["intent_id"], a["n"])
        o = Order(cid, a["intent_id"], a["symbol"], Side(a["side"]), q, otype, limit_px=px, post_only=post_only,
                  reduce_only=a["reduce_only"], created_t=self.now(), updated_t=self.now(),
                  parent_id=a["intent_id"] if a["algo"] == "twap" else "")
        self.orders[cid] = o
        self.record("order_new", o.to_dict())          # journaled before it is sent
        return o

    # ------------------------------------------------------------ venue events
    def on_update(self, u: OrderUpdate) -> None:
        v = u.order
        o = self.orders.get(v.client_id)
        if o is None:
            log.warning("update for unknown order %s", v.client_id)
            return
        try:
            apply_update(o, v.status, max(o.filled_qty, v.filled_qty), v.avg_px or o.avg_px, u.t, v.reject_reason)
        except TransitionError as e:
            self.bus.publish(Alert("error", f"order {v.client_id}: {e}", u.t, "transition"))
            return
        o.fees = v.fees
        self.record("order_update", o.to_dict())
        a = self.algos.get(o.intent_id)
        if not a or a["child"] != o.client_id or not o.status.terminal:
            return
        a["child"] = None
        if o.status is OrderStatus.REJECTED:
            if "post-only" in (o.reject_reason or ""):
                a["reprices"] += 1
                a["next"] = "passive" if a["reprices"] <= self.cfg.passive_reprices else "cross"
            else:
                self._finish(a, f"rejected: {o.reject_reason}")
                return
        elif o.order_type is OrderType.MARKET:              # an IOC is over, filled or not
            if a["algo"] != "twap" or a["slices"] >= self.cfg.twap_slices:
                self._finish(a, "ioc done")
                return
            self._end_slice(a)
        elif o.status is OrderStatus.FILLED and a["algo"] == "twap" and a.get("slice_left", 0.0) <= 1e-12:
            self._end_slice(a)
        self._step(a)

    def _end_slice(self, a: dict) -> None:
        a["slice_left"] = 0.0
        a["slices"] += 1
        a["next_slice_t"] = a["created_t"] + a["slices"] * a["slice_ms"]

    def on_fill(self, f: Fill) -> None:
        if f.fill_id in self.seen_fills:
            return
        self.seen_fills.add(f.fill_id)
        self.record("fill", {"client_id": f.client_id, "symbol": f.symbol, "side": f.side.value, "qty": f.qty,
                             "px": f.px, "fee": f.fee, "liq": f.liquidity, "t": f.t, "fill_id": f.fill_id})
        self.pf.apply_fill(f)
        o = self.orders.get(f.client_id)
        if o:
            a = self.algos.get(o.intent_id)
            if a:
                a["done"] += f.qty
                if a["algo"] == "twap":
                    a["slice_left"] = max(0.0, a.get("slice_left", 0.0) - f.qty)

    def on_timer(self, ev: Timer) -> None:
        now = ev.t
        for a in list(self.algos.values()):
            if not a["active"]:
                continue
            cid = a["child"]
            if cid:
                o = self.orders.get(cid)
                timeout = self.cfg.passive_timeout_s * 1000
                if a["algo"] == "twap":
                    timeout = min(timeout, 0.6 * a["slice_ms"])
                if o and o.order_type is OrderType.LIMIT and not o.status.terminal and now - a["child_t"] >= timeout:
                    a["reprices"] += 1
                    a["next"] = "passive" if a["reprices"] <= self.cfg.passive_reprices else "cross"
                    self.venue.cancel(cid)
            else:
                self._step(a)

    def on_flatten(self, ev: Flatten) -> None:
        self.cancel_all(f"flatten: {ev.reason}")

    def cancel_all(self, why: str) -> None:
        for a in self.algos.values():
            if a["active"]:
                if a["child"]:
                    self.venue.cancel(a["child"])
                self._finish(a, why)

    # ------------------------------------------------------------ reconciliation
    def reconcile(self) -> dict:
        """Venue is the truth. Fix positions that drifted, cancel orders we don't know, close orders it lost."""
        now = self.now()
        report = {"positions": {}, "orphans": [], "lost": []}
        vpos = self.venue.positions()
        for sym in set(vpos) | {s for s, p in self.pf.positions.items() if p.qty}:
            mine, theirs = self.pf.qty(sym), vpos.get(sym, 0.0)
            lot = self.inst[sym].lot_size if sym in self.inst else 1e-9
            if abs(mine - theirs) > lot / 2:
                report["positions"][sym] = (mine, theirs)
                p = self.pf.pos(sym)
                px = self.pf.marks.get(sym, p.avg_px)
                if p.qty == 0:
                    p.avg_px = px
                p.qty = theirs
                self.record("position_fix", {"symbol": sym, "qty": theirs, "avg_px": p.avg_px})
        vopen = self.venue.open_orders()
        for cid, vo in vopen.items():
            mine = self.orders.get(cid)
            if mine is None or mine.status.terminal:
                report["orphans"].append(cid)
                self.venue.cancel(cid)
        for cid, o in self.orders.items():
            if not o.status.terminal and cid not in vopen:
                a = self.algos.get(o.intent_id)
                report["lost"].append(cid)
                try:
                    apply_update(o, OrderStatus.CANCELED, o.filled_qty, o.avg_px, now, "not on venue")
                except TransitionError:
                    pass
                if a and a["child"] == cid:
                    a["child"] = None
        self.ready = True
        self.record("reconcile", {k: (v if not isinstance(v, dict) else {s: list(x) for s, x in v.items()})
                                  for k, v in report.items()})
        if report["positions"] or report["orphans"] or report["lost"]:
            self.bus.publish(Alert("warn", f"reconciliation fixed: {report}", now, "recon"))
        return report

    # ------------------------------------------------------------ recovery
    def load(self, orders: Dict[str, dict], algos: Dict[str, dict], fills: set) -> None:
        self.orders = {c: Order.from_dict(o) for c, o in orders.items()}
        self.algos = algos
        self.seen_fills = set(fills)
        self.ready = False

"""Paper venue: a simulated exchange with maker/taker fees, slippage, market impact and latency.

Used both live (driven by real order books) and in backtests (driven by bars), so the same order logic is tested
in both. It keeps its own positions and cash like a real exchange would, which is what reconciliation checks.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from typing import Dict, List, Optional, Tuple

from ..config import ExecCfg
from ..core.bus import EventBus
from ..core.events import Bar, Book, Fill, Order, OrderStatus, OrderType, OrderUpdate, Side, Timer
from ..core.instruments import Instrument
from ..core.store import atomic_write_json
from ..oms.orders import apply_update

log = logging.getLogger("engine.venue.paper")


class PaperVenue:
    name = "paper"

    def __init__(self, cfg: ExecCfg, bus: EventBus, now, instruments: Dict[str, Instrument], cash: float,
                 state_path: Optional[str] = None, bar_mode: bool = False):
        self.cfg, self.bus, self.now, self.inst = cfg, bus, now, instruments
        self.state_path, self.bar_mode = state_path, bar_mode
        self.halt_dir = os.path.dirname(state_path) if state_path else None   # where the watchdog writes HALT
        self.orders: Dict[str, Order] = {}           # every id ever seen (idempotency)
        self.inflight: List[Tuple[int, str]] = []    # (arrival time, client id)
        self.resting: Dict[str, Order] = {}
        self.arrived: Dict[str, int] = {}           # when each order reached the book
        self.pos: Dict[str, float] = {}
        self.avg: Dict[str, float] = {}
        self.cash = cash
        self.books: Dict[str, Book] = {}
        self.fill_n = 0
        self.through = cfg.slippage_bps / 1e4        # a resting order fills once price trades this far through it
        if state_path and os.path.exists(state_path):
            self._load()
        bus.subscribe(Book, self.on_book)
        bus.subscribe(Bar, self.on_bar)
        bus.subscribe(Timer, self.on_timer)

    # ------------------------------------------------------------ interface
    def submit(self, order: Order) -> None:
        if order.client_id in self.orders:
            log.info("duplicate order %s ignored (idempotent)", order.client_id)
            return
        o = copy.deepcopy(order)
        self.orders[o.client_id] = o
        if self.halt_dir and not o.reduce_only and os.path.exists(os.path.join(self.halt_dir, "HALT")):
            self._update(o, OrderStatus.REJECTED, "halted by the external kill switch")
            return
        self.inflight.append((self.now() + self.cfg.latency_ms, o.client_id))
        self._save()

    def cancel(self, client_id: str) -> None:
        o = self.orders.get(client_id)
        if not o or o.status.terminal:
            return
        self.resting.pop(client_id, None)
        self.inflight = [(t, c) for t, c in self.inflight if c != client_id]
        self._update(o, OrderStatus.CANCELED, "canceled")

    def open_orders(self) -> Dict[str, Order]:
        return {c: copy.deepcopy(o) for c, o in self.orders.items() if not o.status.terminal}

    def positions(self) -> Dict[str, float]:
        return {s: q for s, q in self.pos.items() if abs(q) > 0}

    def balance(self) -> float:
        return self.cash

    def apply_funding(self, symbol: str, rate: float, mark: float) -> float:
        q = self.pos.get(symbol, 0.0)
        amt = -q * mark * rate
        self.cash += amt
        return amt

    # ------------------------------------------------------------ market events
    def on_timer(self, ev: Timer) -> None:
        self._arrivals()

    def on_book(self, b: Book) -> None:
        self.books[b.symbol] = b
        self._arrivals()
        for cid, o in list(self.resting.items()):
            if o.symbol != b.symbol or self.arrived.get(cid, 0) > b.t:
                continue
            if o.side is Side.BUY and b.ask <= o.limit_px * (1 - self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")
            elif o.side is Side.SELL and b.bid >= o.limit_px * (1 + self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")

    def on_bar(self, bar: Bar) -> None:
        """Bar mode (backtests): a resting limit fills if the candle traded through it."""
        if not self.bar_mode or not bar.closed:
            return
        for cid, o in list(self.resting.items()):
            if o.symbol != bar.symbol or self.arrived.get(cid, 0) > bar.t:
                continue                       # only candles that started after the order was resting count
            if o.side is Side.BUY and bar.l <= o.limit_px * (1 - self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")
            elif o.side is Side.SELL and bar.h >= o.limit_px * (1 + self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")

    # ------------------------------------------------------------ matching
    def _arrivals(self) -> None:
        """Orders reach the book after the latency, and only ever trade against a quote that is at least as new
        as their arrival (never against an older, stale quote)."""
        now = self.now()
        keep, due = [], []
        for t, c in self.inflight:
            o = self.orders.get(c)
            book = self.books.get(o.symbol) if o else None
            if t <= now and (book is None or book.t >= t):
                due.append((t, c))
            else:
                keep.append((t, c))
        if not due:
            return
        self.inflight = keep
        for t, cid in due:
            o = self.orders[cid]
            if not o.status.terminal:
                self.arrived[cid] = t
                self._arrive(o)

    def _arrive(self, o: Order) -> None:
        book = self.books.get(o.symbol)
        if book is None:
            self._update(o, OrderStatus.REJECTED, "no market data")
            return
        held = self.pos.get(o.symbol, 0.0)
        if o.reduce_only:
            if held == 0 or (held > 0) == (o.side is Side.BUY):
                self._update(o, OrderStatus.REJECTED, "reduce-only: nothing to reduce")
                return
            if o.qty > abs(held) + 1e-12:
                o.qty = abs(held)
        buy = o.side is Side.BUY
        touch = book.ask if buy else book.bid
        crosses = o.limit_px is not None and ((buy and o.limit_px >= book.ask) or (not buy and o.limit_px <= book.bid))
        if o.order_type is OrderType.LIMIT and o.post_only:
            if crosses:
                self._update(o, OrderStatus.REJECTED, "post-only would cross")
            else:
                self.resting[o.client_id] = o
                self._update(o, OrderStatus.NEW, "resting")
            return
        if o.order_type is OrderType.LIMIT and not crosses:
            self.resting[o.client_id] = o
            self._update(o, OrderStatus.NEW, "resting")
            return
        # taking liquidity: immediate-or-cancel with slippage and impact, never past the limit
        depth = book.ask_depth_usd if buy else book.bid_depth_usd
        notional = o.remaining * touch
        impact = self.cfg.impact_bps_per_depth * (notional / depth) if depth > 0 else 0.0
        px = touch * (1 + (1 if buy else -1) * (self.cfg.slippage_bps + impact) / 1e4)
        if o.limit_px is not None and ((buy and px > o.limit_px) or (not buy and px < o.limit_px)):
            self._update(o, OrderStatus.CANCELED, f"IOC: price {px:.6g} beyond limit {o.limit_px:.6g}")
            return
        self._fill(o, o.remaining, px, "taker")

    def _fill(self, o: Order, qty: float, px: float, liq: str) -> None:
        if qty <= 0:
            return
        fee_bps = self.cfg.maker_fee_bps if liq == "maker" else self.cfg.taker_fee_bps
        fee = qty * px * fee_bps / 1e4
        new_filled = o.filled_qty + qty
        avg = (o.avg_px * o.filled_qty + px * qty) / new_filled
        o.fees += fee
        status = OrderStatus.FILLED if new_filled >= o.qty - 1e-12 else OrderStatus.PARTIAL
        sgn = o.side.sign
        q0 = self.pos.get(o.symbol, 0.0)
        q1 = q0 + sgn * qty
        if q0 == 0 or (q0 > 0) == (sgn > 0):
            self.avg[o.symbol] = (self.avg.get(o.symbol, 0.0) * abs(q0) + px * qty) / abs(q1)
        else:
            closing = min(qty, abs(q0))
            self.cash += closing * (px - self.avg.get(o.symbol, px)) * (1 if q0 > 0 else -1)
            if abs(q1) > 1e-12 and (q1 > 0) != (q0 > 0):
                self.avg[o.symbol] = px
        self.pos[o.symbol] = q1 if abs(q1) > 1e-12 else 0.0
        self.cash -= fee
        self.fill_n += 1
        if status is OrderStatus.FILLED:
            self.resting.pop(o.client_id, None)
        apply_update(o, status, new_filled, avg, self.now())
        self._save()
        self.bus.publish(Fill(o.client_id, o.symbol, o.side, qty, px, fee, liq, self.now(),
                              fill_id=f"{o.client_id}#{self.fill_n}"))
        self.bus.publish(OrderUpdate(copy.deepcopy(o), self.now(), liq))

    def _update(self, o: Order, status: OrderStatus, note: str) -> None:
        apply_update(o, status, o.filled_qty, o.avg_px, self.now(),
                     reason=note if status in (OrderStatus.REJECTED, OrderStatus.CANCELED) else "")
        self._save()
        self.bus.publish(OrderUpdate(copy.deepcopy(o), self.now(), note))

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        if not self.state_path:
            return
        live = {c: o.to_dict() for c, o in self.orders.items() if not o.status.terminal}
        atomic_write_json(self.state_path, {
            "cash": self.cash, "pos": self.pos, "avg": self.avg, "fill_n": self.fill_n,
            "orders": live, "seen": [c for c in self.orders][-5000:],
            "arrived": {c: self.arrived[c] for c in live if c in self.arrived},
            "inflight": self.inflight, "resting": list(self.resting)})

    def _load(self) -> None:
        with open(self.state_path) as f:
            d = json.load(f)
        self.cash, self.pos, self.avg, self.fill_n = d["cash"], d["pos"], d["avg"], d.get("fill_n", 0)
        self.orders = {c: Order.from_dict(o) for c, o in d.get("orders", {}).items()}
        for c in d.get("seen", []):
            if c not in self.orders:      # remember old ids so they stay idempotent after a restart
                self.orders[c] = Order(c, "", "", Side.BUY, 0.0, OrderType.LIMIT, status=OrderStatus.CANCELED)
        self.inflight = [tuple(x) for x in d.get("inflight", [])]
        self.resting = {c: self.orders[c] for c in d.get("resting", []) if c in self.orders}
        self.arrived = {c: int(t) for c, t in d.get("arrived", {}).items()}

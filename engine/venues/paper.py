"""Paper venue: a simulated exchange with maker/taker fees, slippage, market impact, latency and queue position.

Used both live (driven by real order books and trades) and in backtests (driven by bars), so the same order logic
is tested in both. It keeps its own positions and cash like a real exchange would, which is what reconciliation
checks. Money and sizes are exact Decimals.

Fill rules (all chosen to be pessimistic rather than flattering):
- An order reaches the book `latency_ms` after it was sent, and only ever trades against a quote at least as new
  as its arrival.
- A taking order pays the touch plus slippage plus impact (bigger when the order is big against the depth),
  never past its limit; what can't trade is EXPIRED (IOC).
- A resting order joins the back of the queue at its price: it fills only after the size that was in front of it
  has traded at that price, or when the market trades through its price.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from ..config import ExecCfg
from ..core.bus import EventBus
from ..core.events import Bar, Book, Fill, Order, OrderStatus, OrderType, OrderUpdate, Side, Timer, Trade
from ..core.instruments import Instrument
from ..core.num import BPS, D, ZERO
from ..core.store import atomic_write_json
from ..oms.orders import apply_update

log = logging.getLogger("engine.venue.paper")
INF = Decimal("Infinity")


class PaperVenue:
    name = "paper"

    def __init__(self, cfg: ExecCfg, bus: EventBus, now, instruments: Dict[str, Instrument], cash,
                 state_path: Optional[str] = None, bar_mode: bool = False):
        self.cfg, self.bus, self.now, self.inst = cfg, bus, now, instruments
        self.state_path, self.bar_mode = state_path, bar_mode
        self.halt_dir = os.path.dirname(state_path) if state_path else None   # where the watchdog writes HALT
        self.orders: Dict[str, Order] = {}           # every id ever seen (idempotency)
        self.inflight: List[Tuple[int, str]] = []    # (arrival time, client id)
        self.resting: Dict[str, Order] = {}
        self.arrived: Dict[str, int] = {}           # when each order reached the book
        self.queue: Dict[str, Decimal] = {}          # size still ahead of each resting order at its price
        self.pos: Dict[str, Decimal] = {}
        self.avg: Dict[str, Decimal] = {}
        self.cash = D(cash)
        self.closed: List[list] = []                 # [t, symbol, pnl after fees] per reducing fill (watchdog reads)
        self.books: Dict[str, Book] = {}
        self.fill_n = 0
        self.through = D(cfg.slippage_bps) * BPS      # trading this far through a resting price always fills it
        self._halt_seen = 0.0
        if state_path and os.path.exists(state_path):
            self._load()
        bus.subscribe(Book, self.on_book)
        bus.subscribe(Bar, self.on_bar)
        bus.subscribe(Trade, self.on_trade)
        bus.subscribe(Timer, self.on_timer)
        self._check_halt()

    # ------------------------------------------------------------ interface
    def submit(self, order: Order) -> None:
        if order.client_id in self.orders:
            log.info("duplicate order %s ignored (idempotent)", order.client_id)
            return
        o = copy.deepcopy(order)
        o.status = OrderStatus.SENT
        self.orders[o.client_id] = o
        halt = self._halt()
        if halt is not None and not o.reduce_only:
            self._update(o, OrderStatus.REJECTED, "halted by the external kill switch")
            return
        self.inflight.append((self.now() + self.cfg.latency_ms, o.client_id))
        self._save()

    def cancel(self, client_id: str, why: str = "canceled") -> None:
        o = self.orders.get(client_id)
        if not o or o.status.terminal:
            return
        self.resting.pop(client_id, None)
        self.queue.pop(client_id, None)
        self.inflight = [(t, c) for t, c in self.inflight if c != client_id]
        self._update(o, OrderStatus.CANCELED, why)

    def cancel_all(self, why: str, keep_reduce_only: bool = False) -> int:
        n = 0
        for c, o in list(self.orders.items()):
            if not o.status.terminal and not (keep_reduce_only and o.reduce_only):
                self.cancel(c, why)
                n += 1
        return n

    def open_orders(self) -> Dict[str, Order]:
        return {c: copy.deepcopy(o) for c, o in self.orders.items() if not o.status.terminal}

    def order_status(self, client_id: str) -> Optional[Order]:
        o = self.orders.get(client_id)
        return copy.deepcopy(o) if o else None

    def positions(self) -> Dict[str, Decimal]:
        return {s: D(q) for s, q in self.pos.items() if q != 0}

    def balance(self) -> Decimal:
        return self.cash

    def apply_funding(self, symbol: str, rate: float, mark: float) -> Decimal:
        q = D(self.pos.get(symbol, ZERO))
        amt = -q * D(mark) * D(rate)
        self.cash += amt
        return amt

    # ------------------------------------------------------------ kill switch files
    def _halt(self) -> Optional[dict]:
        if not self.halt_dir:
            return None
        p = os.path.join(self.halt_dir, "HALT")
        if not os.path.exists(p):
            return None
        try:
            with open(p) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {"reason": "unreadable HALT file", "kind": "manual", "cancel_all": True}   # fail closed

    def _check_halt(self) -> None:
        """A HALT that asks to cancel everything (orphan guard, kill switch) empties the book of our orders."""
        h = self._halt()
        if h and h.get("cancel_all") and h.get("t", 0) != self._halt_seen:
            n = self.cancel_all(f"external kill switch: {h.get('reason', '')}", keep_reduce_only=True)
            self._halt_seen = h.get("t", 0)
            if n:
                log.warning("kill switch canceled %d open orders", n)

    # ------------------------------------------------------------ market events
    def on_timer(self, ev: Timer) -> None:
        self._check_halt()
        self._arrivals()

    def on_book(self, b: Book) -> None:
        self.books[b.symbol] = b
        self._arrivals()
        ask, bid = D(b.ask), D(b.bid)
        for cid, o in list(self.resting.items()):
            if o.symbol != b.symbol or self.arrived.get(cid, 0) > b.t:
                continue
            if o.side is Side.BUY and ask <= o.limit_px * (1 - self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")
            elif o.side is Side.SELL and bid >= o.limit_px * (1 + self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")

    def on_trade(self, tr: Trade) -> None:
        """Queue position: trades at our price eat the queue in front of us first; trading through our price
        fills us completely."""
        px, sz = D(tr.px), D(tr.sz)
        for cid, o in list(self.resting.items()):
            if o.symbol != tr.symbol or self.arrived.get(cid, 0) > tr.t:
                continue
            buy = o.side is Side.BUY
            if (buy and px < o.limit_px) or (not buy and px > o.limit_px):
                self._fill(o, o.remaining, o.limit_px, "maker")
            elif px == o.limit_px:
                ahead = self.queue.get(cid, ZERO)
                left = ahead - sz
                if left < 0:
                    self._fill(o, min(o.remaining, -left), o.limit_px, "maker")
                    left = ZERO
                if not o.status.terminal:
                    self.queue[cid] = left

    def on_bar(self, bar: Bar) -> None:
        """Bar mode (backtests): a resting limit fills if the candle traded through it."""
        if not self.bar_mode or not bar.closed:
            return
        lo, hi = D(bar.l), D(bar.h)
        for cid, o in list(self.resting.items()):
            if o.symbol != bar.symbol or self.arrived.get(cid, 0) > bar.t:
                continue                       # only candles that started after the order was resting count
            if o.side is Side.BUY and lo <= o.limit_px * (1 - self.through):
                self._fill(o, o.remaining, o.limit_px, "maker")
            elif o.side is Side.SELL and hi >= o.limit_px * (1 + self.through):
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

    @staticmethod
    def _queue_ahead(book: Book, side: Side, px: Decimal) -> Decimal:
        """Size resting at our price when we join. A price better than the touch starts a new level (nothing
        ahead); a price deeper than the levels we can see gets an infinite queue (fills only on trade-through)."""
        levels = book.bids if side is Side.BUY else book.asks
        best = D(book.bid if side is Side.BUY else book.ask)
        if (side is Side.BUY and px > best) or (side is Side.SELL and px < best):
            return ZERO
        for lpx, lsz in levels:
            if D(lpx) == px:
                return D(lsz)
        return INF

    def _arrive(self, o: Order) -> None:
        book = self.books.get(o.symbol)
        if book is None:
            self._update(o, OrderStatus.REJECTED, "no market data")
            return
        held = D(self.pos.get(o.symbol, ZERO))
        if o.reduce_only:
            if held == 0 or (held > 0) == (o.side is Side.BUY):
                self._update(o, OrderStatus.REJECTED, "reduce-only: nothing to reduce")
                return
            if o.qty > abs(held):
                o.qty = abs(held)
        buy = o.side is Side.BUY
        ask, bid = D(book.ask), D(book.bid)
        touch = ask if buy else bid
        crosses = o.limit_px is not None and ((buy and o.limit_px >= ask) or (not buy and o.limit_px <= bid))
        if o.order_type is OrderType.LIMIT and (o.post_only or not crosses):
            if crosses:
                self._update(o, OrderStatus.REJECTED, "post-only would cross")
                return
            self.resting[o.client_id] = o
            self.queue[o.client_id] = self._queue_ahead(book, o.side, o.limit_px)
            self._update(o, OrderStatus.ACK, "resting")
            return
        # taking liquidity: immediate-or-cancel with slippage and impact, never past the limit
        depth = book.ask_depth_usd if buy else book.bid_depth_usd
        notional = float(o.remaining * touch)
        impact = self.cfg.impact_bps_per_depth * (notional / depth) if depth > 0 else 0.0
        px = touch * (1 + (1 if buy else -1) * D(self.cfg.slippage_bps + impact) * BPS)
        if o.limit_px is not None and ((buy and px > o.limit_px) or (not buy and px < o.limit_px)):
            self._update(o, OrderStatus.EXPIRED, f"IOC: price {px:.6g} beyond limit {o.limit_px:.6g}")
            return
        self._fill(o, o.remaining, px, "taker")

    def _fill(self, o: Order, qty: Decimal, px: Decimal, liq: str) -> None:
        if qty <= 0:
            return
        fee_bps = self.cfg.maker_fee_bps if liq == "maker" else self.cfg.taker_fee_bps
        fee = qty * px * D(fee_bps) * BPS
        new_filled = o.filled_qty + qty
        avg = (o.avg_px * o.filled_qty + px * qty) / new_filled
        o.fees += fee
        status = OrderStatus.FILLED if new_filled == o.qty else OrderStatus.PARTIAL_FILL
        sgn = o.side.sign
        q0 = D(self.pos.get(o.symbol, ZERO))
        q1 = q0 + sgn * qty
        if q0 == 0 or (q0 > 0) == (sgn > 0):
            self.avg[o.symbol] = (D(self.avg.get(o.symbol, ZERO)) * abs(q0) + px * qty) / abs(q1)
        else:
            closing = min(qty, abs(q0))
            pnl = closing * (px - D(self.avg.get(o.symbol, px))) * (1 if q0 > 0 else -1)
            self.cash += pnl
            self.closed = (self.closed + [[self.now(), o.symbol, str(pnl - fee)]])[-500:]
            if q1 != 0 and (q1 > 0) != (q0 > 0):
                self.avg[o.symbol] = px
        self.pos[o.symbol] = q1
        self.cash -= fee
        self.fill_n += 1
        if status is OrderStatus.FILLED:
            self.resting.pop(o.client_id, None)
            self.queue.pop(o.client_id, None)
        apply_update(o, status, new_filled, avg, self.now())
        self._save()
        self.bus.publish(Fill(o.client_id, o.symbol, o.side, qty, px, fee, liq, self.now(),
                              fill_id=f"{o.client_id}#{self.fill_n}"))
        self.bus.publish(OrderUpdate(copy.deepcopy(o), self.now(), liq))

    def _update(self, o: Order, status: OrderStatus, note: str) -> None:
        apply_update(o, status, o.filled_qty, o.avg_px, self.now(),
                     reason=note if status in (OrderStatus.REJECTED, OrderStatus.CANCELED, OrderStatus.EXPIRED) else "")
        self._save()
        self.bus.publish(OrderUpdate(copy.deepcopy(o), self.now(), note))

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        if not self.state_path:
            return
        live = {c: o.to_dict() for c, o in self.orders.items() if not o.status.terminal}
        atomic_write_json(self.state_path, {
            "cash": str(self.cash), "pos": {s: str(q) for s, q in self.pos.items()},
            "avg": {s: str(q) for s, q in self.avg.items()}, "fill_n": self.fill_n, "closed": self.closed,
            "orders": live, "seen": [c for c in self.orders][-5000:],
            "arrived": {c: self.arrived[c] for c in live if c in self.arrived},
            "queue": {c: str(self.queue[c]) for c in live if c in self.queue},
            "inflight": self.inflight, "resting": list(self.resting)})

    def _load(self) -> None:
        with open(self.state_path) as f:
            d = json.load(f)
        self.cash = D(d["cash"])
        self.pos = {s: D(q) for s, q in d["pos"].items()}
        self.avg = {s: D(q) for s, q in d["avg"].items()}
        self.fill_n, self.closed = d.get("fill_n", 0), d.get("closed", [])
        self.orders = {c: Order.from_dict(o) for c, o in d.get("orders", {}).items()}
        for c in d.get("seen", []):
            if c not in self.orders:      # remember old ids so they stay idempotent after a restart
                self.orders[c] = Order(c, "", "", Side.BUY, 0, OrderType.LIMIT, status=OrderStatus.CANCELED)
        self.inflight = [tuple(x) for x in d.get("inflight", [])]
        self.resting = {c: self.orders[c] for c in d.get("resting", []) if c in self.orders}
        self.arrived = {c: int(t) for c, t in d.get("arrived", {}).items()}
        self.queue = {c: Decimal(q) for c, q in d.get("queue", {}).items()}

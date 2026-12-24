"""The risk engine: the last word before anything reaches the order system.

Every intent is checked against hard limits and either rejected, shrunk, or passed, with the reasons logged.
It also watches equity: a daily drawdown or a drawdown from the peak trips a kill switch that cancels orders,
flattens positions and blocks new risk.
"""
from __future__ import annotations

import logging
from collections import deque
from typing import Callable, Deque, Dict, Optional

from ..config import EngineCfg
from ..core.bus import EventBus
from ..core.events import Alert, Book, DataGap, EquityMark, Flatten, OrderIntent, RiskDecision
from ..core.instruments import Instrument, SizeError
from ..core.portfolio import Portfolio
from ..signals.features import correlation, log_returns
from ..signals.history import HistoryView

log = logging.getLogger("engine.risk")
DAY = 86_400_000


def walk_book(levels, qty: float):
    """Average price for taking `qty` from these levels [(px, size)] best first, or None if they can't fill it."""
    left, cost = qty, 0.0
    for px, sz in levels:
        take = min(left, sz)
        cost += take * px
        left -= take
        if left <= 1e-12:
            return cost / qty
    return None


class RiskEngine:
    def __init__(self, cfg: EngineCfg, bus: EventBus, pf: Portfolio, instruments: Dict[str, Instrument],
                 view: HistoryView, now: Callable[[], int], approve: Callable[[OrderIntent, float], None],
                 record: Optional[Callable[[str, dict], None]] = None,
                 paused: Optional[Callable[[str], str]] = None):
        self.cfg, self.bus, self.pf, self.inst, self.view, self.now = cfg, bus, pf, instruments, view, now
        self.paused = paused or (lambda market: "")   # owner's pause switch per market type (Telegram)
        self.approve = approve                     # -> OMS.submit
        self.record = record or (lambda kind, data: None)
        self.books: Dict[str, Book] = {}
        self.last_data: Dict[str, int] = {}
        self.sent: Deque[int] = deque()
        self.state = {"day": None, "day_start_equity": None, "peak": None, "kill": None, "kill_until": 0}
        self.open_gaps: Dict[str, int] = {}        # symbol -> start of a data gap that couldn't be filled
        bus.subscribe(Book, self.on_book)
        bus.subscribe(EquityMark, self.on_equity)
        bus.subscribe(DataGap, self.on_gap)

    # ------------------------------------------------------------ market data
    def on_book(self, b: Book) -> None:
        self.books[b.symbol] = b
        self.last_data[b.symbol] = b.t

    def on_gap(self, g: DataGap) -> None:
        if g.filled:
            self.open_gaps.pop(g.symbol, None)
        else:
            self.open_gaps[g.symbol] = g.start

    def touch(self, symbol: str, t: int) -> None:
        """Any fresh data for the symbol (bars count too)."""
        self.last_data[symbol] = max(self.last_data.get(symbol, 0), t)

    # ------------------------------------------------------------ kill switch
    def on_equity(self, m: EquityMark) -> None:
        r, s = self.cfg.risk, self.state
        day = (m.t - r.day_start_hour_utc * 3_600_000) // DAY
        if s["day"] != day:
            s["day"], s["day_start_equity"] = day, m.equity
            if s["kill"] == "daily" and m.t >= s["kill_until"]:
                s["kill"] = None
                self._alert("info", "daily loss limit reset: trading allowed again", "kill")
            self.record("risk_state", dict(s))
        s["peak"] = max(s["peak"] or m.equity, m.equity)
        if s["kill"]:
            return
        if m.equity <= s["day_start_equity"] * (1 - r.daily_dd_kill):
            self._trip("daily", m, f"down {100 * (1 - m.equity / s['day_start_equity']):.1f}% today "
                                   f"(limit {100 * r.daily_dd_kill:.0f}%)",
                       until=((day + 1) * DAY) + r.day_start_hour_utc * 3_600_000)
        elif m.equity <= s["peak"] * (1 - r.max_dd_kill):
            self._trip("max_dd", m, f"down {100 * (1 - m.equity / s['peak']):.1f}% from the peak "
                                    f"(limit {100 * r.max_dd_kill:.0f}%) - needs a manual reset", until=0)

    def _trip(self, kind: str, m: EquityMark, why: str, until: int) -> None:
        self.state.update(kill=kind, kill_until=until)
        self.record("risk_state", dict(self.state))
        self._alert("critical", f"KILL SWITCH ({kind}): {why}. Cancelling orders and closing all positions.", "kill")
        self.bus.publish(Flatten(reason=why, t=m.t))

    def reset_kill(self) -> None:
        self.state.update(kill=None, kill_until=0, peak=None)
        self.record("risk_state", dict(self.state))

    def _alert(self, level: str, text: str, key: str) -> None:
        self.bus.publish(Alert(level, text, self.now(), key))

    # ------------------------------------------------------------ pre-trade checks
    def check(self, intent: OrderIntent) -> RiskDecision:
        """Veto, shrink or pass. Limits are computed on float estimates; the size that leaves is rounded down to
        the exchange's lot as an exact Decimal, so a cap can only ever make the order smaller."""
        r = self.cfg.risk
        now = self.now()
        reasons = []
        qty = float(intent.qty)
        sym = intent.symbol
        inst = self.inst.get(sym)
        px = self.pf.marks.get(sym)
        book = self.books.get(sym)
        eq = self.pf.equity()
        dec = lambda ok, q=0: RiskDecision(intent.intent_id, sym, ok, q, reasons, now)

        if inst is None or not px:
            reasons.append("no instrument or price")
            return dec(False)
        cur_d = self.pf.qty(sym)
        cur = float(cur_d)
        reduces = cur_d != 0 and (cur_d > 0) != (intent.side.sign > 0) and intent.qty <= abs(cur_d)
        if intent.reduce_only and not reduces:
            reasons.append("reduce-only order would increase the position")
            return dec(False)
        if self.state["kill"] and not reduces:
            reasons.append(f"kill switch active ({self.state['kill']})")
            return dec(False)
        why_paused = self.paused(inst.market)
        if why_paused and not reduces:
            reasons.append(f"{inst.market} paused by the owner ({why_paused})")
            return dec(False)
        age = (now - self.last_data.get(sym, 0)) / 1000
        if age > r.stale_after_s and not reduces:
            reasons.append(f"market data stale ({age:.0f}s old)")
            return dec(False)
        if sym in self.open_gaps and not reduces:
            reasons.append("gap in market data that couldn't be filled")
            return dec(False)
        while self.sent and now - self.sent[0] > 60_000:
            self.sent.popleft()
        if len(self.sent) >= r.max_orders_per_min and not reduces:
            reasons.append("order rate limit")
            return dec(False)
        if book is not None:
            lag = book.rt - book.t
            if lag > r.max_latency_ms and not reduces:
                reasons.append(f"feed latency {lag}ms > {r.max_latency_ms}ms")
                return dec(False)
            if book.spread_bps > r.max_spread_bps and not reduces:
                reasons.append(f"spread {book.spread_bps:.1f}bps > {r.max_spread_bps}")
                return dec(False)
            depth = book.ask_depth_usd if intent.side.sign > 0 else book.bid_depth_usd
            if depth and depth < r.min_depth_mult * qty * px and not reduces:
                reasons.append(f"thin book: {depth:,.0f}$ resting < {r.min_depth_mult}x order {qty * px:,.0f}$")
                return dec(False)
            levels = book.asks if intent.side.sign > 0 else book.bids
            if len(levels) >= 2 and not reduces:             # a real multi-level book: price the worst case
                avg = walk_book(levels[:5], qty)
                if avg is None:
                    reasons.append(f"top {min(5, len(levels))} levels can't absorb {qty:.6g}")
                    return dec(False)
                slip = (avg - book.mid) / book.mid * 1e4 * intent.side.sign
                if intent.expected_edge_bps > 0 and slip > intent.expected_edge_bps:
                    reasons.append(f"crossing now costs {slip:.1f}bps > expected edge {intent.expected_edge_bps:.1f}bps")
                    return dec(False)
            px = book.ask if intent.side.sign > 0 else book.bid

        if not reduces and eq > 0:
            sign = intent.side.sign
            # 1) per asset
            after = (cur + sign * qty) * px
            cap = r.max_asset_frac * eq
            if abs(after) > cap:
                lim = cap / px
                allowed = max(0.0, (lim - abs(cur)) if cur * sign >= 0 else (abs(cur) + lim))
                reasons.append(f"asset cap {r.max_asset_frac:.1f}x: {qty:.6g} -> {allowed:.6g}")
                qty = min(qty, allowed)
            # 2) sector
            sector = inst.sector
            sec_gross = sum(abs(self.pf.exposure(s)) for s in self.pf.positions
                            if s != sym and self.inst.get(s) and self.inst[s].sector == sector)
            room = r.max_sector_frac * eq - sec_gross - abs(cur * px)
            if qty * px > room + 1e-9:
                reasons.append(f"sector {sector} cap {r.max_sector_frac:.1f}x")
                qty = max(0.0, room / px)
            # 3) gross
            room = r.max_gross * eq - self.pf.gross_exposure()
            if qty * px > room + 1e-9:
                reasons.append(f"gross cap {r.max_gross:.1f}x")
                qty = max(0.0, room / px)
            # 4) net (long minus short)
            net = self.pf.net_exposure()
            room = r.max_net * eq - net * sign
            if qty * px > room + 1e-9:
                reasons.append(f"net exposure cap {r.max_net:.1f}x")
                qty = max(0.0, room / px)
            # 5) correlated, same-direction exposure: count first (if set), then size
            if r.max_corr_same_dir and not cur:
                peers = self._correlated_peers(sym, sign)
                if len(peers) >= r.max_corr_same_dir:
                    reasons.append(f"already {len(peers)} same-direction position(s) in correlated assets "
                                   f"({', '.join(peers)}), limit {r.max_corr_same_dir}")
                    return dec(False)
            clus = self._cluster_exposure(sym, sign)
            room = r.max_corr_cluster * eq - clus
            if qty * px > room + 1e-9:
                reasons.append(f"correlated exposure cap {r.max_corr_cluster:.1f}x (already {clus / eq:.2f}x)")
                qty = max(0.0, room / px)

        try:
            out = intent.qty if reduces else inst.check(qty, px)
            if not reduces:
                out = min(out, inst.round_qty(intent.qty))
        except SizeError as e:
            reasons.append(str(e))
            return dec(False)
        self.sent.append(now)
        if not reasons:
            reasons.append("ok")
        return dec(True, out)

    def _correlated_peers(self, sym: str, sign: int) -> list:
        """Other symbols holding a same-direction position and correlated above the threshold with `sym`."""
        r = self.cfg.risk
        tf = self.cfg.strategy.tf
        base = log_returns(self.view.closes(sym, tf, r.corr_window + 1))
        out = []
        for s, p in self.pf.positions.items():
            if s == sym or not p.qty or (p.qty > 0) != (sign > 0):
                continue
            c = correlation(base, log_returns(self.view.closes(s, tf, r.corr_window + 1)))
            if c is not None and c >= r.corr_threshold:
                out.append(s)
        return sorted(out)

    def _cluster_exposure(self, sym: str, sign: int) -> float:
        """Exposure in the same direction in assets correlated above the threshold (including this one)."""
        r = self.cfg.risk
        tf = self.cfg.strategy.tf
        base = log_returns(self.view.closes(sym, tf, r.corr_window + 1))
        total = 0.0
        for s, p in self.pf.positions.items():
            if not p.qty or (p.qty > 0) != (sign > 0):
                continue
            if s == sym:
                total += abs(self.pf.exposure(s))
                continue
            c = correlation(base, log_returns(self.view.closes(s, tf, r.corr_window + 1)))
            if c is not None and c >= r.corr_threshold:
                total += abs(self.pf.exposure(s)) * c
        return total

    def submit(self, intent: OrderIntent) -> RiskDecision:
        d = self.check(intent)
        self.bus.publish(d)
        if d.approved:
            self.approve(intent, d.qty)
        return d

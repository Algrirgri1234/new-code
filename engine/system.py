"""Wires the packages together. Backtest and live paper trading build the exact same system; only the clock,
the data source and the venue's market-data mode differ."""
from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional

from .config import EngineCfg
from .core.bus import EventBus
from .core.events import Bar, Book, EquityMark, Trade
from .core.instruments import Instrument
from .core.portfolio import Portfolio
from .obs.alerts import AlertSink
from .obs.audit import AuditLog
from .obs.trades import TradeNotifier
from .oms.oms import OMS
from .risk.limits import RiskEngine
from .risk.portfolio import PortfolioConstructor
from .signals.engine import SignalEngine
from .signals.micro import FeatureStore
from .signals.regime import LiquidityMonitor
from .signals.history import HistoryView
from .signals.trend import TrendStrategy
from .venues.paper import PaperVenue

log = logging.getLogger("engine.system")


def round_trip_cost_bps(cfg: EngineCfg) -> float:
    """Worst case: cross the spread both ways (taker fee + slippage, in and out)."""
    return 2 * (cfg.exec.taker_fee_bps + cfg.exec.slippage_bps)


class System:
    def __init__(self, cfg: EngineCfg, now: Callable[[], int], instruments: Dict[str, Instrument], symbols: List[str],
                 record: Optional[Callable[[str, dict], None]] = None, audit_dir: Optional[str] = None,
                 audit_memory: bool = False, venue_state: Optional[str] = None, bar_mode: bool = False,
                 force_algo: Optional[str] = None, alert_send=None, raise_errors: bool = False, venue=None,
                 paused: Optional[Callable[[str], str]] = None):
        self.cfg, self.now = cfg, now
        self.symbols = [s for s in symbols if s in instruments]
        self.inst = instruments
        self.bus = EventBus(raise_errors=raise_errors)
        self.view = HistoryView(now, maxlen=max(800, cfg.strategy.warmup_bars + max(cfg.strategy.lookbacks) + 50))
        self.pf = Portfolio(cash=cfg.equity)
        self.record = record or (lambda kind, data: None)
        self.venue = venue or PaperVenue(cfg.exec, self.bus, now, instruments, cash=cfg.equity,
                                         state_path=venue_state, bar_mode=bar_mode)
        # risk engine and OMS reference each other through callbacks only
        self.risk = RiskEngine(cfg, self.bus, self.pf, instruments, self.view, now,
                               approve=lambda intent, qty: self.oms.submit(intent, qty), record=self._rec,
                               paused=paused)
        self.oms = OMS(cfg.exec, self.bus, now, self.venue, instruments, self.pf, self.risk.books, record=self._rec,
                       force_algo=force_algo)
        self.liquidity = LiquidityMonitor()
        self.features = FeatureStore()
        self.strategy = TrendStrategy(cfg.strategy, round_trip_cost_bps(cfg), shocked=self.liquidity.shocked)
        self.signals = SignalEngine(self.bus, self.view, [self.strategy], self.symbols, cfg.strategy.tf)
        self.portfolio = PortfolioConstructor(cfg, self.bus, self.pf, self.view, instruments,
                                              pending_qty=self.oms.pending_qty, submit=self.risk.submit)
        self.audit = AuditLog(self.bus, audit_dir, keep_in_memory=audit_memory)
        self.alerts = AlertSink(self.bus, cfg.telegram_token, cfg.telegram_chat, send=alert_send)
        self.trades = TradeNotifier(self.bus, now, self.pf.equity, lambda s: float(self.pf.qty(s)))
        self.bus.subscribe(Bar, self._on_bar)
        self.bus.subscribe(Book, self._on_book)
        self.bus.subscribe(Trade, self._on_trade)

    def _rec(self, kind: str, data: dict) -> None:
        self.record(kind, data)

    def _on_bar(self, b: Bar) -> None:
        if b.closed and b.symbol in self.inst:
            self.pf.mark(b.symbol, b.c)
            self.risk.touch(b.symbol, b.t_close)

    def _on_book(self, b: Book) -> None:
        if b.symbol in self.inst and b.mid > 0:
            self.pf.mark(b.symbol, b.mid)
            if b.source != "bt":                    # synthetic backtest books say nothing about liquidity
                self.liquidity.on_book(b.symbol, b.spread_bps, b.bid_depth_usd + b.ask_depth_usd)
                self.features.on_book(b.symbol, b.rt, b.bids, b.asks)

    def _on_trade(self, tr: Trade) -> None:
        if tr.symbol in self.inst:
            self.features.on_trade(tr.symbol, tr.rt, tr.sz, tr.side)

    def mark_equity(self, t: int) -> float:
        eq = self.pf.equity()
        self.bus.publish(EquityMark(t, eq))
        return eq

    def maybe_rebalance(self, now: int, wait_ms: int = 60_000) -> list:
        t = self.portfolio.ready(now, wait_ms)
        if t is None:
            return []
        return self.portfolio.rebalance(t)

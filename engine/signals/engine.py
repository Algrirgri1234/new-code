"""Runs strategies on every closed bar and publishes their Signals. Knows nothing about orders or venues."""
from __future__ import annotations

import logging
from typing import Dict, List

from ..core.bus import EventBus
from ..core.events import Bar, Signal
from .history import HistoryView

log = logging.getLogger("engine.signals")


class SignalEngine:
    def __init__(self, bus: EventBus, view: HistoryView, strategies: List, symbols: List[str], tf: str):
        self.bus, self.view, self.strategies, self.symbols, self.tf = bus, view, strategies, set(symbols), tf
        self.latest: Dict[str, Signal] = {}
        bus.subscribe(Bar, self.on_bar)

    def on_bar(self, bar: Bar) -> None:
        if not bar.closed or bar.tf != self.tf or bar.symbol not in self.symbols:
            return
        self.view.add(bar)
        t = bar.t_close
        for strat in self.strategies:
            sig = strat.on_close(bar.symbol, self.view, t)
            self.latest[bar.symbol] = sig
            self.bus.publish(sig)

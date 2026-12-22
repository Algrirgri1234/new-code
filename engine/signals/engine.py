"""Runs strategies on every closed bar and publishes their Signals. Knows nothing about orders or venues.
With more than one strategy, each one's signal is published as a component (audited) and the combiner's result
is the one the portfolio trades."""
from __future__ import annotations

import logging
from typing import Dict, List

from ..core.bus import EventBus
from ..core.events import Bar, Signal
from .combiner import combine
from .history import HistoryView

log = logging.getLogger("engine.signals")


class SignalEngine:
    def __init__(self, bus: EventBus, view: HistoryView, strategies: List, symbols: List[str], tf: str,
                 weights: Dict[str, float] = None, corr: Dict = None):
        self.bus, self.view, self.strategies, self.symbols, self.tf = bus, view, strategies, set(symbols), tf
        self.weights, self.corr = weights or {}, corr or {}
        self.latest: Dict[str, Signal] = {}
        bus.subscribe(Bar, self.on_bar)

    def on_bar(self, bar: Bar) -> None:
        if not bar.closed or bar.tf != self.tf or bar.symbol not in self.symbols:
            return
        self.view.add(bar)
        t = bar.t_close
        sigs = [strat.on_close(bar.symbol, self.view, t) for strat in self.strategies]
        if len(sigs) == 1:
            out = sigs[0]
        else:
            for sg in sigs:
                sg.component = True
                self.bus.publish(sg)
            out = combine(sigs, self.weights, self.corr)
        self.latest[bar.symbol] = out
        self.bus.publish(out)

"""Turns streaming candle updates into final closed bars, and finds and fills holes in the data."""
from __future__ import annotations

import logging
from typing import Callable, Dict, List, Optional, Tuple

from ..core.events import TF_MS, Bar, DataGap

log = logging.getLogger("engine.data.feed")


def find_gaps(bars: List[Bar], step: int, start: Optional[int] = None, end: Optional[int] = None) -> List[Tuple[int, int]]:
    """Missing open times as (first_missing, last_missing) ranges. `end` is exclusive."""
    gaps = []
    expect = start if start is not None else (bars[0].t if bars else None)
    if expect is None:
        return gaps
    for b in bars:
        if b.t < expect:
            continue
        if b.t > expect:
            gaps.append((expect, b.t - step))
        expect = b.t + step
    if end is not None and expect < end:
        gaps.append((expect, end - step))
    return gaps


class BarAssembler:
    """Live candles arrive as repeated updates of the open candle. A candle is final when the next one starts
    (or its close time has passed). Closed candles are always re-read from REST, so what the strategy sees matches
    history exactly; candles that the stream skipped are backfilled and reported as a DataGap."""

    def __init__(self, tf: str, backfill: Callable[[str, str, int, int], List[Bar]],
                 on_closed: Callable[[Bar], None], on_gap: Callable[[DataGap], None], grace_ms: int = 5_000):
        self.tf, self.step = tf, TF_MS[tf]
        self.backfill, self.on_closed, self.on_gap = backfill, on_closed, on_gap
        self.grace_ms = grace_ms
        self.last_closed: Dict[str, int] = {}     # open time of the last closed bar handed out
        self.current: Dict[str, Bar] = {}
        self._last_try: Dict[str, int] = {}
        self.retry_ms = 10_000

    def seed(self, symbol: str, closed_bars: List[Bar]) -> None:
        if closed_bars:
            self.last_closed[symbol] = closed_bars[-1].t

    def on_update(self, bar: Bar, now: int) -> None:
        if bar.tf != self.tf:
            return
        cur = self.current.get(bar.symbol)
        if cur is not None and bar.t > cur.t:
            self._finalize(bar.symbol, bar.t, now)
        self.current[bar.symbol] = bar

    def on_timer(self, now: int) -> None:
        """Close candles even when the stream is quiet or down."""
        open_now = now - now % self.step
        for sym, last in list(self.last_closed.items()):
            if open_now - self.step > last and now - open_now >= self.grace_ms:
                self._finalize(sym, open_now, now)

    def _finalize(self, symbol: str, upto_open: int, now: int) -> None:
        last = self.last_closed.get(symbol)
        start = (last + self.step) if last is not None else upto_open - self.step
        if start >= upto_open or now - self._last_try.get(symbol, -10**15) < self.retry_ms:
            return
        self._last_try[symbol] = now
        try:
            bars = [b for b in self.backfill(symbol, self.tf, start, upto_open) if b.t + self.step <= now]
        except Exception as e:
            log.warning("backfill %s %s failed: %s", symbol, self.tf, e)
            bars = []
            cur = self.current.get(symbol)
            if cur is not None and start <= cur.t < upto_open:
                bars = [Bar(**{**cur.__dict__, "closed": True})]   # last resort: the stream's own view
        bars = sorted({b.t: b for b in bars if start <= b.t < upto_open}.values(), key=lambda b: b.t)
        gaps = find_gaps(bars, self.step, start, upto_open)
        expected = (upto_open - start) // self.step
        if expected > 1 or gaps:
            self.on_gap(DataGap(symbol, self.tf, start, upto_open - self.step, filled=not gaps, t=now))
        for b in bars:
            b.closed = True
            self.on_closed(b)
            self.last_closed[symbol] = b.t
        if not gaps:
            self.last_closed[symbol] = upto_open - self.step
            self._last_try.pop(symbol, None)

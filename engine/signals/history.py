"""The only window strategies get onto prices. A bar can enter it only after it has closed, so a strategy can't
see the future even by mistake: adding a bar early raises LookaheadError."""
from __future__ import annotations

from collections import defaultdict, deque
from itertools import islice
from typing import Callable, Deque, Dict, List, Tuple

from ..core.events import TF_MS, Bar


class LookaheadError(RuntimeError):
    pass


class HistoryView:
    def __init__(self, now: Callable[[], int], maxlen: int = 800):
        self._now = now
        self._bars: Dict[Tuple[str, str], Deque[Bar]] = defaultdict(lambda: deque(maxlen=maxlen))

    def add(self, bar: Bar) -> None:
        if not bar.closed:
            raise LookaheadError(f"{bar.symbol} {bar.tf} bar at {bar.t} is not closed")
        if bar.t + TF_MS[bar.tf] > self._now():
            raise LookaheadError(f"{bar.symbol} {bar.tf} bar closing at {bar.t + TF_MS[bar.tf]} "
                                 f"added at {self._now()}: that is the future")
        q = self._bars[(bar.symbol, bar.tf)]
        if q and bar.t <= q[-1].t:
            if bar.t == q[-1].t:
                q[-1] = bar          # same candle again (e.g. a correction from REST)
            return
        q.append(bar)

    def bars(self, symbol: str, tf: str, n: int = 0) -> List[Bar]:
        q = self._bars.get((symbol, tf))
        if not q:
            return []
        now = self._now()
        k = min(n, len(q)) if n else len(q)
        out = list(islice(q, len(q) - k, len(q)))
        if out and out[-1].t + TF_MS[tf] > now:                    # double guard (add() already refuses these)
            out = [b for b in out if b.t + TF_MS[tf] <= now]
        return out

    def closes(self, symbol: str, tf: str, n: int = 0) -> List[float]:
        return [b.c for b in self.bars(symbol, tf, n)]

    def symbols(self, tf: str) -> List[str]:
        return sorted(s for (s, t) in self._bars if t == tf)

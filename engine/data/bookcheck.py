"""Book integrity for a feed that has no sequence numbers.

Hyperliquid's public book feed sends whole snapshots, not numbered diffs, so the classic "sequence id gap ->
re-sync from a REST snapshot" check doesn't exist there. What we check instead:

1. Order: per market and stream, the exchange time must never go backwards. A message older than the last one is
   stale (a replayed or reordered message) and is dropped, not recorded.
2. Truth: every so often we pull the REST snapshot and compare its best bid/ask with what our websocket said at
   that same exchange time. We only judge once the websocket has moved past that time (so we know its state at
   that moment); before that the check is "pending", and if our history doesn't reach back that far, it's skipped.
   Prices must match exactly: both come from the same matching engine at the same block.
3. Frozen: the 5-level book identical for minutes while trades keep printing means the feed stopped updating
   without disconnecting.
"""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Callable, Deque, Dict, List, Optional, Tuple


class OrderGuard:
    """Exchange time per (market, stream) must not go backwards."""

    def __init__(self):
        self.last: Dict[Tuple[str, str], int] = {}
        self.dropped: Dict[str, int] = defaultdict(int)

    def ok(self, market: str, stream: str, t: int) -> bool:
        k = (market, stream)
        prev = self.last.get(k)
        if prev is not None and t < prev:
            self.dropped[market] += 1
            return False
        self.last[k] = t
        return True


class BookChecker:
    def __init__(self, on_result: Optional[Callable[[str, str, dict], None]] = None, history: int = 4000,
                 mismatches_to_resync: int = 3):
        self.hist: Dict[str, Deque[Tuple[int, float, float]]] = defaultdict(lambda: deque(maxlen=history))
        self.pending: Dict[str, List[Tuple[int, float, float]]] = defaultdict(list)
        self.on_result = on_result or (lambda market, result, info: None)
        self.stats = defaultdict(lambda: {"match": 0, "mismatch": 0, "skipped": 0})
        self.streak: Dict[str, int] = defaultdict(int)
        self.resync_after = mismatches_to_resync

    def on_ws(self, market: str, t: int, bid: float, ask: float) -> List[str]:
        """Feed every websocket best bid/ask. Returns the results it could settle now."""
        self.hist[market].append((t, bid, ask))
        return self._settle(market, t)

    def on_rest(self, market: str, t: int, bid: float, ask: float) -> List[str]:
        self.pending[market].append((t, bid, ask))
        h = self.hist[market]
        return self._settle(market, h[-1][0]) if h else []

    def needs_resync(self, market: str) -> bool:
        return self.streak[market] >= self.resync_after

    def resynced(self, market: str) -> None:
        self.streak[market] = 0
        self.hist[market].clear()

    def _settle(self, market: str, ws_t: int) -> List[str]:
        out, keep = [], []
        h = self.hist[market]
        for (t, bid, ask) in self.pending[market]:
            if ws_t <= t:                         # websocket not past that time yet: can't judge
                keep.append((t, bid, ask))
                continue
            state = None
            if h and h[0][0] <= t:
                for ht, hb, ha in reversed(h):   # last websocket state at or before the REST time
                    if ht <= t:
                        state = (hb, ha)
                        break
            if state is None:
                res, info = "skipped", {"t": t}
            elif state == (bid, ask):
                res, info = "match", {"t": t}
            else:
                res, info = "mismatch", {"t": t, "rest": [bid, ask], "ws": list(state)}
            self.stats[market][res] += 1
            if res == "mismatch":
                self.streak[market] += 1
            elif res == "match":
                self.streak[market] = 0
            self.on_result(market, res, info)
            out.append(res)
        self.pending[market] = keep[-50:]
        return out


class FrozenDetector:
    """Same 5-level book for `frozen_ms` while at least `min_trades` trades printed: the feed is stuck."""

    def __init__(self, frozen_ms: int = 120_000, min_trades: int = 3):
        self.frozen_ms, self.min_trades = frozen_ms, min_trades
        self.sig: Dict[str, Tuple] = {}
        self.since: Dict[str, int] = {}
        self.trades: Dict[str, int] = defaultdict(int)
        self.flagged: Dict[str, bool] = defaultdict(bool)

    def on_book(self, market: str, levels_sig: Tuple, rt: int) -> None:
        if self.sig.get(market) != levels_sig:
            self.sig[market], self.since[market], self.trades[market] = levels_sig, rt, 0
            self.flagged[market] = False

    def on_trade(self, market: str, n: int = 1) -> None:
        self.trades[market] += n

    def frozen(self, rt: int) -> List[str]:
        out = []
        for m, t0 in self.since.items():
            if not self.flagged[m] and rt - t0 >= self.frozen_ms and self.trades[m] >= self.min_trades:
                self.flagged[m] = True
                out.append(m)
        return out

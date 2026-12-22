"""Order-book and trade-flow (microstructure) features, computed online and lookahead-safe.

Each value is computed only from events already received (by receive time). `FeatureStore.snapshot(symbol, t)`
refuses to answer for a time earlier than data it has already absorbed (it can't un-see the future), and events
that arrive out of order are dropped and counted, never mixed in.

- order book imbalance (OBI): (bid size - ask size) / (bid size + ask size) over the first k levels, in [-1, 1]
- micro-price: the mid tilted toward the side with less size; its gap to the mid, in bps
- signed volume and trade-flow imbalance over a window
- VPIN: in buckets of equal traded volume, the average |buy - sell| / bucket volume (toxic, one-sided flow)
- realized volatility from mid changes over several windows, annualized
- funding rate (latest), and basis against a reference price when one is given
"""
from __future__ import annotations

import math
from collections import deque
from typing import Deque, Dict, List, Optional, Sequence, Tuple

from .history import LookaheadError

YEAR_MS = 365 * 86_400_000


def obi(bids: Sequence[Tuple[float, float]], asks: Sequence[Tuple[float, float]], k: int = 5) -> float:
    b = sum(sz for _, sz in bids[:k])
    a = sum(sz for _, sz in asks[:k])
    return (b - a) / (b + a) if b + a > 0 else 0.0


def microprice(bid: float, ask: float, bid_sz: float, ask_sz: float) -> float:
    tot = bid_sz + ask_sz
    return (ask * bid_sz + bid * ask_sz) / tot if tot > 0 else (bid + ask) / 2


def basis_bps(perp_mid: float, ref_mid: float) -> float:
    return (perp_mid / ref_mid - 1) * 1e4 if ref_mid > 0 else 0.0


class VPIN:
    def __init__(self, bucket_volume: float, n_buckets: int = 50):
        self.V, self.n = bucket_volume, n_buckets
        self.buy = self.sell = 0.0
        self.buckets: Deque[float] = deque(maxlen=n_buckets)

    def add(self, sz: float, side: str) -> None:
        left = sz
        while left > 0:
            room = self.V - (self.buy + self.sell)
            take = min(room, left)
            if side == "buy":
                self.buy += take
            else:
                self.sell += take
            left -= take
            if self.buy + self.sell >= self.V - 1e-12:
                self.buckets.append(abs(self.buy - self.sell) / self.V)
                self.buy = self.sell = 0.0

    def value(self) -> Optional[float]:
        return sum(self.buckets) / len(self.buckets) if len(self.buckets) >= max(5, self.n // 5) else None


class _SymbolState:
    def __init__(self, vol_windows_ms: Sequence[int], flow_window_ms: int, vpin_bucket: float):
        self.last_rt = 0
        self.mid: Optional[float] = None
        self.book: dict = {}
        self.r2: Deque[Tuple[int, float]] = deque()           # (rt, squared log return of the mid)
        self.flow: Deque[Tuple[int, float, float]] = deque()  # (rt, signed size, size)
        self.vol_windows, self.flow_window = list(vol_windows_ms), flow_window_ms
        self.vpin = VPIN(vpin_bucket) if vpin_bucket > 0 else None
        self.funding: Optional[float] = None
        self.ref: Optional[float] = None


class FeatureStore:
    def __init__(self, vol_windows_ms=(60_000, 300_000, 3_600_000), flow_window_ms: int = 60_000,
                 vpin_bucket: Dict[str, float] = None, levels: int = 5):
        self.vol_windows, self.flow_window = vol_windows_ms, flow_window_ms
        self.vpin_bucket = vpin_bucket or {}
        self.k = levels
        self.s: Dict[str, _SymbolState] = {}
        self.dropped = 0

    def _st(self, sym: str) -> _SymbolState:
        if sym not in self.s:
            self.s[sym] = _SymbolState(self.vol_windows, self.flow_window, self.vpin_bucket.get(sym, 0.0))
        return self.s[sym]

    def _accept(self, st: _SymbolState, rt: int) -> bool:
        if rt < st.last_rt:
            self.dropped += 1
            return False
        st.last_rt = rt
        return True

    def on_book(self, sym: str, rt: int, bids: Sequence[Tuple[float, float]], asks: Sequence[Tuple[float, float]]) -> None:
        st = self._st(sym)
        if not bids or not asks or not self._accept(st, rt):
            return
        bid, bsz = bids[0]
        ask, asz = asks[0]
        mid = (bid + ask) / 2
        if st.mid and mid > 0:
            st.r2.append((rt, math.log(mid / st.mid) ** 2))
        st.mid = mid
        mp = microprice(bid, ask, bsz, asz)
        st.book = {"obi": obi(bids, asks, self.k), "obi_top": obi(bids, asks, 1),
                   "micro_gap_bps": (mp / mid - 1) * 1e4, "spread_bps": (ask - bid) / mid * 1e4, "mid": mid}
        horizon = max(self.vol_windows)
        while st.r2 and rt - st.r2[0][0] > horizon:
            st.r2.popleft()

    def on_trade(self, sym: str, rt: int, sz: float, side: str) -> None:
        st = self._st(sym)
        if not self._accept(st, rt):
            return
        st.flow.append((rt, sz if side == "buy" else -sz, sz))
        while st.flow and rt - st.flow[0][0] > self.flow_window:
            st.flow.popleft()
        if st.vpin:
            st.vpin.add(sz, side)

    def on_funding(self, sym: str, rt: int, rate: float) -> None:
        st = self._st(sym)
        if self._accept(st, rt):
            st.funding = rate

    def on_reference(self, sym: str, rt: int, ref_mid: float) -> None:
        st = self._st(sym)
        if self._accept(st, rt):
            st.ref = ref_mid

    def snapshot(self, sym: str, t: int) -> Dict[str, float]:
        """Features as of time t. Asking for a time before data already absorbed would mix in the future."""
        st = self._st(sym)
        if t < st.last_rt:
            raise LookaheadError(f"{sym}: asked for {t} but data up to {st.last_rt} is already in")
        out = dict(st.book)
        signed = sum(x[1] for x in st.flow if t - x[0] <= self.flow_window)
        total = sum(x[2] for x in st.flow if t - x[0] <= self.flow_window)
        out["signed_volume"] = signed
        out["flow_imbalance"] = signed / total if total > 0 else 0.0
        for w in self.vol_windows:
            ss = sum(r for rt, r in st.r2 if t - rt <= w)
            out[f"rv_{w // 1000}s"] = math.sqrt(ss * YEAR_MS / w) if ss > 0 else 0.0
        if st.vpin and st.vpin.value() is not None:
            out["vpin"] = st.vpin.value()
        if st.funding is not None:
            out["funding"] = st.funding
        if st.ref and st.mid:
            out["basis_bps"] = basis_bps(st.mid, st.ref)
        return out

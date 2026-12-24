"""Market regime, from bars and (when we have it) the order book.

TRENDING        moves are efficient: price travels far relative to the path it took (efficiency ratio high)
HIGH_VOL_CHOP   volatility in its top decile but no direction: the worst place for trend and for market making
MEAN_REVERTING  no persistent direction at normal volatility (variance ratio < 1 strengthens the call)
ILLIQUID_SHOCK  spread blown out or depth vanished versus its own recent normal: nothing new gets traded
UNKNOWN         not enough history yet

Book-based shock detection overrides the bar-based label, because it is about whether we can trade at all.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional

from .features import efficiency_ratio, log_returns, rolling_vol_percentile

TRENDING, MEAN_REVERTING, HIGH_VOL_CHOP, ILLIQUID_SHOCK, UNKNOWN = (
    "TRENDING", "MEAN_REVERTING", "HIGH_VOL_CHOP", "ILLIQUID_SHOCK", "UNKNOWN")


def variance_ratio(closes: List[float], q: int = 4) -> Optional[float]:
    """Var(q-bar returns) / (q * Var(1-bar returns)). ~1 random walk, >1 trending, <1 mean-reverting."""
    r = log_returns(closes)
    if len(r) < q * 10:
        return None
    m = sum(r) / len(r)
    v1 = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    rq = [sum(r[i:i + q]) for i in range(len(r) - q + 1)]
    mq = sum(rq) / len(rq)
    vq = sum((x - mq) ** 2 for x in rq) / (len(rq) - 1)
    return vq / (q * v1) if v1 > 0 else None


@dataclass
class Regime:
    label: str
    er: float = 0.0
    vol_pct: float = 0.5
    vr: Optional[float] = None
    high_vol: bool = False
    why: str = ""


def classify_bars(closes: List[float], er_window: int, er_min: float, vol_pct_window: int, high_vol_pct: float,
                  min_bars: int = 30) -> Regime:
    if len(closes) < min_bars:
        return Regime(UNKNOWN, why=f"{len(closes)} bars")
    er = efficiency_ratio(closes, er_window) or 0.0
    vpct = rolling_vol_percentile(log_returns(closes), vol_pct_window) or 0.5
    vr = variance_ratio(closes[-(er_window * 4):])
    high = vpct >= high_vol_pct
    if er >= er_min:
        return Regime(TRENDING, er, vpct, vr, high, f"efficiency {er:.2f}")
    if high:
        return Regime(HIGH_VOL_CHOP, er, vpct, vr, high, f"vol pct {vpct:.2f}, efficiency {er:.2f}")
    return Regime(MEAN_REVERTING, er, vpct, vr, high, f"efficiency {er:.2f}" + (f", VR {vr:.2f}" if vr else ""))


class LiquidityMonitor:
    """ILLIQUID_SHOCK when the spread is > `spread_mult` x its recent median (and above `min_spread_bps`), or the
    depth near the touch < `depth_frac` x its recent median. Needs `min_obs` books before it judges anything.
    The absolute floor matters on liquid markets: found live, ZEC's spread going 0.1 -> 1.1 bps was flagged."""

    def __init__(self, window: int = 600, spread_mult: float = 4.0, depth_frac: float = 0.25, min_obs: int = 60,
                 min_spread_bps: float = 5.0):
        self.spread: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self.depth: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self.spread_mult, self.depth_frac, self.min_obs = spread_mult, depth_frac, min_obs
        self.min_spread = min_spread_bps        # a 0.1 -> 1 bps move is noise on a one-tick market, not a shock
        self.last: Dict[str, str] = {}

    @staticmethod
    def _median(xs) -> float:
        s = sorted(xs)
        return s[len(s) // 2]

    def on_book(self, symbol: str, spread_bps: float, depth_usd: float) -> Optional[str]:
        sp, dp = self.spread[symbol], self.depth[symbol]
        why = None
        if len(sp) >= self.min_obs:
            ms, md = self._median(sp), self._median(dp)
            if ms > 0 and spread_bps > max(self.spread_mult * ms, self.min_spread):
                why = f"spread {spread_bps:.1f}bps vs normal {ms:.1f}"
            elif md > 0 and depth_usd < self.depth_frac * md:
                why = f"depth {depth_usd:,.0f}$ vs normal {md:,.0f}$"
        if why is None:                      # shocks don't get to redefine "normal"
            sp.append(spread_bps)
            dp.append(depth_usd)
        self.last[symbol] = why or ""
        return why

    def shocked(self, symbol: str) -> str:
        return self.last.get(symbol, "")

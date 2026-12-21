"""Feature calculations. Pure functions of past closes only."""
from __future__ import annotations

import math
from typing import List, Optional

BARS_PER_YEAR = {"1m": 525_600, "5m": 105_120, "15m": 35_040, "1h": 8_760, "4h": 2_190, "1d": 365}


def log_returns(closes: List[float]) -> List[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]


def ewma_vol(returns: List[float], halflife: int) -> Optional[float]:
    """Per-bar volatility, exponentially weighted (recent bars count more)."""
    if len(returns) < max(10, halflife // 2):
        return None
    lam = 0.5 ** (1.0 / halflife)
    var, w = 0.0, 0.0
    weight = 1.0
    for r in reversed(returns):
        var += weight * r * r
        w += weight
        weight *= lam
        if weight < 1e-6:
            break
    return math.sqrt(var / w) if w else None


def annualize(vol_per_bar: float, tf: str) -> float:
    return vol_per_bar * math.sqrt(BARS_PER_YEAR[tf])


def momentum(closes: List[float], lookback: int) -> Optional[float]:
    if len(closes) <= lookback or closes[-lookback - 1] <= 0:
        return None
    return math.log(closes[-1] / closes[-lookback - 1])


def efficiency_ratio(closes: List[float], window: int) -> Optional[float]:
    """Kaufman: net move / sum of absolute moves. ~1 = clean trend, ~0 = noise."""
    if len(closes) <= window:
        return None
    seg = closes[-window - 1:]
    path = sum(abs(b - a) for a, b in zip(seg, seg[1:]))
    return abs(seg[-1] - seg[0]) / path if path > 0 else 0.0


def rolling_vol_percentile(returns: List[float], window: int, sub: int = 20) -> Optional[float]:
    """Where the latest `sub`-bar volatility sits among the last `window` such readings (0..1). O(n)."""
    if len(returns) < window + sub:
        return None
    seg = returns[-(window + sub):]
    sq = [0.0]
    for r in seg:
        sq.append(sq[-1] + r * r)
    vols = [sq[e] - sq[e - sub] for e in range(sub, len(sq))]      # sums of squares: same ordering as vols
    last = vols[-1]
    return sum(1 for v in vols if v <= last) / len(vols)


def correlation(a: List[float], b: List[float]) -> Optional[float]:
    n = min(len(a), len(b))
    if n < 20:
        return None
    a, b = a[-n:], b[-n:]
    ma, mb = sum(a) / n, sum(b) / n
    sa = math.sqrt(sum((x - ma) ** 2 for x in a))
    sb = math.sqrt(sum((y - mb) ** 2 for y in b))
    if sa == 0 or sb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)

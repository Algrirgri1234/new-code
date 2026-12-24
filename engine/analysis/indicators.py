"""Classic indicators as series. Every function returns a list aligned with its input, with None until there is
enough history, and value i uses only inputs 0..i (no lookahead). Wilder's smoothing where the indicator's
author used it (RSI, ATR, ADX), so values match common charting platforms after their warm-up.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

Series = List[Optional[float]]


def sma(x: Sequence[float], n: int) -> Series:
    out: Series = [None] * len(x)
    s = 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(x: Sequence[float], n: int) -> Series:
    """Seeded with the SMA of the first n values, then alpha = 2/(n+1)."""
    out: Series = [None] * len(x)
    if len(x) < n:
        return out
    a = 2.0 / (n + 1)
    e = sum(x[:n]) / n
    out[n - 1] = e
    for i in range(n, len(x)):
        e = a * x[i] + (1 - a) * e
        out[i] = e
    return out


def _wilder(x: Sequence[float], n: int, start: int = 0) -> Series:
    """Wilder's running average (alpha = 1/n), seeded with the plain average of the first n values from `start`."""
    out: Series = [None] * len(x)
    if len(x) - start < n:
        return out
    m = sum(x[start:start + n]) / n
    out[start + n - 1] = m
    for i in range(start + n, len(x)):
        m = (m * (n - 1) + x[i]) / n
        out[i] = m
    return out


def rsi(c: Sequence[float], n: int = 14) -> Series:
    out: Series = [None] * len(c)
    if len(c) <= n:
        return out
    gains = [0.0] + [max(0.0, c[i] - c[i - 1]) for i in range(1, len(c))]
    losses = [0.0] + [max(0.0, c[i - 1] - c[i]) for i in range(1, len(c))]
    ag, al = _wilder(gains, n, 1), _wilder(losses, n, 1)
    for i in range(len(c)):
        if ag[i] is None:
            continue
        out[i] = 100.0 if al[i] == 0 else 100.0 - 100.0 / (1 + ag[i] / al[i])
    return out


def macd(c: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[Series, Series, Series]:
    ef, es = ema(c, fast), ema(c, slow)
    line: Series = [None if a is None or b is None else a - b for a, b in zip(ef, es)]
    first = next((i for i, v in enumerate(line) if v is not None), None)
    sig: Series = [None] * len(c)
    if first is not None:
        s = ema([v for v in line[first:]], signal)
        sig[first:] = s
    hist: Series = [None if a is None or b is None else a - b for a, b in zip(line, sig)]
    return line, sig, hist


def bollinger(c: Sequence[float], n: int = 20, k: float = 2.0) -> Dict[str, Series]:
    mid = sma(c, n)
    up: Series = [None] * len(c)
    lo: Series = [None] * len(c)
    pb: Series = [None] * len(c)
    width: Series = [None] * len(c)
    for i in range(n - 1, len(c)):
        w = c[i - n + 1:i + 1]
        m = mid[i]
        sd = math.sqrt(sum((v - m) ** 2 for v in w) / n)
        up[i], lo[i] = m + k * sd, m - k * sd
        pb[i] = (c[i] - lo[i]) / (up[i] - lo[i]) if up[i] > lo[i] else 0.5
        width[i] = (up[i] - lo[i]) / m if m else None
    return {"mid": mid, "upper": up, "lower": lo, "pct_b": pb, "width": width}


def true_range(h: Sequence[float], l: Sequence[float], c: Sequence[float]) -> List[float]:
    return [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]


def atr(h: Sequence[float], l: Sequence[float], c: Sequence[float], n: int = 14) -> Series:
    return _wilder(true_range(h, l, c), n, 1) if len(c) > n else [None] * len(c)


def adx(h: Sequence[float], l: Sequence[float], c: Sequence[float], n: int = 14) -> Dict[str, Series]:
    """Average directional index with +DI / -DI (Wilder)."""
    size = len(c)
    out = {"adx": [None] * size, "plus_di": [None] * size, "minus_di": [None] * size}
    if size < 2 * n + 1:
        return out
    pdm = [0.0] + [(h[i] - h[i - 1]) if (h[i] - h[i - 1]) > (l[i - 1] - l[i]) and (h[i] - h[i - 1]) > 0 else 0.0
                   for i in range(1, size)]
    mdm = [0.0] + [(l[i - 1] - l[i]) if (l[i - 1] - l[i]) > (h[i] - h[i - 1]) and (l[i - 1] - l[i]) > 0 else 0.0
                   for i in range(1, size)]
    tr = true_range(h, l, c)
    atr_, sp, sm = _wilder(tr, n, 1), _wilder(pdm, n, 1), _wilder(mdm, n, 1)
    dx: List[float] = [0.0] * size
    for i in range(size):
        if atr_[i]:
            p, m = 100 * sp[i] / atr_[i], 100 * sm[i] / atr_[i]
            out["plus_di"][i], out["minus_di"][i] = p, m
            dx[i] = 100 * abs(p - m) / (p + m) if p + m > 0 else 0.0
    first = n                                   # first index with DI values
    out["adx"] = _wilder(dx, n, first)
    return out


def stoch_rsi(c: Sequence[float], rsi_n: int = 14, stoch_n: int = 14, k: int = 3, d: int = 3) -> Dict[str, Series]:
    r = rsi(c, rsi_n)
    raw: Series = [None] * len(c)
    for i in range(len(c)):
        w = [v for v in r[max(0, i - stoch_n + 1):i + 1] if v is not None]
        if r[i] is None or len(w) < stoch_n:
            continue
        lo, hi = min(w), max(w)
        raw[i] = 100 * (r[i] - lo) / (hi - lo) if hi > lo else 50.0
    first = next((i for i, v in enumerate(raw) if v is not None), None)
    kk: Series = [None] * len(c)
    dd: Series = [None] * len(c)
    if first is not None:
        clamp = lambda v: None if v is None else min(100.0, max(0.0, v))   # running sums leave ~1e-14 dust
        ks = [clamp(v) for v in sma([v for v in raw[first:]], k)]
        kk[first:] = ks
        f2 = next((i for i, v in enumerate(kk) if v is not None), None)
        if f2 is not None:
            dd[f2:] = [clamp(v) for v in sma([v for v in kk[f2:]], d)]
    return {"k": kk, "d": dd}


def vwap(t: Sequence[int], h: Sequence[float], l: Sequence[float], c: Sequence[float], v: Sequence[float],
         session_ms: int = 86_400_000) -> Series:
    """Volume-weighted average price, reset at every UTC session start (default: daily)."""
    out: Series = [None] * len(c)
    pv = vol = 0.0
    sess = None
    for i in range(len(c)):
        s = t[i] // session_ms
        if s != sess:
            sess, pv, vol = s, 0.0, 0.0
        tp = (h[i] + l[i] + c[i]) / 3
        pv += tp * v[i]
        vol += v[i]
        out[i] = pv / vol if vol > 0 else tp
    return out


def volume_profile(h: Sequence[float], l: Sequence[float], v: Sequence[float], bins: int = 24,
                   value_area: float = 0.7) -> Optional[Dict[str, float]]:
    """Volume by price over the given candles (each candle's volume spread evenly over its range):
    point of control (busiest price) and the value area holding `value_area` of the volume."""
    if not h:
        return None
    lo, hi = min(l), max(h)
    if hi <= lo:
        return {"poc": lo, "vah": hi, "val": lo}
    step = (hi - lo) / bins
    vol = [0.0] * bins
    for hh, ll, vv in zip(h, l, v):
        a, b = int((ll - lo) / step), min(bins - 1, int((hh - lo) / step))
        a = min(a, bins - 1)
        share = vv / (b - a + 1)
        for k in range(a, b + 1):
            vol[k] += share
    poc = max(range(bins), key=lambda k: vol[k])
    total, inside = sum(vol), vol[poc]
    lo_i = hi_i = poc
    while inside < value_area * total and (lo_i > 0 or hi_i < bins - 1):
        below = vol[lo_i - 1] if lo_i > 0 else -1
        above = vol[hi_i + 1] if hi_i < bins - 1 else -1
        if above >= below:
            hi_i += 1
            inside += vol[hi_i]
        else:
            lo_i -= 1
            inside += vol[lo_i]
    return {"poc": lo + (poc + 0.5) * step, "vah": lo + (hi_i + 1) * step, "val": lo + lo_i * step}


def fibonacci(swing_low: float, swing_high: float, up: bool = True) -> Dict[str, float]:
    """Retracement levels of the move low->high (up) or high->low (down)."""
    rng = swing_high - swing_low
    ratios = (0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0)
    if up:
        return {f"{r:.3f}": swing_high - r * rng for r in ratios}
    return {f"{r:.3f}": swing_low + r * rng for r in ratios}


def volume_delta(trades: Sequence[Tuple[float, str]]) -> float:
    """Aggressive buy volume minus aggressive sell volume, from trades (size, "buy"/"sell"). Only meaningful with
    real trade data: from candles alone the buy/sell split is unknown and this must not be faked."""
    return sum(sz if side == "buy" else -sz for sz, side in trades)

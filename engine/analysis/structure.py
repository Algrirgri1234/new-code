"""Market structure in the Smart Money Concepts / ICT vocabulary, defined precisely so it can be tested.

Every event carries `index` (the candle it is about) and `known` (the first candle at whose close it could be
known). Anything used for a decision at candle i must have known <= i. A swing point needs `right` candles after
it to be confirmed, so it is known `right` candles late; using it earlier is lookahead.

- swing high/low: a high (low) that is the highest (lowest) of `left` candles before and `right` after
- BOS (break of structure): a close beyond the last confirmed swing in the direction of the current structure
- CHOCH (change of character): the first close beyond the last swing against the current structure
- FVG (fair value gap): candle i's low above candle i-2's high (bullish) or its high below i-2's low (bearish)
- order block: the last opposite-colour candle before the displacement that produced a BOS / CHOCH
- liquidity sweep: a wick beyond a confirmed swing that closes back inside it
- equal highs / lows: two confirmed swings within `tol` of each other (resting liquidity above / below)
- support / resistance: clusters of swing prices touched several times
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence


@dataclass
class Swing:
    index: int
    known: int
    price: float
    kind: str              # "high" | "low"


@dataclass
class Event:
    kind: str              # BOS | CHOCH | FVG | OB | SWEEP | EQH | EQL
    direction: int         # +1 bullish, -1 bearish
    index: int
    known: int
    top: float
    bottom: float
    info: Dict = field(default_factory=dict)


def swings(h: Sequence[float], l: Sequence[float], left: int = 3, right: int = 3) -> List[Swing]:
    out = []
    for i in range(left, len(h) - right):
        if h[i] == max(h[i - left:i + right + 1]) and h[i] > max(h[i - left:i]):
            out.append(Swing(i, i + right, h[i], "high"))
        if l[i] == min(l[i - left:i + right + 1]) and l[i] < min(l[i - left:i]):
            out.append(Swing(i, i + right, l[i], "low"))
    return sorted(out, key=lambda s: (s.known, s.index))


def structure(o: Sequence[float], h: Sequence[float], l: Sequence[float], c: Sequence[float],
              left: int = 3, right: int = 3) -> Dict:
    """Walk the candles in order and emit BOS / CHOCH / order blocks / sweeps using only confirmed swings.
    Returns {"events": [...], "trend": [per-candle -1/0/+1], "swings": [...]}"""
    sw = swings(h, l, left, right)
    events: List[Event] = []
    trend = [0] * len(c)
    last_high: Optional[Swing] = None
    last_low: Optional[Swing] = None
    k = 0
    state = 0
    broken_high = broken_low = None
    for i in range(len(c)):
        while k < len(sw) and sw[k].known <= i:
            s = sw[k]
            if s.kind == "high":
                last_high = s
            else:
                last_low = s
            k += 1
        if last_high and broken_high is not last_high and c[i] > last_high.price:
            kind = "BOS" if state >= 0 else "CHOCH"
            events.append(Event(kind, +1, i, i, c[i], last_high.price, {"swing": last_high.index}))
            ob = _order_block(o, h, l, c, last_high.index, i, +1)
            if ob:
                events.append(ob)
            state, broken_high = +1, last_high
        elif last_low and broken_low is not last_low and c[i] < last_low.price:
            kind = "BOS" if state <= 0 else "CHOCH"
            events.append(Event(kind, -1, i, i, last_low.price, c[i], {"swing": last_low.index}))
            ob = _order_block(o, h, l, c, last_low.index, i, -1)
            if ob:
                events.append(ob)
            state, broken_low = -1, last_low
        else:
            if last_high and broken_high is not last_high and h[i] > last_high.price >= c[i]:
                events.append(Event("SWEEP", -1, i, i, h[i], last_high.price, {"swing": last_high.index}))
            if last_low and broken_low is not last_low and l[i] < last_low.price <= c[i]:
                events.append(Event("SWEEP", +1, i, i, last_low.price, l[i], {"swing": last_low.index}))
        trend[i] = state
    return {"events": events, "trend": trend, "swings": sw}


def _order_block(o, h, l, c, swing_i: int, break_i: int, direction: int) -> Optional[Event]:
    """Last opposite candle between the swing and the break (bearish candle before a bullish break, and back)."""
    for j in range(break_i - 1, max(swing_i - 1, 0) - 1, -1):
        if (direction > 0 and c[j] < o[j]) or (direction < 0 and c[j] > o[j]):
            return Event("OB", direction, j, break_i, h[j], l[j])
    return None


def fair_value_gaps(h: Sequence[float], l: Sequence[float], c: Sequence[float], min_size: float = 0.0) -> List[Event]:
    """Gaps between candle i-2 and candle i; each is marked filled at the first later candle that trades through."""
    gaps = []
    for i in range(2, len(c)):
        if l[i] > h[i - 2] and l[i] - h[i - 2] > min_size:
            gaps.append(Event("FVG", +1, i, i, l[i], h[i - 2]))
        elif h[i] < l[i - 2] and l[i - 2] - h[i] > min_size:
            gaps.append(Event("FVG", -1, i, i, l[i - 2], h[i]))
    for g in gaps:
        for j in range(g.index + 1, len(c)):
            if (g.direction > 0 and l[j] <= g.bottom) or (g.direction < 0 and h[j] >= g.top):
                g.info["filled_at"] = j
                break
    return gaps


def equal_levels(sw: List[Swing], tol: float) -> List[Event]:
    """Pairs of consecutive same-kind swings within tol: equal highs (EQH) or equal lows (EQL)."""
    out = []
    by = {"high": [s for s in sw if s.kind == "high"], "low": [s for s in sw if s.kind == "low"]}
    for kind, xs in by.items():
        for a, b in zip(xs, xs[1:]):
            if abs(a.price - b.price) <= tol:
                top, bot = max(a.price, b.price), min(a.price, b.price)
                out.append(Event("EQH" if kind == "high" else "EQL", -1 if kind == "high" else +1,
                                 b.index, b.known, top, bot, {"first": a.index}))
    return sorted(out, key=lambda e: e.known)


def support_resistance(sw: List[Swing], tol: float, min_touches: int = 2, upto: Optional[int] = None) -> List[Dict]:
    """Price levels where swings cluster (within tol), using swings known by candle `upto`."""
    pts = sorted(s.price for s in sw if upto is None or s.known <= upto)
    levels, cur = [], []
    for p in pts:
        if cur and p - cur[0] > tol:
            if len(cur) >= min_touches:
                levels.append({"price": sum(cur) / len(cur), "touches": len(cur)})
            cur = []
        cur.append(p)
    if len(cur) >= min_touches:
        levels.append({"price": sum(cur) / len(cur), "touches": len(cur)})
    return levels


def active_at(events: List[Event], i: int) -> List[Event]:
    """Events a decision at candle i may use (already known, and for gaps: not yet filled)."""
    out = []
    for e in events:
        if e.known > i:
            continue
        if e.kind == "FVG" and e.info.get("filled_at") is not None and e.info["filled_at"] <= i:
            continue
        out.append(e)
    return out

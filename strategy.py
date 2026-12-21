"""The method shown in the video, written as rules.

The video says Claude "reads funding, OI, entry & stop clusters" and opens each
trade with a stop already set. Here is what each of those becomes:

* Stop clusters  - stops sit just beyond obvious swing lows/highs. Several swing
                   points at the same price = a thicker cluster.
* Entry clusters - price levels where the most volume traded (volume profile).
* Trigger        - price pokes through a stop cluster (the stops get hit) and the
                   candle closes back on the other side = a stop sweep. We trade the
                   reversal: sweep below a low -> long, sweep above a high -> short.
* Funding        - if the side we want is already crowded (funding paid heavily by
                   that side) the score drops; if the other side is crowded it rises.
* Open interest  - OI falling during the sweep means positions were forced out
                   (stops/liquidations) -> the move is more likely exhausted.

Every setup gets a 0-99 score (the "% " under each market in the video's scan bar).
The stop goes beyond the sweep wick, the target is the nearest entry cluster or
swing level, and leverage is cut if the stop would sit too close to liquidation.
"""
import math
from typing import List, Optional

from models import Candle, Ctx, MarketInfo, Signal

DEFAULTS = dict(
    pivot_left=3,
    pivot_right=3,
    sweep_lookback=3,       # the sweep may happen in the last N closed candles
    min_level_age=6,        # the level must be older than this (in candles) before the sweep window
    buffer_atr=0.05,        # price must poke at least this far through the level
    max_depth_atr=1.5,      # deeper than this is a breakdown, not a sweep
    cluster_tol_atr=0.30,   # swing points closer than this merge into one level
    sl_buffer_atr=0.15,     # stop sits this far beyond the sweep wick
    min_sl_pct=0.15,        # never a stop tighter than 0.15 %
    tp_min_r=1.2,           # a target must be at least 1.2x the risk away
    tp_default_r=1.8,       # if no level is in range, aim for 1.8x the risk
    tp_max_r=3.0,
    liq_safety=0.6,         # the stop must sit inside 60 % of the liquidation distance
    profile_bars=144,       # 12 hours of 5m candles for the volume profile
    chart_bars=72,
)


class Level:
    __slots__ = ("price", "kind", "touches", "usd", "first_idx", "last_idx")

    def __init__(self, price, kind, touches, usd, first_idx, last_idx):
        self.price = price
        self.kind = kind
        self.touches = touches
        self.usd = usd
        self.first_idx = first_idx
        self.last_idx = last_idx


def atr(candles: List[Candle], n: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i].h, candles[i].l, candles[i - 1].c
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) <= n:
        return sum(trs) / len(trs)
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a


def ema_last(values, n):
    """Exponential moving average of values, last value only."""
    k = 2 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def find_pivots(candles: List[Candle], left: int, right: int):
    highs, lows = [], []
    for i in range(left, len(candles) - right):
        window = candles[i - left:i + right + 1]
        if candles[i].h >= max(c.h for c in window):
            highs.append(i)
        if candles[i].l <= min(c.l for c in window):
            lows.append(i)
    return highs, lows


def build_levels(candles: List[Candle], idxs: List[int], kind: str, tol: float) -> List[Level]:
    def px(i):
        return candles[i].l if kind == "low" else candles[i].h

    groups = []
    for i in sorted(idxs, key=px):
        p = px(i)
        if groups and abs(p - groups[-1]["first"]) <= tol:   # a cluster never spans more than tol
            groups[-1]["members"].append(i)
        else:
            groups.append({"first": p, "members": [i]})

    levels = []
    for g in groups:
        ms = g["members"]
        price = min(px(k) for k in ms) if kind == "low" else max(px(k) for k in ms)
        # liquidity proxy: dollar volume traded on candles that tested this price
        usd = 0.0
        for c in candles:
            ref = c.l if kind == "low" else c.h
            if abs(ref - price) <= tol:
                usd += c.v * c.c
        levels.append(Level(price, kind, len(ms), usd, min(ms), max(ms)))
    return levels


def entry_clusters(candles: List[Candle], a: float, top: int = 2):
    """Volume-profile peaks: where most positions were opened."""
    if not candles:
        return []
    lo = min(c.l for c in candles)
    hi = max(c.h for c in candles)
    size = max(a * 0.5, candles[-1].c * 0.0005)
    nb = max(1, int(math.ceil((hi - lo) / size)) + 1)
    bins = [0.0] * nb
    for c in candles:
        i0 = min(nb - 1, int((c.l - lo) / size))
        i1 = min(nb - 1, int((c.h - lo) / size))
        share = c.v * c.c / (i1 - i0 + 1)
        for k in range(i0, i1 + 1):
            bins[k] += share
    peaks = [k for k in range(nb) if bins[k] > 0 and bins[k] >= max(bins[max(0, k - 2):k + 3])]
    peaks.sort(key=lambda k: bins[k], reverse=True)
    out = []
    for k in peaks:
        p = lo + (k + 0.5) * size
        if all(abs(p - q) > 2 * size for q, _ in out):
            out.append((p, bins[k]))
        if len(out) >= top:
            break
    return out


def _score(side, lv, win, candles, ctx, oi_change_pct, last, details):
    s = 55
    s += 10 if lv.touches >= 3 else 5 if lv.touches == 2 else 0

    base = candles[-23:-len(win)] if len(candles) > 23 else candles[:-len(win)]
    avg_v = sum(c.v for c in base) / max(1, len(base))
    ratio = (max(c.v for c in win) / avg_v) if avg_v > 0 else 1.0
    details["volume_x"] = round(ratio, 2)
    s += 10 if ratio >= 2.5 else 5 if ratio >= 1.5 else 0

    if oi_change_pct is not None:
        details["oi_change_pct"] = round(oi_change_pct, 3)
        if oi_change_pct <= -0.3:
            s += 10          # positions were forced out
        elif oi_change_pct >= 0.5:
            s -= 5           # fresh positions piling in against us

    if ctx is not None:
        f = ctx.funding_8h_pct
        details["funding_8h_pct"] = round(f, 5)
        if side == "long":
            s += 10 if f < 0.005 else (-10 if f > 0.03 else 0)
        else:
            s += 10 if f > 0.03 else (-10 if f < 0 else 0)

    rng = last.h - last.l
    if rng > 0:
        pos = (last.c - last.l) / rng
        if side == "long" and last.c > last.o and pos >= 0.5:
            s += 5
        if side == "short" and last.c < last.o and pos <= 0.5:
            s += 5
    return max(0, min(99, s))


def analyze(m: MarketInfo, candles: List[Candle], ctx: Optional[Ctx],
            oi_change_pct: Optional[float], p: dict = None) -> Signal:
    """candles must be CLOSED candles, oldest first."""
    p = dict(DEFAULTS, **(p or {}))
    price = candles[-1].c
    a = atr(candles)
    sig = Signal(m.name, None, 0, price)
    if a <= 0 or len(candles) < 40:
        return sig

    n = len(candles)
    highs, lows = find_pivots(candles, p["pivot_left"], p["pivot_right"])
    tol = p["cluster_tol_atr"] * a
    low_lv = build_levels(candles, lows, "low", tol)
    high_lv = build_levels(candles, highs, "high", tol)
    ent = entry_clusters(candles[-p["profile_bars"]:], a)

    k = p["sweep_lookback"]
    win = candles[-k:]
    last = candles[-1]
    buf = p["buffer_atr"] * a
    window_start = n - k
    best = None

    w_low = min(c.l for c in win)
    for lv in low_lv:
        if lv.last_idx > window_start - p["min_level_age"]:
            continue
        between = candles[lv.last_idx + 1:window_start]
        if any(c.l <= lv.price - buf for c in between):
            continue  # already swept earlier, the stops are gone
        if w_low < lv.price - buf and last.c > lv.price and (lv.price - w_low) <= p["max_depth_atr"] * a:
            d = {}
            sc = _score("long", lv, win, candles, ctx, oi_change_pct, last, d)
            if best is None or (sc, lv.usd) > (best[0], best[2].usd):
                best = (sc, "long", lv, w_low, d)

    w_high = max(c.h for c in win)
    for lv in high_lv:
        if lv.last_idx > window_start - p["min_level_age"]:
            continue
        between = candles[lv.last_idx + 1:window_start]
        if any(c.h >= lv.price + buf for c in between):
            continue
        if w_high > lv.price + buf and last.c < lv.price and (w_high - lv.price) <= p["max_depth_atr"] * a:
            d = {}
            sc = _score("short", lv, win, candles, ctx, oi_change_pct, last, d)
            if best is None or (sc, lv.usd) > (best[0], best[2].usd):
                best = (sc, "short", lv, w_high, d)

    # display data for the chart card, filled whether or not there is a setup
    chart_from = max(0, n - p["chart_bars"])
    vis_lo = min(c.l for c in candles[chart_from:])
    vis_hi = max(c.h for c in candles[chart_from:])
    pad = (vis_hi - vis_lo) * 0.15
    stops = []
    for lv in low_lv + high_lv:
        sp = lv.price - 0.1 * a if lv.kind == "low" else lv.price + 0.1 * a
        if vis_lo - pad <= sp <= vis_hi + pad:
            stops.append((sp, lv.usd, lv.touches, lv.kind))
    stops.sort(key=lambda s: s[1], reverse=True)
    sig.stop_clusters = stops[:2]
    sig.entry_clusters = [e for e in ent if vis_lo - pad <= e[0] <= vis_hi + pad][:2]
    lv_touch = {}
    for lv in low_lv + high_lv:
        for i in range(lv.first_idx, lv.last_idx + 1):
            lv_touch[(i, lv.kind)] = lv.touches
    sig.pivots = [(i - chart_from, candles[i].l, "low", lv_touch.get((i, "low"), 1)) for i in lows if i >= chart_from]
    sig.pivots += [(i - chart_from, candles[i].h, "high", lv_touch.get((i, "high"), 1)) for i in highs if i >= chart_from]
    sig.details["atr"] = a

    if best is None:
        # no setup: show how close price is to the nearest untouched stop cluster
        dists = [abs(price - lv.price) / a for lv in low_lv + high_lv]
        near = min(dists) if dists else 10
        sig.score = int(max(5, min(50, 50 - near * 10)))
        return sig

    score, side, lv, wick, d = best
    n_tr = p.get("trend_len") or 0
    if n_tr and len(candles) > n_tr + 20:
        closes = [c.c for c in candles]
        e_now, e_prev = ema_last(closes, n_tr), ema_last(closes[:-15], n_tr)
        up = closes[-1] > e_now and e_now > e_prev
        down = closes[-1] < e_now and e_now < e_prev
        if (side == "long" and not up) or (side == "short" and not down):
            sig.score = min(score, 50)
            sig.reason = "against the trend"
            return sig
    swept = (lv.price - 0.1 * a if lv.kind == "low" else lv.price + 0.1 * a, lv.usd, lv.touches, lv.kind)
    sig.stop_clusters = [swept] + [s for s in sig.stop_clusters if abs(s[0] - swept[0]) > 1e-12][:1]
    if side == "long":
        sl = wick - p["sl_buffer_atr"] * a
        risk = max(price - sl, price * p["min_sl_pct"] / 100)
        sl = price - risk
        targets = [q for q, _ in ent if q >= price + p["tp_min_r"] * risk]
        targets += [h.price for h in high_lv if h.price >= price + p["tp_min_r"] * risk]
        tp = min(targets) if targets else price + p["tp_default_r"] * risk
        tp = min(tp, price + p["tp_max_r"] * risk)
    else:
        sl = wick + p["sl_buffer_atr"] * a
        risk = max(sl - price, price * p["min_sl_pct"] / 100)
        sl = price + risk
        targets = [q for q, _ in ent if q <= price - p["tp_min_r"] * risk]
        targets += [l.price for l in low_lv if l.price <= price - p["tp_min_r"] * risk]
        tp = max(targets) if targets else price - p["tp_default_r"] * risk
        tp = max(tp, price - p["tp_max_r"] * risk)

    tp_pct = abs(tp - price) / price * 100
    if tp_pct < p.get("min_tp_pct", 0):
        sig.score = min(score, 50)
        sig.reason = f"target {tp_pct:.2f}% too close to cover fees"
        return sig

    risk_pct = risk / price * 100
    cost_pct = p.get("cost_pct", 0)
    if p.get("max_cost_r") and cost_pct and cost_pct / risk_pct > p["max_cost_r"]:
        sig.score = min(score, 50)
        sig.reason = f"stop too tight: fees would eat {100 * cost_pct / risk_pct:.0f}% of the risk"
        return sig

    sl_frac = risk / price
    lev = max(1, min(m.leverage, int(p["liq_safety"] / sl_frac)))
    rr = abs(tp - price) / risk

    sig.side = side
    sig.score = score
    sig.sl = sl
    sig.tp = tp
    sig.leverage = lev
    sig.sweep_px = wick
    sig.level_px = lv.price
    sig.level_touches = lv.touches
    sig.level_usd = lv.usd
    d.update(rr=round(rr, 2), sl_pct=round(sl_frac * 100, 3), lev_cut=lev < m.leverage)
    sig.details.update(d)
    word = "low" if side == "long" else "high"
    sig.reason = (f"swept {lv.touches}-touch {word} · vol x{d.get('volume_x', 1):.1f}"
                  + (f" · OI {d['oi_change_pct']:+.2f}%" if "oi_change_pct" in d else "")
                  + (f" · funding {d['funding_8h_pct']:+.4f}%/8h" if "funding_8h_pct" in d else ""))
    return sig

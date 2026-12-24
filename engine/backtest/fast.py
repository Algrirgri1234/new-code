"""Fast screen for the trend strategy: same signal formulas as TrendStrategy, computed in one pass per market
(O(N log W) instead of O(N x history) per bar), with a simplified portfolio. Used to answer "is this timeframe or
setting worth a full event-driven test?" in seconds instead of hours.

What it keeps from the engine: every signal rule (momentum across lookbacks scaled by EWMA volatility, agreement,
efficiency-ratio regime, volatility-percentile half size, hysteresis, edge after round-trip costs, beta calibrated
on the training window only), vol targeting with the fractional-Kelly cap, per-asset / sector / gross caps, the
rebalance band and the daily resize slot.

What it simplifies (all listed so nobody mistakes it for the real thing):
- fills at the next bar's start at the close price, paying `cost_bps` per side on every change in position
  (default 6.5 = taker 4.5 + slippage 2: pessimistic for the engine, which tries maker orders first)
- correlations between markets: one average correlation measured on the training window
- no funding payments, no order-book depth checks, no partial fills
A timeframe that fails here will fail in the engine. One that passes still needs the full test.
"""
from __future__ import annotations

import math
from bisect import bisect_right, insort
from collections import deque
from typing import Dict, List, Optional, Sequence, Tuple

from ..signals.features import BARS_PER_YEAR


def features(closes: Sequence[float], lookbacks: Sequence[int], halflife: int, er_window: int, vpct_window: int,
             sub: int = 20) -> Dict[str, list]:
    """Per bar i (known at its close): vol, momentum per lookback, efficiency ratio, vol percentile."""
    n = len(closes)
    lam = 0.5 ** (1.0 / halflife)
    vol = [None] * n
    S = W = 0.0
    r = [0.0] * n
    for i in range(1, n):
        a, b = closes[i - 1], closes[i]
        x = math.log(b / a) if a > 0 and b > 0 else 0.0
        r[i] = x
        S, W = lam * S + x * x, lam * W + 1.0
        if i >= max(10, halflife // 2):
            vol[i] = math.sqrt(S / W)
    path = [0.0] * n
    for i in range(1, n):
        path[i] = path[i - 1] + abs(closes[i] - closes[i - 1])
    er = [None] * n
    for i in range(er_window, n):
        p = path[i] - path[i - er_window]
        er[i] = abs(closes[i] - closes[i - er_window]) / p if p > 0 else 0.0
    # rolling percentile of the 20-bar sum of squared returns among the last vpct_window+1 readings
    vp = [None] * n
    sq = [0.0] * n
    for i in range(1, n):
        sq[i] = sq[i - 1] + r[i] * r[i]
    win: deque = deque()
    srt: List[float] = []
    for i in range(sub, n):
        v = sq[i] - sq[i - sub]
        win.append(v)
        insort(srt, v)
        if len(win) > vpct_window + 1:
            old = win.popleft()
            del srt[bisect_right(srt, old) - 1]
        if i >= vpct_window + sub:
            vp[i] = bisect_right(srt, v) / len(srt)
    moms = {lb: [math.log(closes[i] / closes[i - lb]) if i >= lb and closes[i - lb] > 0 else None for i in range(n)]
            for lb in lookbacks}
    return {"vol": vol, "er": er, "vp": vp, "mom": moms, "r": r}


def raw_signal(f: dict, i: int, lookbacks: Sequence[int]) -> Optional[Tuple[float, float]]:
    """(s in [-1, 1], agreement) at bar i, or None while warming up."""
    v = f["vol"][i]
    if not v:
        return None
    zs = []
    for lb in lookbacks:
        m = f["mom"][lb][i]
        if m is None:
            continue
        zs.append(max(-1.0, min(1.0, m / (v * lb ** 0.5))))
    if not zs:
        return None
    s = sum(zs) / len(zs)
    agree = abs(sum(1 if z > 0 else -1 if z < 0 else 0 for z in zs)) / len(zs)
    return s, agree


def calibrate_beta(f: dict, closes: Sequence[float], lookbacks, horizon: int, lo: int, hi: int, warm: int) -> float:
    num, den = calibrate_parts(f, closes, lookbacks, horizon, lo, hi, warm)
    return num / den if den > 0 else 0.0


def calibrate_parts(f: dict, closes: Sequence[float], lookbacks, horizon: int, lo: int, hi: int, warm: int):
    """sum(s*y), sum(s^2) with y = forward horizon log return / horizon vol, using bars [lo, hi) whose forward
    window also ends before hi (nothing from the test window). The engine pools these over all markets."""
    num = den = 0.0
    for i in range(max(lo, warm), hi - horizon, 3):
        rs = raw_signal(f, i, lookbacks)
        v = f["vol"][i]
        if not rs or not v:
            continue
        y = math.log(closes[i + horizon] / closes[i]) / (v * horizon ** 0.5)
        num += rs[0] * y
        den += rs[0] * rs[0]
    return num, den


def decide(f: dict, i: int, p: dict, beta: float, cost_bps: float, prev: int):
    """The strategy's rules at bar i. Returns (direction, strength, confidence, edge_net_bps)."""
    rs = raw_signal(f, i, p["lookbacks"])
    er, vp = f["er"][i], f["vp"][i]
    if rs is None or er is None or vp is None:
        return 0, 0.0, 0.0, 0.0
    s, agree = rs
    high = vp >= p["high_vol_pct"]
    trending = er >= p["er_min"]
    sigma_h = f["vol"][i] * p["horizon"] ** 0.5 * 1e4
    edge_net = abs(beta * s * sigma_h) - cost_bps
    d = 1 if s > 0 else -1 if s < 0 else 0
    if prev != 0 and d == prev:
        flat = er < p["er_min"] * p["exit_er_frac"] or edge_net <= 0
    else:
        flat = (not trending) or agree < p["min_agreement"] or edge_net < p["min_edge_bps"]
    if d < 0 and not p["allow_short"]:
        flat = True
    if flat or d == 0:
        return 0, 0.0, 0.0, edge_net
    conf = max(0.25, min(1.0, agree * min(1.0, er / max(p["er_min"] * 2, 1e-9))))
    strength = min(1.0, abs(s)) * (0.5 if high else 1.0)
    return d, strength, conf, edge_net


def avg_corr(rets: Dict[str, list], lo: int, hi: int) -> float:
    syms = list(rets)
    cs = []
    for a in range(len(syms)):
        for b in range(a + 1, len(syms)):
            x, y = rets[syms[a]][lo:hi], rets[syms[b]][lo:hi]
            pairs = [(u, v) for u, v in zip(x, y) if u is not None and v is not None]
            if len(pairs) < 50:
                continue
            mx = sum(u for u, _ in pairs) / len(pairs)
            my = sum(v for _, v in pairs) / len(pairs)
            sx = math.sqrt(sum((u - mx) ** 2 for u, _ in pairs))
            sy = math.sqrt(sum((v - my) ** 2 for _, v in pairs))
            if sx > 0 and sy > 0:
                cs.append(sum((u - mx) * (v - my) for u, v in pairs) / (sx * sy))
    return sum(cs) / len(cs) if cs else 0.3


def simulate(data: dict, p: dict, risk: dict, betas: Dict[str, float], lo: int, hi: int, warm: int,
             cost_bps: float, rho: float) -> dict:
    """Portfolio from bar lo to hi (decisions at closes, positions earn the next bar's return)."""
    syms, closes, feats, sector = data["syms"], data["closes"], data["feats"][tuple(p["lookbacks"])], data["sector"]
    bpy = BARS_PER_YEAR[data["tf"]]
    hy = p["horizon"] / bpy
    w = {s: 0.0 for s in syms}
    prev = {s: 0 for s in syms}
    eq, curve, cost_paid, turnover, n_trades = 1.0, [], 0.0, 0.0, 0
    rt_cost = 2 * cost_bps
    for i in range(max(lo, warm), hi - 1):
        target = {}
        for s in syms:
            c = closes[s]
            if c[i] is None or c[i + 1] is None or feats[s]["vol"][i] is None:
                target[s] = 0.0
                continue
            d, st, cf, edge = decide(feats[s], i, p, max(betas.get(s, 0.0), 0.0), rt_cost, prev[s])
            prev[s] = d
            if d == 0:
                target[s] = 0.0
                continue
            if "fixed_w" in risk:                       # fixed dollars per coin: direction from the strategy only
                target[s] = d * risk["fixed_w"]
                continue
            va = feats[s]["vol"][i] * math.sqrt(bpy)
            raw = d * st * cf
            vt = abs(raw) * risk["target_vol"] / va
            var_h = va * va * hy
            kelly = min(risk["kelly_fraction"] * (edge / 1e4) / var_h, risk["kelly_cap"]) if edge > 0 else 0.0
            target[s] = (min(vt, kelly) if kelly > 0 else 0.0) * d
        vols = {s: feats[s]["vol"][i] * math.sqrt(bpy) for s in syms if feats[s]["vol"][i]}
        act = [s for s in syms if target[s] and s in vols]
        var = sum(target[a] * target[b] * vols[a] * vols[b] * (1.0 if a == b else rho) for a in act for b in act)
        pv = math.sqrt(max(var, 0.0))
        k = risk["target_vol"] / pv if pv > risk["target_vol"] and "fixed_w" not in risk else 1.0
        for s in syms:
            target[s] = max(-risk["max_asset"], min(risk["max_asset"], target[s] * k))
        gross_sec: Dict[str, float] = {}
        for s in syms:
            gross_sec[sector[s]] = gross_sec.get(sector[s], 0.0) + abs(target[s])
        for s in syms:
            if gross_sec[sector[s]] > risk["max_sector"]:
                target[s] *= risk["max_sector"] / gross_sec[sector[s]]
        g = sum(abs(x) for x in target.values())
        if g > risk["max_gross"]:
            target = {s: x * risk["max_gross"] / g for s, x in target.items()}
        resize_slot = i % risk["resize_every"] == 0
        cost = 0.0
        for s in syms:
            cur, tgt = w[s], target[s]
            change = (cur == 0) != (tgt == 0) or (cur * tgt < 0)
            band = abs(tgt - cur) > risk["band"] * abs(tgt) and abs(tgt - cur) > risk["min_trade"]
            if change or (band and resize_slot):
                cost += abs(tgt - cur) * cost_bps / 1e4
                turnover += abs(tgt - cur)
                n_trades += 1
                w[s] = tgt
        ret = sum(w[s] * (closes[s][i + 1] / closes[s][i] - 1) for s in syms if w[s] and closes[s][i + 1])
        eq *= (1 + ret - cost)
        cost_paid += cost
        curve.append((data["times"][i + 1], eq))
    return {"curve": curve, "cost": cost_paid, "turnover": turnover, "trades": n_trades}


def stats(curve: List[Tuple[int, float]], tf: str, years: float) -> dict:
    if len(curve) < 3:
        return {"return": 0.0, "cagr": 0.0, "sharpe": 0.0, "max_dd": 0.0}
    rets = [b[1] / a[1] - 1 for a, b in zip(curve, curve[1:])]
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)) or 1e-12
    peak, mdd = curve[0][1], 0.0
    for _, e in curve:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    tot = curve[-1][1] / curve[0][1] - 1
    return {"return": tot, "cagr": (1 + tot) ** (1 / max(years, 1e-9)) - 1 if tot > -1 else -1.0,
            "sharpe": mu / sd * math.sqrt(BARS_PER_YEAR[tf]), "max_dd": mdd}

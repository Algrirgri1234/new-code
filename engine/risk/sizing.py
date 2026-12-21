"""Position sizing: volatility targeting, capped fractional Kelly, and correlation-aware portfolio scaling."""
from __future__ import annotations

import math
from typing import Dict


def vol_target_notional(equity: float, weight: float, asset_vol_ann: float, target_vol: float) -> float:
    """Notional so that this position alone runs at `target_vol * |weight|` annualized volatility."""
    if equity <= 0 or asset_vol_ann <= 0:
        return 0.0
    return equity * weight * target_vol / asset_vol_ann


def fractional_kelly_notional(equity: float, edge: float, variance: float, fraction: float, cap: float) -> float:
    """Kelly for a continuous bet: f* = edge / variance (both over the same horizon, as fractions).
    Returns the notional for `fraction` of Kelly, never more than `cap` x equity. Negative edge -> 0."""
    if equity <= 0 or variance <= 0 or edge <= 0:
        return 0.0
    f = fraction * edge / variance
    return equity * min(f, cap)


def portfolio_vol(weights: Dict[str, float], vols: Dict[str, float], corr: Dict[tuple, float]) -> float:
    """Annualized volatility of a portfolio given notional/equity weights, annualized vols and correlations."""
    syms = [s for s, w in weights.items() if w and vols.get(s)]
    var = 0.0
    for a in syms:
        for b in syms:
            rho = 1.0 if a == b else corr.get((a, b), corr.get((b, a), 0.0))
            var += weights[a] * weights[b] * vols[a] * vols[b] * rho
    return math.sqrt(max(var, 0.0))


def scale_to_target(weights: Dict[str, float], vols: Dict[str, float], corr: Dict[tuple, float],
                    target_vol: float) -> Dict[str, float]:
    """Shrink all weights together so the portfolio does not exceed the volatility target
    (correlated positions stack risk; this is where that is paid for)."""
    pv = portfolio_vol(weights, vols, corr)
    if pv <= target_vol or pv == 0:
        return dict(weights)
    k = target_vol / pv
    return {s: w * k for s, w in weights.items()}


def cap_groups(weights: Dict[str, float], groups: Dict[str, str], cap: float) -> Dict[str, float]:
    """Scale each group (e.g. sector) so its gross weight is at most `cap`."""
    out = dict(weights)
    gross: Dict[str, float] = {}
    for s, w in weights.items():
        gross[groups.get(s, s)] = gross.get(groups.get(s, s), 0.0) + abs(w)
    for s, w in weights.items():
        g = gross[groups.get(s, s)]
        if g > cap:
            out[s] = w * cap / g
    return out


def cap_gross(weights: Dict[str, float], cap: float) -> Dict[str, float]:
    g = sum(abs(w) for w in weights.values())
    return {s: w * cap / g for s, w in weights.items()} if g > cap else dict(weights)

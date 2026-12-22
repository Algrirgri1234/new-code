"""Is a backtest result robust, or one lucky ordering of returns?

- Monte Carlo: resample the out-of-sample daily returns in blocks (block bootstrap keeps short streaks of
  dependence intact) thousands of times, and look at the spread of final return and max drawdown. A strategy
  whose 5th-percentile path loses a lot, or that loses in many paths, has no reliable edge even if the one
  historical path looked fine.
- Cost stress: the same walk-forward with fees and slippage doubled and latency x4. An edge that disappears when
  costs double was mostly the cost assumption.
"""
from __future__ import annotations

import copy
import random
from typing import Dict, List, Sequence, Tuple

DAY = 86_400_000


def daily_returns(curve: Sequence[Tuple[int, float]]) -> List[float]:
    """Equity curve [(t, equity)] -> one return per UTC day (last mark of each day)."""
    last: Dict[int, float] = {}
    for t, e in curve:
        last[t // DAY] = e
    days = sorted(last)
    return [last[b] / last[a] - 1 for a, b in zip(days, days[1:]) if last[a] > 0]


def _max_dd(path: Sequence[float]) -> float:
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in path:
        eq *= 1 + r
        peak = max(peak, eq)
        mdd = max(mdd, 1 - eq / peak)
    return mdd


def _pct(xs: List[float], q: float) -> float:
    xs = sorted(xs)
    i = min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))
    return xs[i]


def monte_carlo(rets: Sequence[float], n_paths: int = 2000, block: int = 5, seed: int = 7) -> dict:
    """Block-bootstrap paths of the same length as the history."""
    rets = list(rets)
    if len(rets) < block * 2:
        return {"paths": 0}
    rng = random.Random(seed)
    n = len(rets)
    finals, dds = [], []
    for _ in range(n_paths):
        path: List[float] = []
        while len(path) < n:
            i = rng.randrange(0, n - block + 1)
            path.extend(rets[i:i + block])
        path = path[:n]
        eq = 1.0
        for r in path:
            eq *= 1 + r
        finals.append(eq - 1)
        dds.append(_max_dd(path))
    return {"paths": n_paths, "days": n,
            "return_p5": _pct(finals, 0.05), "return_p50": _pct(finals, 0.5), "return_p95": _pct(finals, 0.95),
            "max_dd_p50": _pct(dds, 0.5), "max_dd_p95": _pct(dds, 0.95),
            "p_loss": sum(1 for x in finals if x < 0) / n_paths}


def stressed(cfg, fee_mult: float = 2.0, slip_mult: float = 2.0, latency_mult: float = 4.0):
    c = copy.deepcopy(cfg)
    c.exec.maker_fee_bps *= fee_mult
    c.exec.taker_fee_bps *= fee_mult
    c.exec.slippage_bps *= slip_mult
    c.exec.latency_ms = int(c.exec.latency_ms * latency_mult)
    return c


def fmt_mc(m: dict) -> str:
    if not m.get("paths"):
        return "not enough days for Monte Carlo"
    return (f"{m['paths']} resampled paths of {m['days']} days: return p5 {100 * m['return_p5']:+.1f}% · "
            f"median {100 * m['return_p50']:+.1f}% · p95 {100 * m['return_p95']:+.1f}% · "
            f"max DD median {100 * m['max_dd_p50']:.1f}% / p95 {100 * m['max_dd_p95']:.1f}% · "
            f"chance of a loss {100 * m['p_loss']:.0f}%")

"""Performance measured the way it matters: after fees, slippage and funding."""
from __future__ import annotations

import math
from typing import Dict, List, Tuple

YEAR_MS = 365 * 86_400_000


def metrics(curve: List[Tuple[int, float]], fees: float = 0.0, funding: float = 0.0, traded: float = 0.0,
            trades: int = 0) -> Dict[str, float]:
    """curve: (time, equity) at regular marks."""
    if len(curve) < 3:
        return {"return": 0.0, "cagr": 0.0, "vol": 0.0, "sharpe": 0.0, "sortino": 0.0, "max_dd": 0.0,
                "calmar": 0.0, "fees": fees, "funding": funding, "turnover": 0.0, "trades": trades, "years": 0.0}
    t0, e0 = curve[0]
    t1, e1 = curve[-1]
    years = max((t1 - t0) / YEAR_MS, 1e-9)
    rets = [math.log(b / a) for (_, a), (_, b) in zip(curve, curve[1:]) if a > 0 and b > 0]
    per_year = len(rets) / years
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / max(1, len(rets) - 1))
    down = [r for r in rets if r < 0]
    dsd = math.sqrt(sum(r * r for r in down) / max(1, len(rets)))
    peak, mdd = e0, 0.0
    for _, e in curve:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak if peak > 0 else 0)
    total = e1 / e0 - 1
    try:
        cagr = (e1 / e0) ** (1 / years) - 1 if e1 > 0 else -1.0
    except OverflowError:
        cagr = float("inf")
    avg_eq = sum(e for _, e in curve) / len(curve)
    return {
        "return": total, "cagr": cagr, "vol": sd * math.sqrt(per_year),
        "sharpe": (mu / sd * math.sqrt(per_year)) if sd > 0 else 0.0,
        "sortino": (mu / dsd * math.sqrt(per_year)) if dsd > 0 else 0.0,
        "max_dd": mdd, "calmar": (cagr / mdd) if mdd > 0 else 0.0,
        "fees": fees, "funding": funding, "turnover": (traded / avg_eq / years) if avg_eq > 0 else 0.0,
        "trades": trades, "years": years,
    }


def fmt(m: Dict[str, float]) -> str:
    return (f"return {100 * m['return']:+6.1f}%  CAGR {100 * m['cagr']:+6.1f}%  vol {100 * m['vol']:5.1f}%  "
            f"Sharpe {m['sharpe']:5.2f}  maxDD {100 * m['max_dd']:5.1f}%  fees {m['fees']:7.2f}  "
            f"funding {m['funding']:+7.2f}  turnover {m['turnover']:5.1f}x/yr  trades {m['trades']}")

"""Alpha combiner: several strategies' signals for one symbol -> one signal the portfolio trades.

Weights: each strategy's base weight x its confidence, then shared out among strategies that are correlated with
each other (two strategies that always agree are one opinion, not two). Conflict penalty: when the weighted
votes disagree, confidence is cut by how much they disagree, and below `min_agreement` the result is FLAT.
"""
from __future__ import annotations

from collections import Counter
from typing import Dict, List, Optional, Tuple

from ..core.events import Direction, Signal


def combine(signals: List[Signal], weights: Optional[Dict[str, float]] = None,
            corr: Optional[Dict[Tuple[str, str], float]] = None, min_agreement: float = 0.34,
            conflict_power: float = 1.0) -> Optional[Signal]:
    if not signals:
        return None
    sym, t = signals[0].symbol, max(s.t for s in signals)
    weights, corr = weights or {}, corr or {}
    ids = [s.strategy_id for s in signals]

    def rho(a, b):
        return max(0.0, corr.get((a, b), corr.get((b, a), 0.0)))

    w = {}
    for s in signals:
        crowd = 1.0 + sum(rho(s.strategy_id, o) for o in ids if o != s.strategy_id)
        w[s.strategy_id] = weights.get(s.strategy_id, 1.0) * s.confidence / crowd
    active = [s for s in signals if s.sign != 0 and w[s.strategy_id] > 0]
    total_w = sum(w[s.strategy_id] for s in signals) or 1.0
    regime = Counter(s.regime for s in signals).most_common(1)[0][0]
    feats = {f"{s.strategy_id}.dir": float(s.sign) for s in signals}
    if not active:
        return Signal(sym, t, "combo", Direction.FLAT, 0.0, 0.0, max(s.horizon_ms for s in signals), 0.0, regime,
                      feats, reason="all inputs flat", reason_code="COMBO_FLAT")
    net = sum(w[s.strategy_id] * s.sign * s.strength for s in active)
    gross = sum(w[s.strategy_id] * s.strength for s in active)
    agreement = abs(net) / gross if gross > 0 else 0.0
    feats["agreement"] = round(agreement, 4)
    if agreement < min_agreement or net == 0:
        return Signal(sym, t, "combo", Direction.FLAT, 0.0, 0.0, max(s.horizon_ms for s in active), 0.0, regime,
                      feats, reason=f"inputs conflict (agreement {agreement:.2f})", reason_code="COMBO_CONFLICT")
    sign = 1 if net > 0 else -1
    aw = sum(w[s.strategy_id] for s in active)
    conf = sum(w[s.strategy_id] * s.confidence for s in active) / aw * agreement ** conflict_power
    edge = sum(w[s.strategy_id] * s.sign * s.expected_edge_bps for s in active) / aw * sign
    agreeing = [s for s in active if s.sign == sign]
    horizon = int(sum(w[s.strategy_id] * s.horizon_ms for s in agreeing) / sum(w[s.strategy_id] for s in agreeing))
    slips = [s.max_slippage_bps for s in agreeing if s.max_slippage_bps > 0]
    return Signal(sym, t, "combo", Direction.of(sign), min(1.0, abs(net) / total_w), min(1.0, conf), horizon,
                  round(edge, 2), regime, feats, reason=" | ".join(f"{s.strategy_id}:{s.direction.value}" for s in active),
                  reason_code="COMBO_" + Direction.of(sign).value, max_slippage_bps=min(slips) if slips else 0.0)

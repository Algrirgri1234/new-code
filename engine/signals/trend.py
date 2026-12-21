"""Time-series momentum (trend following) on multi-day lookbacks.

Hypothesis: crypto prices under-react and then herd: news, leverage and liquidations make moves persist for
days to weeks, so the sign of recent returns predicts the next weeks slightly better than chance.
Regime: works when markets trend (high efficiency ratio); loses in choppy ranges and on sharp V-shaped reversals.
Edge after costs is estimated as beta * signal * volatility over the horizon, minus round-trip costs; beta is
calibrated on past data only (walk-forward).
"""
from __future__ import annotations



from ..config import StrategyCfg
from ..core.events import TF_MS, Signal
from .features import efficiency_ratio, ewma_vol, log_returns, momentum, rolling_vol_percentile
from .history import HistoryView


class TrendStrategy:
    name = "trend"

    def __init__(self, cfg: StrategyCfg, cost_bps: float):
        self.cfg = cfg
        self.cost_bps = cost_bps            # round trip, used to net the expected edge
        self.last_dir = {}                  # the side this strategy last asked for, per symbol (for hysteresis)

    def on_close(self, symbol: str, view: HistoryView, t: int) -> Signal:
        c = self.cfg
        closes = view.closes(symbol, c.tf, c.warmup_bars + max(c.lookbacks) + 5)
        horizon_ms = c.horizon_bars * TF_MS[c.tf]
        if len(closes) < c.warmup_bars:
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, 0.0, "no_data",
                          reason=f"warming up ({len(closes)}/{c.warmup_bars} bars)")
        rets = log_returns(closes)
        vol = ewma_vol(rets, c.vol_halflife)
        moms = [momentum(closes, lb) for lb in c.lookbacks]
        moms = [m for m in moms if m is not None]
        er = efficiency_ratio(closes, c.er_window) or 0.0
        vpct = rolling_vol_percentile(rets, c.vol_pct_window) or 0.5
        if not vol or not moms:
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, 0.0, "no_data", reason="not enough data")

        # signal in [-1, 1]: average of lookback signs, each scaled by how big the move was vs. volatility
        scaled = []
        for lb, m in zip(c.lookbacks, moms):
            z = m / (vol * lb ** 0.5)
            scaled.append(max(-1.0, min(1.0, z)))
        s = sum(scaled) / len(scaled)
        agreement = abs(sum(1 if x > 0 else -1 if x < 0 else 0 for x in scaled)) / len(scaled)

        regime = "trend" if er >= c.er_min else "range"
        if vpct >= c.high_vol_pct:
            regime = "high_vol" if regime == "trend" else "range"

        sigma_h_bps = vol * c.horizon_bars ** 0.5 * 1e4
        edge = c.edge_beta * s * sigma_h_bps            # signed, before costs
        edge_net = abs(edge) - self.cost_bps
        direction = 1 if s > 0 else -1 if s < 0 else 0
        feats = dict(signal=round(s, 4), agreement=agreement, er=round(er, 3), vol_pct=round(vpct, 3),
                     vol_bar=vol, sigma_h_bps=round(sigma_h_bps, 1), edge_gross_bps=round(edge, 1))
        feats.update({f"mom_{lb}": round(m, 5) for lb, m in zip(c.lookbacks, moms)})

        why = []
        prev = self.last_dir.get(symbol, 0)
        holding = prev != 0 and direction == prev
        if holding:
            # already in this trend: stay until it really fades (hysteresis keeps costs down)
            if er < c.er_min * c.exit_er_frac:
                why.append(f"trend faded (efficiency {er:.2f} < {c.er_min * c.exit_er_frac:.2f})")
            if edge_net <= 0:
                why.append(f"edge gone ({edge_net:.0f}bps after costs)")
        else:
            if regime == "range":
                why.append(f"range (efficiency {er:.2f} < {c.er_min})")
            if agreement < c.min_agreement:
                why.append(f"lookbacks disagree ({agreement:.2f})")
            if edge_net < c.min_edge_bps:
                why.append(f"edge {edge_net:.0f}bps after costs < {c.min_edge_bps:.0f}")
        if direction < 0 and not c.allow_short:
            why.append("shorts disabled")
        if why:
            self.last_dir[symbol] = 0
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, round(edge_net, 1), regime, feats,
                          reason="flat: " + "; ".join(why))
        self.last_dir[symbol] = direction

        confidence = max(0.25, min(1.0, agreement * min(1.0, er / max(c.er_min * 2, 1e-9))))
        strength = min(1.0, abs(s)) * (0.5 if regime == "high_vol" else 1.0)
        return Signal(symbol, t, self.name, direction, round(strength, 4), round(confidence, 4), horizon_ms,
                      round(edge_net, 1), regime, feats,
                      reason=f"{'long' if direction > 0 else 'short'}: trend {s:+.2f}, agreement {agreement:.2f}, "
                             f"efficiency {er:.2f}, edge {edge_net:.0f}bps")

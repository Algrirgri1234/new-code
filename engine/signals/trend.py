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
from .regime import HIGH_VOL_CHOP, ILLIQUID_SHOCK, TRENDING, UNKNOWN, classify_bars


class TrendStrategy:
    name = "trend"

    def __init__(self, cfg: StrategyCfg, cost_bps: float, shocked=lambda symbol: ""):
        self.cfg = cfg
        self.shocked = shocked              # liquidity monitor: non-empty reason = ILLIQUID_SHOCK
        self.cost_bps = cost_bps            # round trip, used to net the expected edge
        self.last_dir = {}                  # the side this strategy last asked for, per symbol (for hysteresis)

    def on_close(self, symbol: str, view: HistoryView, t: int) -> Signal:
        c = self.cfg
        closes = view.closes(symbol, c.tf, c.warmup_bars + max(c.lookbacks) + 5)
        horizon_ms = c.horizon_bars * TF_MS[c.tf]
        if len(closes) < c.warmup_bars:
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, 0.0, UNKNOWN,
                          reason=f"warming up ({len(closes)}/{c.warmup_bars} bars)", reason_code="WARMUP")
        rets = log_returns(closes)
        vol = ewma_vol(rets, c.vol_halflife)
        moms = [momentum(closes, lb) for lb in c.lookbacks]
        moms = [m for m in moms if m is not None]
        er = efficiency_ratio(closes, c.er_window) or 0.0
        vpct = rolling_vol_percentile(rets, c.vol_pct_window) or 0.5
        if not vol or not moms:
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, 0.0, UNKNOWN, reason="not enough data",
                          reason_code="NO_DATA")

        # signal in [-1, 1]: average of lookback signs, each scaled by how big the move was vs. volatility
        scaled = []
        for lb, m in zip(c.lookbacks, moms):
            z = m / (vol * lb ** 0.5)
            scaled.append(max(-1.0, min(1.0, z)))
        s = sum(scaled) / len(scaled)
        agreement = abs(sum(1 if x > 0 else -1 if x < 0 else 0 for x in scaled)) / len(scaled)

        reg = classify_bars(closes, c.er_window, c.er_min, c.vol_pct_window, c.high_vol_pct)
        regime = reg.label
        shock = self.shocked(symbol)
        if shock:
            regime = ILLIQUID_SHOCK

        sigma_h_bps = vol * c.horizon_bars ** 0.5 * 1e4
        edge = c.edge_beta * s * sigma_h_bps            # signed, before costs
        edge_net = abs(edge) - self.cost_bps
        direction = 1 if s > 0 else -1 if s < 0 else 0
        feats = dict(signal=round(s, 4), agreement=agreement, er=round(er, 3), vol_pct=round(vpct, 3),
                     vr=round(reg.vr, 3) if reg.vr else 0.0,
                     vol_bar=vol, sigma_h_bps=round(sigma_h_bps, 1), edge_gross_bps=round(edge, 1))
        feats.update({f"mom_{lb}": round(m, 5) for lb, m in zip(c.lookbacks, moms)})

        why, code = [], ""
        prev = self.last_dir.get(symbol, 0)
        holding = prev != 0 and direction == prev
        if holding:
            # already in this trend: stay until it really fades (hysteresis keeps costs down)
            if er < c.er_min * c.exit_er_frac:
                why.append(f"trend faded (efficiency {er:.2f} < {c.er_min * c.exit_er_frac:.2f})")
                code = code or "FLAT_FADED"
            if edge_net <= 0:
                why.append(f"edge gone ({edge_net:.0f}bps after costs)")
                code = code or "FLAT_NO_EDGE"
        else:
            if regime != TRENDING and regime != ILLIQUID_SHOCK:
                why.append(f"{regime.lower()} (efficiency {er:.2f} < {c.er_min})")
                code = code or ("FLAT_CHOP" if regime == HIGH_VOL_CHOP else "FLAT_RANGE")
            if agreement < c.min_agreement:
                why.append(f"lookbacks disagree ({agreement:.2f})")
                code = code or "FLAT_DISAGREE"
            if edge_net < c.min_edge_bps:
                why.append(f"edge {edge_net:.0f}bps after costs < {c.min_edge_bps:.0f}")
                code = code or "FLAT_NO_EDGE"
        if shock:
            why.append(f"illiquid: {shock}")
            code = "FLAT_ILLIQUID"
        if direction < 0 and not c.allow_short:
            why.append("shorts disabled")
            code = code or "FLAT_NO_SHORTS"
        if why:
            self.last_dir[symbol] = 0
            return Signal(symbol, t, self.name, 0, 0.0, 0.0, horizon_ms, round(edge_net, 1), regime, feats,
                          reason="flat: " + "; ".join(why), reason_code=code)
        self.last_dir[symbol] = direction

        confidence = max(0.25, min(1.0, agreement * min(1.0, er / max(c.er_min * 2, 1e-9))))
        strength = min(1.0, abs(s)) * (0.5 if reg.high_vol else 1.0)
        return Signal(symbol, t, self.name, direction, round(strength, 4), round(confidence, 4), horizon_ms,
                      round(edge_net, 1), regime, feats,
                      reason_code="TREND_LONG" if direction > 0 else "TREND_SHORT",
                      max_slippage_bps=round(max(2.0, 0.5 * edge_net), 1),
                      reason=f"{'long' if direction > 0 else 'short'}: trend {s:+.2f}, agreement {agreement:.2f}, "
                             f"efficiency {er:.2f}, edge {edge_net:.0f}bps")

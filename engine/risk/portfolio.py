"""Turns the latest signals into target positions and order intents (what to trade, not how)."""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Callable, Dict, List, Optional

from ..config import EngineCfg
from ..core.bus import EventBus
from ..core.events import TF_MS, Flatten, OrderIntent, OrderType, Side, Signal
from ..core.instruments import Instrument
from ..core.portfolio import Portfolio
from ..signals.features import annualize, correlation, ewma_vol, log_returns
from ..signals.history import HistoryView
from .sizing import cap_gross, cap_groups, fractional_kelly_notional, scale_to_target, vol_target_notional

log = logging.getLogger("engine.risk.portfolio")


class PortfolioConstructor:
    def __init__(self, cfg: EngineCfg, bus: EventBus, pf: Portfolio, view: HistoryView,
                 instruments: Dict[str, Instrument], pending_qty: Callable[[str], Decimal],
                 submit: Callable[[OrderIntent], None]):
        self.cfg, self.bus, self.pf, self.view, self.inst = cfg, bus, pf, view, instruments
        self.pending_qty = pending_qty          # signed quantity still working in open orders
        self.submit = submit                    # -> risk engine
        self.signals: Dict[str, Signal] = {}
        self.last_t = 0
        self.targets: Dict[str, float] = {}
        bus.subscribe(Signal, self.on_signal)
        bus.subscribe(Flatten, self.on_flatten)

    def on_signal(self, sig: Signal) -> None:
        if not sig.component:                    # inputs of a combined signal are audited, not traded
            self.signals[sig.symbol] = sig

    def ready(self, now: int, wait_ms: int = 60_000) -> Optional[int]:
        """The bar-close time to rebalance for, once every symbol reported for it (or after `wait_ms`)."""
        if not self.signals:
            return None
        t = max(s.t for s in self.signals.values())
        if t <= self.last_t:
            return None
        if all(s.t == t for s in self.signals.values()) or now - t >= wait_ms:
            return t
        return None

    # ---------------------------------------------------------------- sizing
    def _vols_and_corr(self, symbols: List[str]):
        tf = self.cfg.strategy.tf
        rets = {s: log_returns(self.view.closes(s, tf, self.cfg.risk.corr_window + 1)) for s in symbols}
        vols = {}
        for s, r in rets.items():
            v = ewma_vol(r, self.cfg.strategy.vol_halflife)
            if v:
                vols[s] = annualize(v, tf)
        corr = {}
        for i, a in enumerate(symbols):
            for b in symbols[i + 1:]:
                c = correlation(rets[a], rets[b])
                if c is not None:
                    corr[(a, b)] = c
        return vols, corr

    def budget(self, symbol: str) -> float:
        """fixed_usd sizing: the dollar amount this coin trades with."""
        from ..config import parse_budgets
        return parse_budgets(self.cfg.risk.coin_budgets).get(symbol, self.cfg.risk.coin_budget_usd)

    def target_weights(self) -> Dict[str, float]:
        """notional / equity per symbol, after vol targeting, Kelly cap, correlation scaling and caps.
        With sizing = fixed_usd: each coin the strategy wants to hold gets exactly its dollar budget (long or short),
        and the risk engine's caps still apply on top."""
        r = self.cfg.risk
        syms = sorted(self.signals)
        if r.sizing == "fixed_usd":
            eq = self.pf.equity()
            out = {}
            for s in syms:
                sig, b = self.signals[s], self.budget(s)
                out[s] = 0.0 if sig.sign == 0 or s not in self.inst or eq <= 0 or b <= 0 else sig.sign * b / eq
            return out
        vols, corr = self._vols_and_corr(syms)
        horizon_years = {s: sig.horizon_ms / (365 * 86_400_000) for s, sig in self.signals.items()}
        w: Dict[str, float] = {}
        for s in syms:
            sig = self.signals[s]
            if sig.sign == 0 or s not in vols or s not in self.inst:
                w[s] = 0.0
                continue
            raw = sig.sign * sig.strength * sig.confidence
            vt = vol_target_notional(1.0, raw, vols[s], r.target_vol)
            var_h = vols[s] ** 2 * horizon_years[s]
            kelly = fractional_kelly_notional(1.0, sig.expected_edge_bps / 1e4, var_h, r.kelly_fraction, r.kelly_cap)
            mag = min(abs(vt), kelly) if kelly > 0 else 0.0
            w[s] = mag * (1 if raw > 0 else -1)
        w = scale_to_target(w, vols, corr, r.target_vol)
        w = {s: max(-r.max_asset_frac, min(r.max_asset_frac, x)) for s, x in w.items()}
        w = cap_groups(w, {s: self.inst[s].sector for s in w if s in self.inst}, r.max_sector_frac)
        w = cap_gross(w, r.max_gross)
        return w

    # ---------------------------------------------------------------- intents
    def rebalance(self, t: int) -> List[OrderIntent]:
        self.last_t = t
        eq = self.pf.equity()
        if eq <= 0:
            return []
        weights = self.target_weights()
        self.targets = weights
        r, ex = self.cfg.risk, self.cfg.exec
        intents = []
        for s, w in weights.items():
            px = self.pf.marks.get(s)
            if not px or s not in self.inst:
                continue
            target_qty = w * eq / px                               # estimate (float)
            cur_exact = self.pf.qty(s) + self.pending_qty(s)       # ledger + working orders (exact)
            cur = float(cur_exact)
            if abs(cur * px) < self.inst[s].min_notional / 2:
                cur = 0.0                                          # dust is not a position
            delta = target_qty - cur
            cur_notional = abs(cur * px)
            trade_notional = abs(delta * px)
            flip = (target_qty > 0 > cur) or (target_qty < 0 < cur)
            close_all = target_qty == 0 and cur != 0
            opening = cur == 0 and target_qty != 0
            if not (flip or close_all or opening):
                if trade_notional < max(r.min_trade_frac * eq, r.rebalance_band * cur_notional):
                    continue
                if r.resize_every_bars > 1 and (t // TF_MS[self.cfg.strategy.tf]) % r.resize_every_bars:
                    continue                                       # resizing waits for the daily slot
            if close_all:
                qty = abs(cur_exact)                               # exact: closes to zero, no dust
                side = Side.of(-cur_exact)
            else:
                qty = self.inst[s].round_qty(abs(delta))
                side = Side.of(delta)
            if qty == 0:
                continue
            reduce_only = abs(target_qty) < abs(cur) and not flip
            algo = ex.large_order_algo if trade_notional > ex.twap_above_frac * eq else "passive"
            sig = self.signals.get(s)
            intent = OrderIntent(intent_id=f"{t}-{s}", symbol=s, side=side, qty=qty,
                                 order_type=OrderType.LIMIT, post_only=True, reduce_only=reduce_only,
                                 algo=algo, urgency=0.6 if (close_all or flip) else 0.2,
                                 reason=(sig.reason if sig else "") + f" | target {w:+.2f}x equity", t=t,
                                 expected_edge_bps=sig.expected_edge_bps if sig else 0.0,
                                 max_slippage_bps=sig.max_slippage_bps if sig else 0.0)
            intents.append(intent)
            self.submit(intent)
        return intents

    def on_flatten(self, ev: Flatten) -> None:
        for s, p in list(self.pf.positions.items()):
            if p.qty:
                self.submit(OrderIntent(intent_id=f"flat-{ev.t}-{s}", symbol=s, side=Side.of(-p.qty), qty=abs(p.qty),
                                        order_type=OrderType.MARKET, post_only=False, reduce_only=True, algo="market",
                                        urgency=1.0, reason=f"flatten: {ev.reason}", t=ev.t))

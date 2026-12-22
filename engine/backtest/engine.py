"""Event-driven backtest on candles, using the same signal, risk, OMS and paper-venue code as live.

Timeline for every bar [T, T+step):
  T+1s      a book built from the bar's OPEN is published: orders sent at the previous close fill here
            (taker fee + slippage + impact; latency respected), funding due since the last bar is paid
  T+step    the bar is published as CLOSED (plus a quote at its close): marks, equity, strategy signals,
            risk checks, new orders. Orders can't use that quote: they arrive after it (latency).
A strategy therefore only ever sees closed bars, and its orders only fill on later prices.
"""
from __future__ import annotations

import copy
from typing import Dict, List, Optional, Tuple

from ..config import EngineCfg
from ..core.clock import SimClock
from ..core.events import TF_MS, Bar, Book, Fill, Timer
from ..core.instruments import Instrument
from ..system import System
from .metrics import metrics


def run_backtest(cfg: EngineCfg, bars: Dict[str, List[Bar]], instruments: Dict[str, Instrument],
                 funding: Optional[Dict[str, List[Tuple[int, float]]]] = None, start: Optional[int] = None,
                 trade_start: Optional[int] = None, end: Optional[int] = None, spread_bps: float = 2.0,
                 depth_frac: float = 0.002, audit_memory: bool = False, raise_errors: bool = True) -> dict:
    cfg = copy.deepcopy(cfg)
    tf = cfg.strategy.tf
    step = TF_MS[tf]
    by_t: Dict[int, List[Bar]] = {}
    for sym, bs in bars.items():
        for b in bs:
            if (start is None or b.t >= start) and (end is None or b.t + step <= end):
                by_t.setdefault(b.t, []).append(b)
    times = sorted(by_t)
    if not times:
        return {"metrics": metrics([]), "curve": [], "fills": 0}
    trade_start = trade_start if trade_start is not None else times[0]
    clock = SimClock(times[0])
    sysm = System(cfg, clock.now, instruments, list(bars), bar_mode=True, force_algo="market",
                  audit_memory=audit_memory, raise_errors=raise_errors, alert_send=lambda text: None)
    fund_events = sorted((ft, s, r) for s, ev in (funding or {}).items() for ft, r in ev)
    fi = 0
    prev_vol: Dict[str, float] = {}
    curve: List[Tuple[int, float]] = []
    hs = spread_bps / 2 / 1e4
    fills = [0]
    sysm.bus.subscribe(Fill, lambda f: fills.__setitem__(0, fills[0] + 1))

    for T in times:
        clock.set(T + 1000)
        for b in by_t[T]:
            depth = prev_vol.get(b.symbol, 0.0) * depth_frac
            sysm.bus.publish(Book(b.symbol, T + 1000, b.o * (1 - hs), b.o * (1 + hs), 0, 0, depth, depth, 10.0, "bt"))
        sysm.bus.publish(Timer(T + 1000))
        while fi < len(fund_events) and fund_events[fi][0] <= T + 1000:
            ft, s, r = fund_events[fi]
            mark = sysm.pf.marks.get(s)
            if mark and ft >= trade_start:
                sysm.pf.apply_funding(s, r, mark)
                sysm.venue.apply_funding(s, r, mark)
            fi += 1
        clock.set(T + step)
        for b in by_t[T]:
            sysm.bus.publish(Bar(**{**b.__dict__, "closed": True}))
            prev_vol[b.symbol] = b.v * b.c
            depth = prev_vol[b.symbol] * depth_frac       # a quote at the close, so decisions see today's price
            sysm.bus.publish(Book(b.symbol, T + step, b.c * (1 - hs), b.c * (1 + hs), 0, 0, depth, depth, 10.0, "bt"))
        sysm.bus.publish(Timer(T + step))
        if T + step >= trade_start:
            curve.append((T + step, sysm.mark_equity(T + step)))
            sysm.maybe_rebalance(T + step, wait_ms=0)
    pf = sysm.pf
    m = metrics(curve, fees=float(pf.fees_total), funding=float(pf.funding_total), traded=float(pf.traded_notional),
                trades=fills[0])
    return {"metrics": m, "curve": curve, "fills": fills[0], "system": sysm,
            "kill": sysm.risk.state.get("kill"), "bus_errors": sysm.bus.errors}

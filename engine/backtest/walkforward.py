"""Walk-forward validation: choose settings on a training window, trade them on the NEXT window that the
choice never saw, roll forward, and judge the strategy only on the stitched out-of-sample results."""
from __future__ import annotations

import copy
import itertools
import math
from typing import Dict, List, Optional, Tuple

from ..config import EngineCfg
from ..core.events import TF_MS, Bar
from ..core.instruments import Instrument

from ..signals.history import HistoryView
from ..signals.trend import TrendStrategy
from .engine import run_backtest
from .metrics import metrics

DAY = 86_400_000


def calibrate_beta(cfg: EngineCfg, bars: Dict[str, List[Bar]], start: int, end: int) -> float:
    """Expected return per unit of signal, in volatility units over the horizon, estimated on [start, end) only.
    beta = sum(s * y) / sum(s^2), y = forward horizon return / horizon volatility. Forward returns that end
    after `end` are not used, so nothing from the test window leaks in."""
    sc = copy.deepcopy(cfg.strategy)
    sc.er_min, sc.min_agreement, sc.min_edge_bps, sc.edge_beta = 0.0, 0.0, -1e9, 0.0
    strat = TrendStrategy(sc, cost_bps=0.0)
    step, h = TF_MS[sc.tf], sc.horizon_bars
    num = den = 0.0
    for sym, bs in bars.items():
        clock = [0]
        view = HistoryView(lambda: clock[0], maxlen=max(800, sc.warmup_bars + max(sc.lookbacks) + 50))
        closes = [b.c for b in bs]
        for i, b in enumerate(bs):
            clock[0] = b.t + step
            view.add(Bar(**{**b.__dict__, "closed": True}))
            if b.t + step < start or i + h >= len(bs) or bs[i + h].t + step > end or i % 3:
                continue
            sig = strat.on_close(sym, view, b.t + step)
            s = sig.features.get("signal")
            vol = sig.features.get("vol_bar")
            if s is None or not vol:
                continue
            y = math.log(closes[i + h] / closes[i]) / (vol * math.sqrt(h))
            num += s * y
            den += s * s
    return num / den if den > 0 else 0.0


_G: dict = {}


def _score(p: dict) -> float:
    a, b, e = _G["win"]
    c = _with(_G["cfg"], {**p, "edge_beta": max(_G["beta"], 0.0)})
    r = run_backtest(c, _G["bars"], _G["inst"], _G["funding"], start=a, trade_start=b, end=e)
    return r["metrics"]["sharpe"] if r["metrics"]["trades"] else -1e9


def _map(fn, items):
    """Run the settings of one window in parallel (fork shares the data without copying it)."""
    import multiprocessing as mp
    import os
    n = min(len(items), int(os.getenv("WF_PROCS", "0")) or os.cpu_count() or 1)
    if n <= 1:
        return [fn(x) for x in items]
    try:
        with mp.get_context("fork").Pool(n) as pool:
            return pool.map(fn, items)
    except Exception:
        return [fn(x) for x in items]


def _with(cfg: EngineCfg, params: dict) -> EngineCfg:
    c = copy.deepcopy(cfg)
    for k, v in params.items():
        setattr(c.strategy, k, v)
    return c


def walk_forward(cfg: EngineCfg, bars: Dict[str, List[Bar]], instruments: Dict[str, Instrument],
                 funding: Optional[Dict[str, List[Tuple[int, float]]]] = None, train_days: int = 365,
                 test_days: int = 90, grid: Optional[Dict[str, list]] = None, log=print) -> dict:
    grid = grid or {"er_min": [0.15, 0.25, 0.35], "lookbacks": [[6, 18, 42, 90], [18, 42, 90, 180]]}
    keys = list(grid)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*(grid[k] for k in keys))]
    step = TF_MS[cfg.strategy.tf]
    first = min(b.t for bs in bars.values() for b in bs[:1])
    last = max(b.t for bs in bars.values() for b in bs[-1:]) + step
    warm = (cfg.strategy.warmup_bars + 200) * step
    t = first + warm + train_days * DAY
    windows = []
    while t + test_days * DAY <= last:
        windows.append((t - train_days * DAY, t, t + test_days * DAY))
        t += test_days * DAY
    oos: List[Tuple[int, float]] = []
    rows = []
    eq = cfg.equity
    fees = funding_paid = traded = 0.0
    trades = 0
    for tr0, ts, te in windows:
        beta = calibrate_beta(cfg, bars, tr0, ts)
        _G.update(cfg=cfg, bars=bars, inst=instruments, funding=funding, beta=beta, win=(tr0 - warm, tr0, ts))
        scores = _map(_score, combos)
        best, best_score = None, -1e18
        for p, score in zip(combos, scores):
            if score > best_score:
                best, best_score = p, score
        c = _with(cfg, {**best, "edge_beta": max(beta, 0.0)})
        c.equity = eq
        r = run_backtest(c, bars, instruments, funding, start=ts - warm, trade_start=ts, end=te)
        m = r["metrics"]
        seg = r["curve"]
        if seg:
            oos.extend(seg if not oos else seg[1:])
            eq = seg[-1][1]
        fees += m["fees"]
        funding_paid += m["funding"]
        traded += float(r["system"].pf.traded_notional) if "system" in r else 0.0
        trades += m["trades"]
        row = dict(train=(tr0, ts), test=(ts, te), beta=beta, params=best, train_sharpe=best_score, metrics=m)
        rows.append(row)
        log(f"test {_d(ts)}..{_d(te)}  beta {beta:+.3f}  chose {best}  train Sharpe {best_score:+.2f}  "
            f"-> test return {100 * m['return']:+.1f}%  Sharpe {m['sharpe']:+.2f}  maxDD {100 * m['max_dd']:.1f}%  "
            f"trades {m['trades']}")
    return {"windows": rows, "oos_curve": oos,
            "oos": metrics(oos, fees=fees, funding=funding_paid, traded=traded, trades=trades)}


def _d(t: int) -> str:
    import time
    return time.strftime("%Y-%m-%d", time.gmtime(t / 1000))

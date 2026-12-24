"""Meta-labeling filter for the trend strategy (the "AI filter"): a LightGBM model that looks at a new trade signal
and estimates the chance the trade ends in profit after costs. The strategy still decides direction and exit; the
model can only say "skip this one".

Research only (walk-forward in engine/research_ideas.py). Rules that keep it honest:
- features use only what is known at the entry bar's close (same arrays as the strategy)
- a model is trained only on trades that had already closed before the test window starts
- retrained every window on all history before it ("learns by itself"), and used in a window only if it beat
  "take every trade" on the most recent quarter of its own training trades (a hold-out it was not fitted on)
- the bar to take a trade is the base win rate of the training trades: keep the trades it rates above average
"""
from __future__ import annotations

import math
from typing import Callable, Dict, List, Optional, Sequence

from .fast import raw_signal

FEATURES = ["dir", "s_aligned", "agree", "er", "vol_pct", "vol_ann", "edge_net", "z1", "z2", "z3", "z4",
            "ret24", "hour", "weekday", "btc_aligned", "btc_er", "breadth_aligned"]

MIN_TRADES = 200
HOUR_MS, DAY_MS = 3_600_000, 86_400_000


def context(data: dict, feats: Dict[str, dict], lookbacks: Sequence[int]) -> dict:
    """Per-bar market context: BTC's signal and efficiency ratio, and breadth (mean sign of all markets' signals)."""
    n = len(data["times"])
    btc = next((s for s in data["syms"] if s.upper().startswith("BTC")), None)
    btc_s, btc_er, breadth = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(n):
        signs = []
        for s in data["syms"]:
            rs = raw_signal(feats[s], i, lookbacks)
            if rs is None:
                continue
            signs.append(1.0 if rs[0] > 0 else -1.0 if rs[0] < 0 else 0.0)
            if s == btc:
                btc_s[i] = rs[0]
                btc_er[i] = feats[s]["er"][i] or 0.0
        breadth[i] = sum(signs) / len(signs) if signs else 0.0
    return {"btc_s": btc_s, "btc_er": btc_er, "breadth": breadth}


def entry_features(data: dict, f: dict, ctx: dict, sym: str, i: int, d: int, p: dict, beta: float,
                   cost_bps: float, bpy: int) -> List[float]:
    """The feature row for a trade signal on `sym` at bar i in direction d (all known at bar i's close)."""
    lbs = p["lookbacks"]
    s, agree = raw_signal(f, i, lbs) or (0.0, 0.0)
    v = f["vol"][i] or 1e-9
    c = data["closes"][sym]
    zs = []
    for lb in lbs[:4]:
        m = f["mom"][lb][i]
        zs.append(max(-1.0, min(1.0, m / (v * lb ** 0.5))) * d if m is not None else 0.0)
    while len(zs) < 4:
        zs.append(0.0)
    back = max(0, i - 24)
    ret24 = math.log(c[i] / c[back]) / (v * 24 ** 0.5) * d if c[back] and c[i] else 0.0
    edge = abs(beta * s * v * p["horizon"] ** 0.5 * 1e4) - 2 * cost_bps
    t = data["times"][i]
    return [float(d), s * d, agree, f["er"][i] or 0.0, f["vp"][i] or 0.0, v * math.sqrt(bpy), edge, *zs, ret24,
            float((t // HOUR_MS) % 24), float((t // DAY_MS + 3) % 7),
            ctx["btc_s"][i] * d, ctx["btc_er"][i], ctx["breadth"][i] * d]


def _model(seed: int = 7):
    import lightgbm as lgb
    return lgb.LGBMClassifier(n_estimators=200, learning_rate=0.03, num_leaves=15, min_child_samples=40,
                              subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=1.0,
                              random_state=seed, n_jobs=2, verbose=-1)


def train_gate(rows: List[List[float]], rets: List[float]) -> Optional[dict]:
    """Fit on trades in time order. Returns {"model", "threshold", "val"} or None when the model did not beat
    taking every trade on the most recent quarter (or there are too few trades to tell)."""
    if len(rows) < MIN_TRADES:
        return None
    import numpy as np
    X, r = np.array(rows, dtype=float), np.array(rets, dtype=float)
    y = (r > 0).astype(int)
    if y.min() == y.max():
        return None
    cut = int(len(X) * 0.75)
    m = _model()
    m.fit(X[:cut], y[:cut])
    thr = float(y[:cut].mean())
    pv = m.predict_proba(X[cut:])[:, 1]
    keep = pv >= thr
    val_all, val_kept = float(r[cut:].mean()), float(r[cut:][keep].mean()) if keep.any() else -1.0
    info = {"val_all": val_all, "val_kept": val_kept, "val_frac": float(keep.mean()), "n": len(X)}
    if not keep.any() or val_kept <= val_all:
        return {"model": None, "threshold": thr, "val": info}
    full = _model()
    full.fit(X, y)
    return {"model": full, "threshold": float(y.mean()), "val": info}


def make_gate(trained: Optional[dict], feature_fn: Callable[[str, int, int], List[float]]):
    """A gate for simulate(): True = take the trade. No usable model -> no gate (take every trade)."""
    if not trained or trained.get("model") is None:
        return None
    import numpy as np
    model, thr = trained["model"], trained["threshold"]

    def gate(sym: str, i: int, d: int) -> bool:
        x = np.array([feature_fn(sym, i, d)], dtype=float)
        return bool(model.predict_proba(x)[0, 1] >= thr)
    return gate

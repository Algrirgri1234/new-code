"""Walk-forward test of trade-quality ideas on top of the trend strategy (fast screen), all out of sample, after costs.

    python -m engine.research_ideas --tf 1h --years 3 --train 270 --test 60 [--cost 6.5]

Every window: the strategy's settings are chosen on the training window exactly as in research_fast; then the
same settings run the test window once per idea. Ideas (fixed before seeing any result):
  base           the strategy as it trades now
  weekend        no new entries on Saturday/Sunday (UTC); a signal still on waits for Monday
  weekend_quiet  also no new entries in the 6 UTC hours with the lowest dollar volume in the training window
  scale_stop     stop at -1R, close half at +1.5R, rest exits at break-even + fees (R = horizon volatility)
  scale_only     the same without the -1R stop
  thr_win45      positions x0.25 while the last 20 trades won less than 45%
  thr_pf1        positions x0.25 while the last 20 trades have a profit factor below 1
  ml             LightGBM meta-label filter, retrained every window on all trades closed before it
An idea is worth adding only if it beats base on return AND Sharpe AND chance of a loss, in both halves of the
out-of-sample period. Eight variants were tried: a small edge over base can be luck.
"""
from __future__ import annotations

import argparse
import itertools
import os
import time
from typing import Dict, List

from .backtest.fast import avg_corr, calibrate_parts, features, simulate, stats
from .backtest.meta import context, entry_features, make_gate, train_gate
from .backtest.stress import daily_returns, monte_carlo
from .config import ROOT, load
from .core.events import TF_MS
from .research_fast import load_data
from .signals.features import BARS_PER_YEAR

DAY = 86_400_000
HOUR = 3_600_000
VARIANTS = ["base", "weekend", "weekend_quiet", "scale_stop", "scale_only", "thr_win45", "thr_pf1", "ml"]


def quiet_mask(data: dict, lo: int, hi: int, weekend: bool, n_hours: int) -> List[bool]:
    """True on bars where new entries wait: weekends (UTC) and/or the n quietest UTC hours measured on [lo, hi)."""
    times = data["times"]
    quiet_hours = set()
    if n_hours:
        tot, cnt = [0.0] * 24, [0] * 24
        for i in range(lo, hi):
            h = (times[i] // HOUR) % 24
            tot[h] += sum(data["vols"][s][i] for s in data["syms"])
            cnt[h] += 1
        avg = [tot[h] / cnt[h] if cnt[h] else 0.0 for h in range(24)]
        quiet_hours = set(sorted(range(24), key=lambda h: avg[h])[:n_hours])
    out = []
    for t in times:
        wd = (t // DAY + 3) % 7                                  # 0 = Monday
        out.append((weekend and wd >= 5) or ((t // HOUR) % 24 in quiet_hours))
    return out


def trade_stats(log: List[dict]) -> dict:
    if not log:
        return {"n": 0, "win": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    w = [x["ret"] for x in log if x["ret"] > 0]
    l = [x["ret"] for x in log if x["ret"] <= 0]
    return {"n": len(log), "win": len(w) / len(log), "avg_win": sum(w) / len(w) if w else 0.0,
            "avg_loss": sum(l) / len(l) if l else 0.0}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--train", type=int, default=270)
    ap.add_argument("--test", type=int, default=60)
    ap.add_argument("--cost", type=float, default=6.5)
    ap.add_argument("--only", default="", help="comma-separated variants (default: all)")
    args = ap.parse_args()
    variants = [v for v in VARIANTS if not args.only or v in args.only.split(",") or v == "base"]
    cfg = load()
    st, r = cfg.strategy, cfg.risk
    print(f"ideas test: {args.tf}, cost {args.cost}bps per side, {args.years:g} years, variants {', '.join(variants)}",
          flush=True)
    data = load_data(cfg, args.tf, args.years, cfg.markets)
    lb_sets = [[6, 18, 42, 90], [18, 42, 90, 180]]
    grid = [{"er_min": e, "lookbacks": lb} for e, lb in itertools.product([0.15, 0.25, 0.35], lb_sets)]
    filled = {}
    for sym, arr in data["closes"].items():
        first = next(x for x in arr if x is not None)
        filled[sym] = [first if x is None else x for x in arr]
    data["feats"] = {tuple(lb): {sym: features(filled[sym], lb, st.vol_halflife, st.er_window, st.vol_pct_window)
                                 for sym in data["syms"]} for lb in lb_sets}
    ctxs = {tuple(lb): context(data, data["feats"][tuple(lb)], lb) for lb in lb_sets} if "ml" in variants else {}
    base = {"horizon": st.horizon_bars, "high_vol_pct": st.high_vol_pct, "exit_er_frac": st.exit_er_frac,
            "min_agreement": st.min_agreement, "min_edge_bps": st.min_edge_bps, "allow_short": st.allow_short}
    risk = {"target_vol": r.target_vol, "kelly_fraction": r.kelly_fraction, "kelly_cap": r.kelly_cap,
            "max_asset": r.max_asset_frac, "max_sector": r.max_sector_frac, "max_gross": r.max_gross,
            "band": r.rebalance_band, "min_trade": r.min_trade_frac, "resize_every": r.resize_every_bars}
    times = data["times"]
    bars_day = DAY // TF_MS[args.tf]
    bpy = BARS_PER_YEAR[args.tf]
    warm = st.warmup_bars + 50
    t_idx = warm + args.train * bars_day
    rets = {s: data["feats"][tuple(lb_sets[0])][s]["r"] for s in data["syms"]}
    acc = {v: {"curve": [], "eq": 1.0, "cost": 0.0, "trades": 0, "log": []} for v in variants}
    ml_notes = []
    while t_idx + args.test * bars_day <= len(times):
        tr0, ts, te = t_idx - args.train * bars_day, t_idx, t_idx + args.test * bars_day
        rho = avg_corr(rets, tr0, ts)
        best, best_sh, best_betas = None, -1e18, None
        for g in grid:
            p = {**base, **g}
            f = data["feats"][tuple(g["lookbacks"])]
            parts = [calibrate_parts(f[s], filled[s], g["lookbacks"], p["horizon"], tr0, ts, warm)
                     for s in data["syms"]]
            den = sum(d for _, d in parts)
            pooled = sum(n for n, _ in parts) / den if den > 0 else 0.0
            betas = {s: pooled for s in data["syms"]}
            res = simulate(data, p, risk, betas, tr0, ts, warm, args.cost, rho)
            sh = stats(res["curve"], args.tf, args.train / 365)["sharpe"] if res["trades"] else -1e9
            if sh > best_sh:
                best, best_sh, best_betas = p, sh, betas
        lb = tuple(best["lookbacks"])
        beta = max(next(iter(best_betas.values())), 0.0)
        need_hist = any(v in variants for v in ("thr_win45", "thr_pf1", "ml"))
        hist = simulate(data, best, risk, best_betas, warm, ts, warm, args.cost, rho)["log"] if need_hist else []
        past = [x["ret"] for x in hist]
        hooks: Dict[str, dict] = {"base": {}}
        if "weekend" in variants:
            hooks["weekend"] = {"quiet": quiet_mask(data, tr0, ts, True, 0)}
        if "weekend_quiet" in variants:
            hooks["weekend_quiet"] = {"quiet": quiet_mask(data, tr0, ts, True, 6)}
        mg = {"r_mult": 1.0, "scale_at": 1.5, "scale_frac": 0.5, "be_bps": 2 * args.cost}
        if "scale_stop" in variants:
            hooks["scale_stop"] = {"mgmt": {**mg, "stop": True}}
        if "scale_only" in variants:
            hooks["scale_only"] = {"mgmt": {**mg, "stop": False}}
        if "thr_win45" in variants:
            hooks["thr_win45"] = {"throttle": {"n": 20, "min_win": 0.45, "factor": 0.25, "history": past[-20:]}}
        if "thr_pf1" in variants:
            hooks["thr_pf1"] = {"throttle": {"n": 20, "min_pf": 1.0, "factor": 0.25, "history": past[-20:]}}
        if "ml" in variants:
            ctx, feats_lb = ctxs[lb], data["feats"][lb]
            fn = lambda sym, i, d: entry_features(data, feats_lb[sym], ctx, sym, i, d, best, beta, args.cost, bpy)
            rows = [fn(x["sym"], x["i0"], x["dir"]) for x in hist]
            trained = train_gate(rows, past)
            gate = make_gate(trained, fn)
            hooks["ml"] = {"gate": gate} if gate else {}
            v = (trained or {}).get("val")
            ml_notes.append((ts, "on" if gate else "off", v))
        d = lambda i: time.strftime("%Y-%m-%d", time.gmtime(times[min(i, len(times) - 1)] / 1000))
        line = []
        for v in variants:
            res = simulate(data, best, risk, best_betas, ts, te, warm, args.cost, rho, hooks.get(v) or None)
            a = acc[v]
            seg = [(t, a["eq"] * e) for t, e in res["curve"]]
            if seg:
                a["curve"].extend(seg)
                a["eq"] = seg[-1][1]
            a["cost"] += res["cost"]
            a["trades"] += res["trades"]
            a["log"].extend(res["log"])
            line.append(f"{v} {100 * (res['curve'][-1][1] - 1) if res['curve'] else 0:+.1f}%")
        print(f"test {d(ts)}..{d(te)}: " + " · ".join(line), flush=True)
        t_idx = te
    if not acc["base"]["curve"]:
        print("not enough data for one window")
        return
    t0, t1 = acc["base"]["curve"][0][0], acc["base"]["curve"][-1][0]
    yrs = (t1 - t0) / (365 * DAY)
    mid = t0 + (t1 - t0) // 2
    out = [f"\nOUT-OF-SAMPLE {yrs:.1f} years, {args.tf}, cost {args.cost} bps per side",
           f"{'variant':<14} {'return':>8} {'Sharpe':>7} {'maxDD':>6} {'costs':>6} {'1st half':>9} {'2nd half':>9} "
           f"{'trades':>7} {'win%':>5} {'loss chance':>11}"]
    summary = {}
    for v in variants:
        a = acc[v]
        cur = [(t0 - 1, 1.0)] + a["curve"]
        m = stats(cur, args.tf, yrs)
        first = [x for x in cur if x[0] <= mid]
        h1 = first[-1][1] - 1
        h2 = cur[-1][1] / first[-1][1] - 1
        mc = monte_carlo(daily_returns(cur))
        ts_ = trade_stats(a["log"])
        summary[v] = {"ret": m["return"], "sharpe": m["sharpe"], "dd": m["max_dd"], "h1": h1, "h2": h2,
                      "p_loss": mc.get("p_loss", 1.0)}
        out.append(f"{v:<14} {100 * m['return']:>+7.1f}% {m['sharpe']:>+7.2f} {100 * m['max_dd']:>5.1f}% "
                   f"{100 * a['cost']:>5.1f}% {100 * h1:>+8.1f}% {100 * h2:>+8.1f}% {ts_['n']:>7} "
                   f"{100 * ts_['win']:>4.0f}% {100 * mc.get('p_loss', 1.0):>10.0f}%")
    b = summary["base"]
    out.append("\npasses the bar (beats base on return, Sharpe, loss chance, and in both halves):")
    for v in variants[1:]:
        s = summary[v]
        ok = s["ret"] > b["ret"] and s["sharpe"] > b["sharpe"] and s["p_loss"] <= b["p_loss"] \
            and s["h1"] > b["h1"] and s["h2"] > b["h2"]
        out.append(f"  {v:<14} {'YES' if ok else 'no'}")
    bt = trade_stats(acc["base"]["log"])
    out.append(f"\nbase trades: {bt['n']}, won {100 * bt['win']:.0f}%, average win {100 * bt['avg_win']:+.2f}%, "
               f"average loss {100 * bt['avg_loss']:+.2f}% (price move after costs, before sizing)")
    if ml_notes:
        on = sum(1 for _, s, _ in ml_notes if s == "on")
        out.append(f"ml filter used in {on} of {len(ml_notes)} windows (off = it did not beat taking every trade "
                   f"on its own hold-out, or too few trades)")
        for t, s, v in ml_notes:
            if v:
                out.append(f"  {time.strftime('%Y-%m-%d', time.gmtime(times[t] / 1000))} "
                           f"{s:<3} hold-out: all {100 * v['val_all']:+.2f}%/trade, kept {100 * v['val_kept']:+.2f}%/trade "
                           f"({100 * v['val_frac']:.0f}% kept, {v['n']} trades)")
    text = "\n".join(out)
    print(text)
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, f"ideas_{args.tf}.txt")
    with open(path, "w") as fh:
        fh.write(text + "\n")
    print(f"\nsaved to {os.path.relpath(path, ROOT)}")


if __name__ == "__main__":
    main()

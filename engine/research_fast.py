"""Fast walk-forward screen of the trend strategy on any timeframe (see backtest/fast.py for what it simplifies).

    python -m engine.research_fast --tf 1h --years 2 --train 270 --test 60 [--scale 4] [--cost 6.5]
"""
from __future__ import annotations

import argparse
import itertools
import os
import time

from .backtest.fast import avg_corr, calibrate_parts, features, simulate, stats
from .backtest.stress import daily_returns, fmt_mc, monte_carlo
from .config import MARKETS, ROOT, load
from .core.events import TF_MS
from .data.binance import BinanceHistory

DAY = 86_400_000


def load_data(cfg, tf: str, years: float, names):
    hist = BinanceHistory(os.path.join(ROOT, "data", "binance"))
    end = int(time.time() * 1000)
    start = end - int(years * 365 * DAY)
    raw = {}
    for name in names:
        hl, sym, sector = MARKETS.get(name, ("", "", ""))
        if not sym or hist.instrument(name, sym, sector) is None:
            continue
        bs = [b for b in hist.candles(name, sym, tf, start, end) if b.closed]
        if len(bs) > 500:
            raw[name] = (bs, sector)
            print(f"  {name}: {len(bs)} candles from {time.strftime('%Y-%m-%d', time.gmtime(bs[0].t / 1000))}", flush=True)
    times = sorted({b.t + TF_MS[tf] for bs, _ in raw.values() for b in bs})
    idx = {t: i for i, t in enumerate(times)}
    closes, vols = {}, {}
    for name, (bs, _) in raw.items():
        arr = [None] * len(times)
        qv = [0.0] * len(times)
        for b in bs:
            arr[idx[b.t + TF_MS[tf]]] = b.c
            qv[idx[b.t + TF_MS[tf]]] = b.v * b.c              # dollar volume, for the quiet-hours test
        vols[name] = qv
        last = None
        first = next(i for i, x in enumerate(arr) if x is not None)
        for i in range(first, len(arr)):          # a missing candle repeats the last price (no fake return)
            if arr[i] is None:
                arr[i] = last
            last = arr[i]
        closes[name] = arr
    return {"syms": list(raw), "closes": closes, "times": times, "tf": tf, "vols": vols,
            "sector": {n: s for n, (_, s) in raw.items()}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--train", type=int, default=365)
    ap.add_argument("--test", type=int, default=90)
    ap.add_argument("--scale", type=int, default=1, help="multiply the strategy's bar windows")
    ap.add_argument("--cost", type=float, default=6.5, help="bps paid per side on every position change")
    ap.add_argument("--fixed-usd", type=float, default=0.0, help="fixed dollars per coin instead of vol targeting")
    ap.add_argument("--equity", type=float, default=1000.0, help="account size for --fixed-usd")
    args = ap.parse_args()
    cfg = load()
    st, r = cfg.strategy, cfg.risk
    k = args.scale
    print(f"fast screen: {args.tf}, windows x{k}, cost {args.cost}bps per side, {args.years:g} years", flush=True)
    data = load_data(cfg, args.tf, args.years, cfg.markets)
    lb_sets = [[x * k for x in lb] for lb in ([6, 18, 42, 90], [18, 42, 90, 180])]
    grid = [{"er_min": e, "lookbacks": lb} for e, lb in itertools.product([0.15, 0.25, 0.35], lb_sets)]
    data["feats"] = {}
    filled = {}
    for sym, arr in data["closes"].items():               # before a market existed: flat price, zero returns
        first = next(x for x in arr if x is not None)
        filled[sym] = [first if x is None else x for x in arr]
    for lb in lb_sets:
        data["feats"][tuple(lb)] = {sym: features(filled[sym], lb, st.vol_halflife * k, st.er_window * k,
                                                  st.vol_pct_window * k) for sym in data["syms"]}
    base = {"horizon": st.horizon_bars * k, "high_vol_pct": st.high_vol_pct, "exit_er_frac": st.exit_er_frac,
            "min_agreement": st.min_agreement, "min_edge_bps": st.min_edge_bps, "allow_short": st.allow_short}
    risk = {"target_vol": r.target_vol, "kelly_fraction": r.kelly_fraction, "kelly_cap": r.kelly_cap,
            "max_asset": r.max_asset_frac, "max_sector": r.max_sector_frac, "max_gross": r.max_gross,
            "band": r.rebalance_band, "min_trade": r.min_trade_frac, "resize_every": r.resize_every_bars * k}
    if args.fixed_usd > 0:
        risk["fixed_w"] = args.fixed_usd / args.equity
        print(f"sizing: fixed ${args.fixed_usd:g} per coin on a ${args.equity:g} account", flush=True)
    times = data["times"]
    step = TF_MS[args.tf]
    warm = (st.warmup_bars + 50) * k
    bars_day = DAY // step
    t_idx = warm + args.train * bars_day
    rets = {s: data["feats"][tuple(lb_sets[0])][s]["r"] for s in data["syms"]}
    oos, eq, cost, turn, trades = [], 1.0, 0.0, 0.0, 0
    print(f"\nwalk-forward: train {args.train} days -> test {args.test} days\n", flush=True)
    while t_idx + args.test * bars_day <= len(times):
        tr0, ts, te = t_idx - args.train * bars_day, t_idx, t_idx + args.test * bars_day
        rho = avg_corr(rets, tr0, ts)
        best, best_sh, best_betas = None, -1e18, None
        for g in grid:
            p = {**base, **g}
            f = data["feats"][tuple(g["lookbacks"])]
            parts = [calibrate_parts(f[s], [x or 0.0 for x in data["closes"][s]], g["lookbacks"], p["horizon"],
                                     tr0, ts, warm) for s in data["syms"]]
            den = sum(d for _, d in parts)
            pooled = sum(n for n, _ in parts) / den if den > 0 else 0.0      # one beta for all markets, like the engine
            betas = {s: pooled for s in data["syms"]}
            res = simulate(data, p, risk, betas, tr0, ts, warm, args.cost, rho)
            sh = stats(res["curve"], args.tf, args.train / 365)["sharpe"] if res["trades"] else -1e9
            if sh > best_sh:
                best, best_sh, best_betas = p, sh, betas
        res = simulate(data, best, risk, best_betas, ts, te, warm, args.cost, rho)
        seg = [(t, eq * e) for t, e in res["curve"]]
        m = stats(res["curve"], args.tf, args.test / 365)
        if seg:
            oos.extend(seg)
            eq = seg[-1][1]
        cost += res["cost"]
        turn += res["turnover"]
        trades += res["trades"]
        d = lambda i: time.strftime("%Y-%m-%d", time.gmtime(times[min(i, len(times) - 1)] / 1000))
        print(f"test {d(ts)}..{d(te)} chose er_min {best['er_min']} lookbacks {best['lookbacks']} "
              f"(train Sharpe {best_sh:+.2f}) -> {100 * m['return']:+.1f}%  Sharpe {m['sharpe']:+.2f}  "
              f"maxDD {100 * m['max_dd']:.1f}%  changes {res['trades']}", flush=True)
        t_idx = te
    if not oos:
        print("not enough data for one window")
        return
    yrs = (oos[-1][0] - oos[0][0]) / (365 * DAY)
    m = stats([(oos[0][0], 1.0)] + oos, args.tf, yrs)
    print(f"\nOUT-OF-SAMPLE {yrs:.1f} years: return {100 * m['return']:+.1f}% · CAGR {100 * m['cagr']:+.1f}% · "
          f"Sharpe {m['sharpe']:+.2f} · max DD {100 * m['max_dd']:.1f}% · costs {100 * cost:.1f}% of equity · "
          f"turnover {turn / max(yrs, 1e-9):.0f}x/yr · {trades} position changes")
    print("MONTE CARLO: " + fmt_mc(monte_carlo(daily_returns([(oos[0][0], 1.0)] + oos))))

    # live settings: the same selection, on the most recent training window (ends now), like the next test window
    tr0, ts = len(times) - args.train * bars_day, len(times)
    rho = avg_corr(rets, tr0, ts)
    best, best_sh, best_beta = None, -1e18, 0.0
    for g in grid:
        p = {**base, **g}
        f = data["feats"][tuple(g["lookbacks"])]
        parts = [calibrate_parts(f[s], [x or 0.0 for x in data["closes"][s]], g["lookbacks"], p["horizon"], tr0, ts, warm)
                 for s in data["syms"]]
        den = sum(d for _, d in parts)
        beta = sum(n for n, _ in parts) / den if den > 0 else 0.0
        res = simulate(data, p, risk, {s: beta for s in data["syms"]}, tr0, ts, warm, args.cost, rho)
        sh = stats(res["curve"], args.tf, args.train / 365)["sharpe"] if res["trades"] else -1e9
        if sh > best_sh:
            best, best_sh, best_beta = g, sh, beta
    lines = [f"ENGINE_TF={args.tf}", f"ENGINE_STRATEGY_ER_MIN={best['er_min']}",
             "ENGINE_STRATEGY_LOOKBACKS=" + ",".join(str(x) for x in best["lookbacks"]),
             f"ENGINE_STRATEGY_EDGE_BETA={max(best_beta, 0.0):.4f}"]
    if args.fixed_usd > 0:
        lines += ["ENGINE_RISK_SIZING=fixed_usd", f"ENGINE_RISK_COIN_BUDGET_USD={args.fixed_usd:g}"]
    if k > 1:
        lines += [f"ENGINE_STRATEGY_ER_WINDOW={st.er_window * k}", f"ENGINE_STRATEGY_HORIZON_BARS={st.horizon_bars * k}",
                  f"ENGINE_STRATEGY_VOL_HALFLIFE={st.vol_halflife * k}", f"ENGINE_STRATEGY_VOL_PCT_WINDOW={st.vol_pct_window * k}",
                  f"ENGINE_STRATEGY_WARMUP_BARS={st.warmup_bars * k}", f"ENGINE_RISK_RESIZE_EVERY_BARS={r.resize_every_bars * k}",
                  f"ENGINE_RISK_CORR_WINDOW={r.corr_window * k}"]
    out = os.path.join(cfg.data_dir, f"recommended_{args.tf}{'' if k == 1 else f'_x{k}'}"
                                     f"{'' if not args.fixed_usd else f'_fixed{args.fixed_usd:g}'}.env")
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(out, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"\nLIVE SETTINGS from the last {args.train} days (train Sharpe {best_sh:+.2f}): " + " ".join(lines))
    print(f"saved to {os.path.relpath(out, ROOT)}")


if __name__ == "__main__":
    main()

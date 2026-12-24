"""Research on real data: download Binance history and run the walk-forward test.

    python -m engine.research --years 3 --train 365 --test 90
"""
from __future__ import annotations

import argparse
import os
import time

from .backtest.metrics import fmt
from .backtest.registry import dataset_hash, record
from .backtest.stress import daily_returns, fmt_mc, monte_carlo, stressed
from .backtest.walkforward import walk_forward
from .config import MARKETS, ROOT, load
from .data.binance import BinanceHistory


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--train", type=int, default=365)
    ap.add_argument("--test", type=int, default=90)
    ap.add_argument("--markets", default="")
    ap.add_argument("--no-stress", action="store_true", help="skip the doubled-costs rerun")
    ap.add_argument("--scale", type=int, default=1,
                    help="multiply every window counted in bars: on 1h, --scale 4 is the 4h strategy re-checked hourly")
    args = ap.parse_args()
    cfg = load()
    tf = cfg.strategy.tf
    grid = None
    if args.scale > 1:
        k, st = args.scale, cfg.strategy
        st.lookbacks = [x * k for x in st.lookbacks]
        st.er_window, st.horizon_bars, st.vol_halflife = st.er_window * k, st.horizon_bars * k, st.vol_halflife * k
        st.vol_pct_window, st.warmup_bars = st.vol_pct_window * k, st.warmup_bars * k
        cfg.risk.resize_every_bars *= k
        cfg.risk.corr_window *= k
        grid = {"er_min": [0.15, 0.25, 0.35], "lookbacks": [[x * k for x in lb] for lb in ([6, 18, 42, 90], [18, 42, 90, 180])]}
        print(f"windows x{k}: lookbacks {st.lookbacks} bars of {tf}", flush=True)
    hist = BinanceHistory(os.path.join(ROOT, "data", "binance"))
    end = int(time.time() * 1000)
    start = end - int(args.years * 365 * 86_400_000)
    names = args.markets.split(",") if args.markets else cfg.markets
    bars, inst, funding = {}, {}, {}
    print(f"downloading {args.years:g} years of {tf} candles + funding from Binance (cached)...", flush=True)
    for name in names:
        hl, sym, sector = MARKETS.get(name, ("", "", ""))
        if not sym:
            continue
        i = hist.instrument(name, sym, sector)
        if i is None:
            print(f"  {name}: not on Binance, skipped")
            continue
        bs = [b for b in hist.candles(name, sym, tf, start, end) if b.closed]
        if len(bs) < cfg.strategy.warmup_bars + 100:
            print(f"  {name}: only {len(bs)} candles, skipped")
            continue
        bars[name], inst[name] = bs, i
        funding[name] = hist.funding(sym, start, end)
        print(f"  {name}: {len(bs)} candles from {time.strftime('%Y-%m-%d', time.gmtime(bs[0].t / 1000))}, "
              f"{len(funding[name])} funding payments", flush=True)
    print(f"\nwalk-forward: train {args.train} days -> test {args.test} days, rolling\n", flush=True)
    res = walk_forward(cfg, bars, inst, funding, train_days=args.train, test_days=args.test, grid=grid,
                       log=lambda s: print(s, flush=True))
    print("\nOUT-OF-SAMPLE (only the test windows, stitched):")
    print("  " + fmt(res["oos"]))
    hold = {}
    # buy-and-hold BTC over the same out-of-sample span, for scale
    if "BTC" in bars and res["oos_curve"]:
        a, b = res["oos_curve"][0][0], res["oos_curve"][-1][0]
        px = {x.t: x.c for x in bars["BTC"]}
        ts = sorted(t for t in px if a <= t + 14_400_000 <= b)
        if ts:
            hold = px[ts[-1]] / px[ts[0]] - 1
            print(f"  (BTC buy-and-hold over the same period: {100 * hold:+.1f}%)")
    print("\nstarting equity per window carries over; fees, slippage and funding are included")
    mc = monte_carlo(daily_returns(res["oos_curve"]))
    print("\nMONTE CARLO (out-of-sample days, block bootstrap):\n  " + fmt_mc(mc))
    stress = None
    if not args.no_stress:
        print("\nSTRESS: fees x2, slippage x2, latency x4 ...", flush=True)
        rs = walk_forward(stressed(cfg), bars, inst, funding, train_days=args.train, test_days=args.test, grid=grid,
                          log=lambda s: None)
        stress = rs["oos"]
        print("  " + fmt(stress))
    path = record("walkforward", cfg, bars, funding, res["oos"],
                  extra={"windows": [{k: v for k, v in w.items()} for w in res["windows"]],
                         "train_days": args.train, "test_days": args.test, "btc_hold": hold,
                         "monte_carlo": mc, "stress_costs_x2": stress})
    print(f"saved: {os.path.relpath(path)}  (data {dataset_hash(bars, funding)[:12]})")


if __name__ == "__main__":
    main()

"""First microstructure hypothesis, tested on our own recorded order books (Phase 5).

HYPOTHESIS: order-book imbalance predicts the next short move. When much more size rests on the bid than on the
ask (top 5 levels), sellers have to chew through it, so the mid tends to drift up over the next seconds, and the
reverse. REGIME: liquid markets at normal spreads. FAILS WHEN: size is spoofed (placed and pulled), the book we
see is old (public feed every ~0.5 s), or the move is smaller than the cost of trading it.

TEST (no lookahead): imbalance cut-offs (top and bottom 20%) are fixed on the first half of the data and the
result is measured on the second half only. The forward move is the mid change from the snapshot to the first
snapshot at least H seconds later, in the direction the imbalance points, in basis points.
COST: a taker round trip pays 2 x taker fee + the spread. A maker round trip pays 2 x maker fee but only gets filled
when the market comes to it, which is exactly when the move is going against it (adverse selection), so the
maker number here is an upper bound, not an estimate.

    python -m engine.research_micro [--days 3] [--horizons 5,30,60]
"""
from __future__ import annotations

import argparse
import os
from bisect import bisect_left
from typing import Dict, List

from .config import load
from .data.replay import streams
from .data.store import data_path, read_lines
from .signals.micro import obi


def _series(root: str, day: str, market: str):
    for r in read_lines(data_path(os.path.join(root, day), market, "book5")):
        b, a = r["b"], r["a"]
        if not b or not a:
            continue
        mid = (b[0][0] + a[0][0]) / 2
        yield r["rt"], mid, obi([(x[0], x[1]) for x in b], [(x[0], x[1]) for x in a]), (a[0][0] - b[0][0]) / mid * 1e4


def analyse(rows: List[tuple], horizons_s: List[int], q: float = 0.2) -> Dict:
    """rows: (rt, mid, obi, spread_bps) in time order."""
    n = len(rows)
    if n < 200:
        return {"n": n}
    half = n // 2
    train = sorted(r[2] for r in rows[:half])
    lo, hi = train[int(q * (half - 1))], train[int((1 - q) * (half - 1))]
    ts = [r[0] for r in rows]
    spreads = sorted(r[3] for r in rows[half:])
    out = {"n": n, "obi_lo": lo, "obi_hi": hi, "spread_med_bps": spreads[len(spreads) // 2], "h": {}}
    for h in horizons_s:
        moves = []
        for i in range(half, n):
            t, mid, x, _ = rows[i]
            side = 1 if x >= hi and hi > 0 else -1 if x <= lo and lo < 0 else 0
            if side == 0:
                continue
            j = bisect_left(ts, t + h * 1000, i + 1)
            if j >= n:
                break
            moves.append(side * (rows[j][1] / mid - 1) * 1e4)
        if moves:
            m = sum(moves) / len(moves)
            hit = sum(1 for x in moves if x > 0) / len(moves)
            out["h"][h] = {"signals": len(moves), "move_bps": m, "hit": hit}
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--horizons", default="5,30,60")
    args = ap.parse_args()
    cfg = load()
    root = os.path.join(cfg.data_dir, "md")
    days = sorted(d for d in os.listdir(root) if len(d) == 10 and d[4] == "-")[-args.days:] if os.path.isdir(root) else []
    if not days:
        print("no recorded data yet")
        return
    hs = [int(x) for x in args.horizons.split(",")]
    taker = 2 * cfg.exec.taker_fee_bps
    maker = 2 * cfg.exec.maker_fee_bps
    print(f"order-book imbalance -> next move, days {days[0]}..{days[-1]} (cut-offs from the first half, "
          f"measured on the second half)")
    print(f"cost per round trip: taker {taker:.1f}bps + spread · maker {maker:.1f}bps (upper bound, see notes)\n")
    print(f"{'market':8} {'books':>8} {'spread':>6} " + " ".join(f"{'move@' + str(h) + 's':>10} {'hit':>4}" for h in hs)
          + "  verdict")
    best = None
    markets = sorted({m for d in days for m in streams(root, d)})
    for m in markets:
        rows = []
        for d in days:
            rows.extend(_series(root, d, m))
        rows.sort()
        r = analyse(rows, hs)
        if "h" not in r:
            print(f"{m:8} {r['n']:8d}  not enough data")
            continue
        cells, top = [], 0.0
        for h in hs:
            x = r["h"].get(h)
            cells.append(f"{x['move_bps']:+9.2f}b {100 * x['hit']:3.0f}%" if x else f"{'-':>10} {'-':>4}")
            if x:
                top = max(top, x["move_bps"])
        cost = taker + r["spread_med_bps"]
        verdict = "covers taker cost" if top > cost else ("covers maker fees only" if top > maker else "below costs")
        best = max(best or (top, m), (top, m))
        print(f"{m:8} {r['n']:8d} {r['spread_med_bps']:6.2f} " + " ".join(cells) + f"  {verdict} ({top:.2f} vs {cost:.1f})")
    if best:
        print(f"\nbest average move after a strong imbalance: {best[0]:.2f}bps ({best[1]}); "
              f"taking liquidity costs at least {taker:.1f}bps per round trip.")


if __name__ == "__main__":
    main()

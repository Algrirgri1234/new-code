"""Read recorded market data back for research, in the order it was RECEIVED, plus a data-quality report.

    python -m engine.data.replay 2026-12-22          quality report for a day
"""
from __future__ import annotations

import heapq
import json
import os
import sys
from typing import Dict, Iterator, List, Optional, Tuple

from .store import data_path, read_lines


def streams(root: str, day: str) -> Dict[str, List[str]]:
    d = os.path.join(root, day)
    out: Dict[str, List[str]] = {}
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if (name.endswith(".jsonl") or name.endswith(".jsonl.gz")) and not name.startswith("events"):
            market, stream = name.split(".")[0], name.split(".")[1]
            if stream not in out.setdefault(market, []):
                out[market].append(stream)
    return out


def _tagged(path: str, market: str, kind: str):
    # a function, not a generator expression in the loop: those would all see the loop's last market/kind
    for r in read_lines(path):
        yield r["rt"], market, kind, r


def replay(root: str, day: str, markets: Optional[List[str]] = None,
           kinds: Tuple[str, ...] = ("book", "trades")) -> Iterator[Tuple[int, str, str, dict]]:
    """(receive time, market, kind, record), merged across files in receive-time order."""
    iters = []
    for market, ss in streams(root, day).items():
        if markets and market not in markets:
            continue
        for k in ss:
            if k in kinds:
                iters.append(_tagged(data_path(os.path.join(root, day), market, k), market, k))
    yield from heapq.merge(*iters, key=lambda x: (x[0], x[1], x[2]))


def events(root: str, day: str) -> List[dict]:
    p = os.path.join(root, day, "events.jsonl")
    if not os.path.exists(p):
        return []
    out = []
    with open(p) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def quality(root: str, day: str) -> Dict[str, dict]:
    """Per market: books, trades, share of minutes with at least one book, median/max spread, max delay."""
    rep: Dict[str, dict] = {}
    for market, ss in streams(root, day).items():
        minutes, spreads, n_book, n_trade, lag = set(), [], 0, 0, 0
        first = last = None
        if "book" in ss:
            for r in read_lines(data_path(os.path.join(root, day), market, "book")):
                n_book += 1
                minutes.add(r["rt"] // 60_000)
                bid, ask = r["b"][0][0], r["a"][0][0]
                spreads.append((ask - bid) / ((ask + bid) / 2) * 1e4)
                lag = max(lag, r["rt"] - r["t"])
                first = r["rt"] if first is None else first
                last = r["rt"]
        if "trades" in ss:
            for _ in read_lines(data_path(os.path.join(root, day), market, "trades")):
                n_trade += 1
        span = (last // 60_000 - first // 60_000 + 1) if first is not None else 0
        spreads.sort()
        rep[market] = {"books": n_book, "trades": n_trade,
                       "coverage": (len(minutes) / span) if span else 0.0,
                       "spread_bps_median": spreads[len(spreads) // 2] if spreads else None,
                       "spread_bps_p99": spreads[int(len(spreads) * 0.99)] if spreads else None,
                       "max_delay_ms": lag}
    return rep


def main() -> None:
    from ..config import load
    cfg = load()
    root = os.path.join(cfg.data_dir, "md")
    days = sorted(d for d in os.listdir(root) if len(d) == 10 and d[4] == "-") if os.path.isdir(root) else []
    if not days:
        print("no data recorded yet")
        return
    day = sys.argv[1] if len(sys.argv) > 1 else days[-1]
    rep = quality(root, day)
    gaps = [e for e in events(root, day) if e.get("type") == "gap"]
    print(f"{day}: {len(rep)} markets, {len(gaps)} gaps ({sum(g.get('seconds', 0) for g in gaps):.0f}s total)")
    print(f"{'market':8} {'books':>8} {'trades':>8} {'coverage':>9} {'spread':>7} {'p99':>7} {'delay':>7}")
    for m, q in sorted(rep.items()):
        sp = f"{q['spread_bps_median']:.2f}" if q["spread_bps_median"] is not None else "-"
        p99 = f"{q['spread_bps_p99']:.1f}" if q["spread_bps_p99"] is not None else "-"
        print(f"{m:8} {q['books']:8d} {q['trades']:8d} {100 * q['coverage']:8.1f}% {sp:>7} {p99:>7} {q['max_delay_ms']:6d}ms")


if __name__ == "__main__":
    main()

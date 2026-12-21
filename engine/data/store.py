"""Market-data files on disk: one folder per UTC day, one gzip file per market and stream.

    md/2026-12-22/BTC.book.jsonl.gz      order book snapshots (top N levels each side)
    md/2026-12-22/BTC.trades.jsonl.gz    every trade
    md/2026-12-22/BTC.candles.jsonl.gz   1-minute candles (from REST, for checking)
    md/2026-12-22/events.jsonl           connects, disconnects, gaps, health

Each line carries the exchange time `t` and our receive time `rt`. Research must use `rt` to decide what was
known when (the exchange time can be earlier than the moment we actually had the data).
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import time
import zlib
from typing import Dict, Iterator, Optional, Tuple


def day_of(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


class DayFiles:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self._open: Dict[Tuple[str, str, str], object] = {}

    def _f(self, day: str, market: str, stream: str):
        key = (day, market, stream)
        f = self._open.get(key)
        if f is None:
            for k in [k for k in self._open if k[0] != day]:        # new day: close yesterday's files
                self._open.pop(k).close()
            d = os.path.join(self.root, day)
            os.makedirs(d, exist_ok=True)
            f = gzip.open(os.path.join(d, f"{market}.{stream}.jsonl.gz"), "at", compresslevel=6)
            self._open[key] = f
        return f

    def write(self, market: str, stream: str, rec: dict, rt: int) -> None:
        self._f(day_of(rt), market, stream).write(json.dumps(rec, separators=(",", ":")) + "\n")

    def event(self, rec: dict, rt: int) -> None:
        d = os.path.join(self.root, day_of(rt))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "events.jsonl"), "a") as f:
            f.write(json.dumps({"rt": rt, **rec}, separators=(",", ":")) + "\n")

    def flush(self) -> None:
        for f in self._open.values():
            f.flush()

    def close(self) -> None:
        for f in self._open.values():
            f.close()
        self._open.clear()

    # ------------------------------------------------------------ housekeeping
    def days(self):
        return sorted(d for d in os.listdir(self.root) if len(d) == 10 and d[4] == "-")

    def size_bytes(self, day: Optional[str] = None) -> int:
        total = 0
        for d in ([day] if day else self.days()):
            p = os.path.join(self.root, d)
            for name in os.listdir(p):
                total += os.path.getsize(os.path.join(p, name))
        return total

    def prune(self, keep_days: int, min_free_bytes: int, today: str) -> list:
        """Delete whole days, oldest first: beyond the retention, or while the disk is too full.
        Never deletes today's folder."""
        removed = []
        days = [d for d in self.days() if d != today]
        while days and len(days) + 1 > keep_days:
            d = days.pop(0)
            shutil.rmtree(os.path.join(self.root, d), ignore_errors=True)
            removed.append(d)
        while days and shutil.disk_usage(self.root).free < min_free_bytes:
            d = days.pop(0)
            shutil.rmtree(os.path.join(self.root, d), ignore_errors=True)
            removed.append(d)
        return removed


def read_lines(path: str) -> Iterator[dict]:
    """Read a .jsonl.gz written by append; tolerates a torn end after a crash or power cut."""
    if not os.path.exists(path):
        return
    try:
        with gzip.open(path, "rt") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except (EOFError, OSError, zlib.error):
        return

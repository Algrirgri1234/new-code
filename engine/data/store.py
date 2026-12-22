"""Market-data files on disk: one folder per UTC day, one file per market and stream.

    md/2026-12-22/BTC.book.jsonl         order book snapshots (top N levels each side)
    md/2026-12-22/BTC.trades.jsonl       every trade
    md/2026-12-22/BTC.candles.jsonl      1-minute candles (from REST, for checking)
    md/2026-12-22/events.jsonl           connects, disconnects, gaps, health

Today's files are plain text (a crash can only tear the last line). Finished days are compressed to .jsonl.gz
in the background; the plain file is removed only after the .gz is complete.

Each line carries the exchange time `t` and our receive time `rt`. Research must use `rt` to decide what was
known when (the exchange time can be earlier than the moment we actually had the data).
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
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
            path = os.path.join(d, f"{market}.{stream}.jsonl")
            _repair_tail(path)
            f = open(path, "a", buffering=1 << 16)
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

    def compress_old(self, today: str, wait: bool = False) -> list:
        """Past days: market streams to Parquet (or gzip if pyarrow is missing), events to gzip.
        Low priority, in the background; a failed conversion leaves the JSON file as it was."""
        from . import columnar
        parquet = columnar.available()
        started = []
        for d in self.days():
            if d >= today:
                continue
            p = os.path.join(self.root, d)
            to_parquet = []
            for name in os.listdir(p):
                if not name.endswith(".jsonl"):
                    continue
                full = os.path.join(p, name)
                for stale in (full + ".gz", full[:-6] + ".parquet.tmp"):
                    if os.path.exists(stale):
                        os.remove(stale)                     # an unfinished earlier attempt
                if parquet and name != "events.jsonl":
                    to_parquet.append(full)
                else:
                    proc = subprocess.Popen(["nice", "-n", "15", "gzip", "-6", full])
                    started.append(full)
                    if wait:
                        proc.wait()
            if to_parquet:
                proc = subprocess.Popen(["nice", "-n", "15", sys.executable, "-m", "engine.data.columnar", *to_parquet],
                                        cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                        stdout=subprocess.DEVNULL)
                started.extend(to_parquet)
                if wait:
                    proc.wait()
        return started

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


def _repair_tail(path: str) -> None:
    """After a crash the last line may be cut; start appending on a fresh line."""
    try:
        with open(path, "rb+") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                return
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
    except FileNotFoundError:
        pass


def data_path(directory: str, market: str, stream: str) -> str:
    """The readable file for a stream: the plain one if it is still there, else Parquet, else gzip."""
    plain = os.path.join(directory, f"{market}.{stream}.jsonl")
    if os.path.exists(plain):
        return plain
    pq = os.path.join(directory, f"{market}.{stream}.parquet")
    return pq if os.path.exists(pq) else plain + ".gz"


def read_lines(path: str) -> Iterator[dict]:
    """Read .jsonl, .jsonl.gz or .parquet; skips torn lines and stops quietly at a cut-off end."""
    if path.endswith(".parquet"):
        from .columnar import read
        if os.path.exists(path):
            yield from read(path)
        return
    if not os.path.exists(path):
        alt = path[:-3] if path.endswith(".gz") else path + ".gz"
        if not os.path.exists(alt):
            return
        path = alt
    opener = (lambda: gzip.open(path, "rt")) if path.endswith(".gz") else (lambda: open(path))
    try:
        with opener() as f:
            for line in f:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except (EOFError, OSError, zlib.error):
        return

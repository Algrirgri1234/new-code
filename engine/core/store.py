"""Crash-safe state: an append-only journal plus periodic snapshots.

Every state change (order update, fill, position, equity mark, kill switch) is appended to the journal and
fsync'd before the engine acts on it. On start, the latest snapshot is loaded and the journal entries after it
are replayed, so a power or network cut never loses an order or a fill that the engine already saw.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Callable, Iterator, Optional

from .num import json_default


class Journal:
    def __init__(self, path: str, fsync: bool = True):
        self.path = path
        self.fsync = fsync
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._seq = self._last_seq()

    def _last_seq(self) -> int:
        last = 0
        for rec in self.read():
            last = max(last, rec.get("seq", 0))
        return last

    def append(self, kind: str, data: dict, t: int) -> int:
        with self._lock:
            self._seq += 1
            line = json.dumps({"seq": self._seq, "t": t, "kind": kind, "data": data}, separators=(",", ":"), default=json_default)
            with open(self.path, "a") as f:
                f.write(line + "\n")
                f.flush()
                if self.fsync:
                    os.fsync(f.fileno())
            return self._seq

    def read(self, after_seq: int = 0) -> Iterator[dict]:
        if not os.path.exists(self.path):
            return
        with open(self.path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue          # a torn last line after a crash: ignore it
                if rec.get("seq", 0) > after_seq:
                    yield rec

    def compact(self, keep_after_seq: int) -> None:
        """Drop entries already covered by a snapshot."""
        with self._lock:
            keep = list(self.read(after_seq=keep_after_seq))
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                for rec in keep:
                    f.write(json.dumps(rec, separators=(",", ":"), default=json_default) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)


def atomic_write_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, default=json_default)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class StateStore:
    """snapshot.json (state + journal seq it covers) + journal.jsonl (changes after it)."""

    def __init__(self, directory: str, fsync: bool = True):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.journal = Journal(os.path.join(directory, "journal.jsonl"), fsync=fsync)
        self.snap_path = os.path.join(directory, "snapshot.json")

    def record(self, kind: str, data: dict, t: int) -> int:
        return self.journal.append(kind, data, t)

    def snapshot(self, state: dict, t: int) -> None:
        seq = self.journal._seq
        atomic_write_json(self.snap_path, {"seq": seq, "t": t, "state": state})
        self.journal.compact(seq)

    def load(self, apply: Callable[[dict, dict], None], initial: Optional[dict] = None) -> dict:
        """Rebuild state: start from the snapshot (or `initial`), then apply journal records in order."""
        state, seq = (dict(initial) if initial else {}), 0
        if os.path.exists(self.snap_path):
            try:
                with open(self.snap_path) as f:
                    snap = json.load(f)
                state, seq = snap["state"], snap["seq"]
            except (json.JSONDecodeError, KeyError):
                pass
        for rec in self.journal.read(after_seq=seq):
            apply(state, rec)
        return state

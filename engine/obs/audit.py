"""Audit trail: one JSON line per decision, so every trade (and every trade not taken) can be explained:
signal -> why risk accepted or refused it -> the book when the order was sent -> the fill price -> the slippage
against the mid at decision time (implementation shortfall).

Tamper-evident: every line carries the SHA-256 of the line before it, so editing or deleting a past line breaks
the chain (`verify_chain` finds where). Append-only, flushed per line."""
from __future__ import annotations

import hashlib
import json
import os
import time
from decimal import Decimal
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Optional

from ..core.bus import EventBus
from ..core.events import Alert, DataGap, ExecutionReport, Fill, OrderUpdate, RiskDecision, Signal

GENESIS = "0" * 64


def _plain(x):
    if is_dataclass(x):
        return {k: _plain(v) for k, v in asdict(x).items()}
    if isinstance(x, Enum):
        return x.value
    if isinstance(x, Decimal):
        return str(x)
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    return x


class AuditLog:
    def __init__(self, bus: EventBus, directory: Optional[str], keep_in_memory: bool = False):
        self.dir = directory
        self.memory = [] if keep_in_memory else None
        self._day, self._f = None, None
        self._prev = GENESIS
        if directory:
            os.makedirs(directory, exist_ok=True)
        for et, kind in ((Signal, "signal"), (RiskDecision, "risk"), (OrderUpdate, "order"), (Fill, "fill"),
                         (Alert, "alert"), (DataGap, "gap"), (ExecutionReport, "execution")):
            bus.subscribe(et, lambda ev, kind=kind: self.write(kind, ev))

    def write(self, kind: str, ev, t: Optional[int] = None) -> None:
        t = t if t is not None else getattr(ev, "t", None) or int(time.time() * 1000)
        rec = {"kind": kind, "t": t, "utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t / 1000)), "e": _plain(ev)}
        if self.memory is not None:
            self.memory.append(rec)
        if not self.dir:
            return
        day = rec["utc"][:10]
        if day != self._day:
            if self._f:
                self._f.close()
            self._day = day
            path = os.path.join(self.dir, f"audit-{day}.jsonl")
            self._prev = _last_hash(path)
            self._f = open(path, "a")
        rec["prev"] = self._prev
        line = json.dumps(rec, separators=(",", ":"))
        self._prev = hashlib.sha256(line.encode()).hexdigest()
        self._f.write(line + "\n")
        self._f.flush()


def _last_hash(path: str) -> str:
    """Hash of the last complete line already in the file (the chain continues across restarts)."""
    if not os.path.exists(path):
        return GENESIS
    last = None
    with open(path) as f:
        for line in f:
            if line.endswith("\n"):
                last = line[:-1]
    return hashlib.sha256(last.encode()).hexdigest() if last else GENESIS


def verify_chain(path: str) -> Optional[int]:
    """None if the file is intact, else the 1-based number of the first line whose `prev` doesn't match."""
    prev = GENESIS
    with open(path) as f:
        for i, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                return i
            if rec.get("prev") != prev:
                return i
            prev = hashlib.sha256(line.encode()).hexdigest()
    return None

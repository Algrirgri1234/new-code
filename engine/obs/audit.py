"""Audit trail: one JSON line per decision, so every trade (and every trade not taken) can be explained."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Optional

from ..core.bus import EventBus
from ..core.events import Alert, DataGap, Fill, OrderUpdate, RiskDecision, Signal


def _plain(x):
    if is_dataclass(x):
        return {k: _plain(v) for k, v in asdict(x).items()}
    if isinstance(x, Enum):
        return x.value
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
        if directory:
            os.makedirs(directory, exist_ok=True)
        for et, kind in ((Signal, "signal"), (RiskDecision, "risk"), (OrderUpdate, "order"), (Fill, "fill"),
                         (Alert, "alert"), (DataGap, "gap")):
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
            self._f = open(os.path.join(self.dir, f"audit-{day}.jsonl"), "a")
        self._f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        self._f.flush()

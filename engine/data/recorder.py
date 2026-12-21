"""Records every market event the engine sees (paper mode) so any session can be replayed exactly."""
from __future__ import annotations

import gzip
import json
import os
import time
from dataclasses import asdict
from typing import Optional


class TickRecorder:
    def __init__(self, directory: str, retention_days: int = 14):
        self.dir = directory
        self.retention_days = retention_days
        os.makedirs(directory, exist_ok=True)
        self._day: Optional[str] = None
        self._f = None

    def _file(self, t: int):
        day = time.strftime("%Y-%m-%d", time.gmtime(t / 1000))
        if day != self._day:
            if self._f:
                self._f.close()
            self._day = day
            self._f = gzip.open(os.path.join(self.dir, f"ticks-{day}.jsonl.gz"), "at")
            self._cleanup()
        return self._f

    def record(self, kind: str, event, t: int) -> None:
        f = self._file(t)
        f.write(json.dumps({"k": kind, "t": t, "e": asdict(event)}, separators=(",", ":")) + "\n")

    def flush(self) -> None:
        if self._f:
            self._f.flush()

    def close(self) -> None:
        if self._f:
            self._f.close()
            self._f = None

    def _cleanup(self) -> None:
        cutoff = time.time() - self.retention_days * 86400
        for name in os.listdir(self.dir):
            p = os.path.join(self.dir, name)
            if name.startswith("ticks-") and os.path.getmtime(p) < cutoff:
                try:
                    os.remove(p)
                except OSError:
                    pass

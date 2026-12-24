"""The owner's switches (set from Telegram): pause futures, pause spot. Saved to a file so a restart keeps them.
Only the engine loop changes them; risk reads them before every new order (closing a position is never blocked)."""
from __future__ import annotations

import json
import os
import time
from typing import Dict, Optional

from ..core.store import atomic_write_json

MARKETS = ("futures", "spot")


class Control:
    def __init__(self, path: Optional[str]):
        self.path = path
        self.state: Dict[str, Dict] = {m: {"paused": False, "why": "", "t": 0} for m in MARKETS}
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    saved = json.load(f)
                for m in MARKETS:
                    if m in saved:
                        self.state[m].update(saved[m])
            except (OSError, ValueError):
                for m in MARKETS:                       # unreadable switch file: fail safe, pause everything
                    self.state[m] = {"paused": True, "why": "unreadable control file", "t": 0}

    def paused(self, market: str) -> str:
        st = self.state.get(market) or self.state["futures"]
        return (st["why"] or "paused") if st["paused"] else ""

    def set(self, market: str, on: bool, why: str = "") -> None:
        self.state[market] = {"paused": on, "why": why if on else "", "t": int(time.time() * 1000)}
        if self.path:
            atomic_write_json(self.path, self.state)

    def toggle(self, market: str, why: str) -> bool:
        on = not self.state[market]["paused"]
        self.set(market, on, why)
        return on

"""A small synchronous event bus. Events are handled in publish order, so a backtest is deterministic."""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from typing import Callable, Deque, Dict, List, Type

log = logging.getLogger("engine.bus")


class EventBus:
    def __init__(self, raise_errors: bool = False):
        self._subs: Dict[Type, List[Callable]] = defaultdict(list)
        self._queue: Deque = deque()
        self._busy = False
        self.raise_errors = raise_errors
        self.errors = 0

    def subscribe(self, event_type: Type, handler: Callable) -> None:
        self._subs[event_type].append(handler)

    def publish(self, event) -> None:
        """Queue an event; if nothing is being handled right now, handle the queue to the end."""
        self._queue.append(event)
        if self._busy:
            return
        self._busy = True
        try:
            while self._queue:
                ev = self._queue.popleft()
                for handler in list(self._subs.get(type(ev), ())):
                    try:
                        handler(ev)
                    except Exception:
                        self.errors += 1
                        log.exception("handler %s failed on %s", getattr(handler, "__qualname__", handler),
                                      type(ev).__name__)
                        if self.raise_errors:
                            raise
        finally:
            self._busy = False
            if self.raise_errors:
                self._queue.clear()

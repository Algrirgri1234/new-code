"""What the OMS needs from any venue. Exchange-specific code lives only behind this interface."""
from __future__ import annotations

from typing import Dict, Protocol

from ..core.events import Order


class Venue(Protocol):
    name: str

    def submit(self, order: Order) -> None:
        """Send an order. Must be idempotent on order.client_id: a second submit of the same id does nothing."""

    def cancel(self, client_id: str) -> None:
        ...

    def open_orders(self) -> Dict[str, Order]:
        ...

    def positions(self) -> Dict[str, float]:
        """Signed quantity per symbol, as the venue sees it (the truth for reconciliation)."""

    def balance(self) -> float:
        ...

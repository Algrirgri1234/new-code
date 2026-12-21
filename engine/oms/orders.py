"""Order lifecycle rules and idempotency keys."""
from __future__ import annotations

import hashlib

from ..core.events import Order, OrderStatus

ALLOWED = {
    OrderStatus.NEW: {OrderStatus.NEW, OrderStatus.PARTIAL, OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED},
    OrderStatus.PARTIAL: {OrderStatus.PARTIAL, OrderStatus.FILLED, OrderStatus.CANCELED},
    OrderStatus.FILLED: set(),
    OrderStatus.CANCELED: set(),
    OrderStatus.REJECTED: set(),
}


class TransitionError(ValueError):
    pass


def check_transition(old: OrderStatus, new: OrderStatus) -> None:
    if new not in ALLOWED[old]:
        raise TransitionError(f"order can't go from {old.value} to {new.value}")


def apply_update(order: Order, status: OrderStatus, filled_qty: float, avg_px: float, t: int,
                 reason: str = "") -> Order:
    """Move an order to its new state; refuses illegal moves (e.g. FILLED -> CANCELED) and shrinking fills."""
    check_transition(order.status, status)
    if filled_qty + 1e-12 < order.filled_qty:
        raise TransitionError(f"filled quantity can't go down ({order.filled_qty} -> {filled_qty})")
    if filled_qty > order.qty * (1 + 1e-9):
        raise TransitionError(f"filled {filled_qty} more than ordered {order.qty}")
    order.status, order.filled_qty, order.avg_px, order.updated_t = status, filled_qty, avg_px, t
    if reason:
        order.reject_reason = reason
    return order


def client_id(intent_id: str, n: int) -> str:
    """Deterministic: the same intent and child number always give the same id, so a retry after a crash
    can never create a second order."""
    return f"{intent_id}.{n}"


def venue_cloid(cid: str) -> str:
    """Hyperliquid wants a 128-bit hex client order id."""
    return "0x" + hashlib.sha256(cid.encode()).hexdigest()[:32]

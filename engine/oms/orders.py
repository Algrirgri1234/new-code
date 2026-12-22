"""Order lifecycle rules and idempotency keys.

INTENT -> VALIDATED -> SENT -> ACK -> PARTIAL_FILL -> FILLED / CANCELED / REJECTED / EXPIRED.
Any other move is refused (e.g. FILLED -> CANCELED, or a fill quantity that goes down), because each of those
would mean our books and the exchange's books disagree.
"""
from __future__ import annotations

import hashlib

from ..core.events import Order, OrderStatus as S
from ..core.num import D

_END = {S.FILLED, S.CANCELED, S.REJECTED, S.EXPIRED}
ALLOWED = {
    S.INTENT: {S.VALIDATED, S.REJECTED},
    S.VALIDATED: {S.SENT, S.REJECTED, S.CANCELED},
    S.SENT: {S.SENT, S.ACK, S.PARTIAL_FILL} | _END,           # an IOC can fill or expire without an ack
    S.ACK: {S.ACK, S.PARTIAL_FILL} | _END - {S.REJECTED},
    S.PARTIAL_FILL: {S.PARTIAL_FILL} | _END - {S.REJECTED},
    S.FILLED: set(), S.CANCELED: set(), S.REJECTED: set(), S.EXPIRED: set(),
}


class TransitionError(ValueError):
    pass


def check_transition(old: S, new: S) -> None:
    if new not in ALLOWED[old]:
        raise TransitionError(f"order can't go from {old.value} to {new.value}")


def apply_update(order: Order, status: S, filled_qty, avg_px, t: int, reason: str = "") -> Order:
    """Move an order to its new state; refuses illegal moves and fill quantities that shrink or overshoot."""
    fq, ap = D(filled_qty), D(avg_px)
    check_transition(order.status, status)
    if fq < order.filled_qty:
        raise TransitionError(f"filled quantity can't go down ({order.filled_qty} -> {fq})")
    if fq > order.qty:
        raise TransitionError(f"filled {fq} more than ordered {order.qty}")
    if status is S.FILLED and fq != order.qty:
        raise TransitionError(f"FILLED with {fq} of {order.qty}")
    if status is S.PARTIAL_FILL and not (0 < fq < order.qty):
        raise TransitionError(f"PARTIAL_FILL with {fq} of {order.qty}")
    order.status, order.filled_qty, order.avg_px, order.updated_t = status, fq, ap, t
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

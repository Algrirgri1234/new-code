"""Exact numbers for money, prices and sizes.

Everything that is sent to an exchange or booked in the ledger (order sizes and prices, fills, fees, positions,
cash) is a Decimal. Statistics (volatility, signals, weights, mark-to-market estimates) stay float: they are
estimates anyway, and Decimal there would only make research slow. Mixing the two in arithmetic raises a
TypeError in Python, which is on purpose: every crossing from estimate to ledger has to go through D().

Floats are converted through their shortest repr, so D(0.1) is Decimal("0.1"), not 0.1000000000000000055...
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Optional

ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal("0.0001")


def D(x) -> Decimal:
    """Convert to a finite Decimal or raise. bool is refused (True is not a size)."""
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, bool):
        raise TypeError("bool is not a number here")
    elif isinstance(x, int):
        return Decimal(x)
    elif isinstance(x, float):
        if not math.isfinite(x):
            raise ValueError(f"not a finite number: {x!r}")
        return Decimal(repr(x))
    elif isinstance(x, str):
        try:
            d = Decimal(x.strip())
        except InvalidOperation:
            raise ValueError(f"not a number: {x!r}") from None
    else:
        raise TypeError(f"can't make a Decimal from {type(x).__name__}")
    if not d.is_finite():
        raise ValueError(f"not a finite number: {x!r}")
    return d


def D_opt(x) -> Optional[Decimal]:
    return None if x is None else D(x)


def json_default(o):
    """json.dumps(..., default=json_default): Decimals are written as strings so nothing is lost."""
    if isinstance(o, Decimal):
        return str(o)
    raise TypeError(f"{type(o).__name__} is not JSON serializable")

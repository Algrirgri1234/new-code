"""Instrument specs and exact price/size rounding.

Sizes are always rounded DOWN (never more risk than approved). Prices round toward the passive side unless
the caller asks otherwise. Everything returned here is a Decimal: these are the numbers the exchange sees.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Optional

from .num import D


class SizeError(ValueError):
    """The order can't be sent: too small after rounding, or below the venue minimum."""


def round_to_step(value, step, mode: str = "nearest") -> Decimal:
    """Round to a multiple of `step`. mode: nearest | down | up (down/up are toward -inf/+inf)."""
    v, s = D(value), D(step)
    if s <= 0:
        raise ValueError("step must be positive")
    rounding = {"nearest": ROUND_HALF_EVEN, "down": ROUND_FLOOR, "up": ROUND_CEILING}[mode]
    return ((v / s).quantize(Decimal(1), rounding=rounding) * s).normalize() + 0  # +0 turns -0 into 0


def sig_round(value, sig: int, mode: str = "nearest") -> Decimal:
    """Round to `sig` significant figures."""
    v = D(value)
    if v == 0:
        return Decimal(0)
    a = abs(v)
    q = Decimal(1).scaleb(a.adjusted() - sig + 1)
    rounding = {"nearest": ROUND_HALF_EVEN, "down": ROUND_DOWN, "up": ROUND_CEILING}[mode]
    r = a.quantize(q, rounding=rounding)
    return r if v > 0 else -r


@dataclass
class Instrument:
    symbol: str
    tick_size: float = 0.0           # 0 = use the venue's rule (see Hyperliquid below)
    lot_size: float = 0.001
    min_qty: float = 0.0
    min_notional: float = 10.0
    max_leverage: float = 5.0
    sector: str = "crypto"
    venue_rule: str = ""             # "hyperliquid": 5 significant figures, max (6 - szDecimals) decimals
    sz_decimals: Optional[int] = None
    market: str = "futures"          # "futures" | "spot": separate pause switches, balances and risk settings

    def lot(self) -> Decimal:
        return Decimal(1).scaleb(-self.sz_decimals) if self.sz_decimals is not None else D(self.lot_size)

    def round_qty(self, qty) -> Decimal:
        """Round an absolute quantity down to the lot size. A float input that is a hair under a lot
        (0.09999999999 from a float computation) counts as the lot: that's float noise, not intent."""
        step = self.lot()
        q = abs(D(qty))
        if isinstance(qty, float):
            q += step * Decimal("1e-6")
        return round_to_step(q, step, "down")

    def round_price(self, px, side: Optional[str] = None, passive: bool = True) -> Decimal:
        """Round a price to what the venue accepts.

        passive=True rounds away from the market (buy down, sell up) so a limit never crosses by accident.
        passive=False rounds toward the market (used for marketable limits).
        """
        if side is None:
            mode = "nearest"
        elif side == "buy":
            mode = "down" if passive else "up"
        else:
            mode = "up" if passive else "down"
        if self.venue_rule == "hyperliquid":
            return hyperliquid_price(px, self.sz_decimals or 0, mode)
        if self.tick_size > 0:
            return round_to_step(px, self.tick_size, mode)
        return D(px)

    def check(self, qty, px) -> Decimal:
        """Return the sendable quantity or raise SizeError."""
        q = self.round_qty(qty)
        if q <= 0:
            raise SizeError(f"{self.symbol}: size {qty} rounds to 0 (lot {self.lot()})")
        if self.min_qty and q < D(self.min_qty):
            raise SizeError(f"{self.symbol}: size {q} below minimum {self.min_qty}")
        if self.min_notional and q * D(px) < D(self.min_notional):
            raise SizeError(f"{self.symbol}: notional {q * D(px):.2f} below minimum {self.min_notional}")
        return q


def hyperliquid_price(px, sz_decimals: int, mode: str = "nearest") -> Decimal:
    """Hyperliquid perps: at most 5 significant figures and at most (6 - szDecimals) decimals.
    Integer prices are always allowed."""
    p0 = D(px)
    if p0 <= 0:
        raise ValueError("price must be positive")
    max_dec = max(0, 6 - sz_decimals)
    if p0 == p0.to_integral_value() and p0 >= 10_000:
        return p0.quantize(Decimal(1))
    sig_mode = {"nearest": "nearest", "down": "down", "up": "up"}[mode]
    p = sig_round(p0, 5, sig_mode)
    return round_to_step(p, Decimal(1).scaleb(-max_dec), mode)

"""Instrument specs and exact price/size rounding.

Sizes are always rounded DOWN (never more risk than approved). Prices round toward the passive side unless
the caller asks otherwise. Decimal arithmetic avoids float artefacts such as 0.1 + 0.2.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Optional


class SizeError(ValueError):
    """The order can't be sent: too small after rounding, or below the venue minimum."""


def _d(x) -> Decimal:
    return Decimal(repr(x)) if isinstance(x, float) else Decimal(x)


def round_to_step(value: float, step: float, mode: str = "nearest") -> float:
    """Round to a multiple of `step`. mode: nearest | down | up (down/up are toward -inf/+inf)."""
    if step <= 0:
        raise ValueError("step must be positive")
    v, s = _d(value), _d(step)
    rounding = {"nearest": ROUND_HALF_EVEN, "down": ROUND_FLOOR, "up": ROUND_CEILING}[mode]
    return float((v / s).quantize(Decimal(1), rounding=rounding) * s)


def sig_round(value: float, sig: int, mode: str = "nearest") -> float:
    """Round to `sig` significant figures."""
    if value == 0:
        return 0.0
    v = _d(abs(value))
    exp = v.adjusted() - sig + 1
    q = Decimal(1).scaleb(exp)
    rounding = {"nearest": ROUND_HALF_EVEN, "down": ROUND_DOWN, "up": ROUND_CEILING}[mode]
    r = float(v.quantize(q, rounding=rounding))
    return r if value > 0 else -r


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

    def round_qty(self, qty: float) -> float:
        """Round an absolute quantity down to the lot size."""
        q = abs(qty)
        if self.sz_decimals is not None:
            step = 10.0 ** -self.sz_decimals
        else:
            step = self.lot_size
        return round_to_step(q + step * 1e-6, step, "down")      # 0.09999999999 is 0.1, not 0.09

    def round_price(self, px: float, side: Optional[str] = None, passive: bool = True) -> float:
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
        return px

    def check(self, qty: float, px: float) -> float:
        """Return the sendable quantity or raise SizeError."""
        q = self.round_qty(qty)
        if q <= 0:
            raise SizeError(f"{self.symbol}: size {qty} rounds to 0 (lot {self.lot_size})")
        if self.min_qty and q < self.min_qty:
            raise SizeError(f"{self.symbol}: size {q} below minimum {self.min_qty}")
        if self.min_notional and q * px < self.min_notional:
            raise SizeError(f"{self.symbol}: notional {q * px:.2f} below minimum {self.min_notional}")
        return q


def hyperliquid_price(px: float, sz_decimals: int, mode: str = "nearest") -> float:
    """Hyperliquid perps: at most 5 significant figures and at most (6 - szDecimals) decimals.
    Integer prices are always allowed."""
    if px <= 0:
        raise ValueError("price must be positive")
    max_dec = max(0, 6 - sz_decimals)
    if float(px).is_integer() and abs(px) >= 1e4:
        return float(px)
    sig_mode = {"nearest": "nearest", "down": "down", "up": "up"}[mode]
    p = sig_round(px, 5, sig_mode)
    return round_to_step(p, 10.0 ** -max_dec, mode)

"""Accounting: positions, cash, fees, funding and equity. Perpetual futures style (cash + unrealized PnL)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Dict

from .events import Fill, Side
from .num import D, ZERO


@dataclass
class Position:
    symbol: str
    qty: Decimal = ZERO       # signed: + long, - short (exact)
    avg_px: Decimal = ZERO
    realized: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO   # + received, - paid

    def __post_init__(self):
        self.qty, self.avg_px, self.realized = D(self.qty), D(self.avg_px), D(self.realized)
        self.fees, self.funding = D(self.fees), D(self.funding)

    def notional(self, px: float) -> float:
        """Mark-to-market estimate (float): marks come from the market, not the ledger."""
        return float(self.qty) * px

    def unrealized(self, px: float) -> float:
        return float(self.qty) * (px - float(self.avg_px)) if self.qty else 0.0


@dataclass
class Portfolio:
    cash: Decimal = ZERO                    # starting capital + realized - fees + funding (exact ledger)
    positions: Dict[str, Position] = field(default_factory=dict)
    marks: Dict[str, float] = field(default_factory=dict)   # last market prices (estimates, float)
    fees_total: Decimal = ZERO
    funding_total: Decimal = ZERO
    traded_notional: Decimal = ZERO

    def __post_init__(self):
        self.cash, self.fees_total, self.funding_total = D(self.cash), D(self.fees_total), D(self.funding_total)
        self.traded_notional = D(self.traded_notional)

    def pos(self, symbol: str) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol)
        return self.positions[symbol]

    def qty(self, symbol: str) -> Decimal:
        p = self.positions.get(symbol)
        return p.qty if p else ZERO

    def apply_fill(self, f: Fill) -> Decimal:
        """Update the position; returns the realized PnL of this fill (before fees). All exact."""
        p = self.pos(f.symbol)
        dq = f.qty * f.side.sign
        realized = ZERO
        if p.qty == 0 or (p.qty > 0) == (dq > 0):            # opening or adding
            new_qty = p.qty + dq
            p.avg_px = (p.avg_px * abs(p.qty) + f.px * abs(dq)) / abs(new_qty)
            p.qty = new_qty
        else:                                                  # reducing, closing or flipping
            closing = min(abs(dq), abs(p.qty))
            realized = closing * (f.px - p.avg_px) * (1 if p.qty > 0 else -1)
            rest = abs(dq) - closing
            p.qty += dq
            if p.qty == 0:                                     # exact: no dust left behind
                p.qty, p.avg_px = ZERO, ZERO
            elif rest > 0:                                     # flipped: the rest opens at the fill price
                p.avg_px = f.px
        p.realized += realized
        p.fees += f.fee
        self.cash += realized - f.fee
        self.fees_total += f.fee
        self.traded_notional += abs(f.qty * f.px)
        self.marks[f.symbol] = self.marks.get(f.symbol, float(f.px))
        return realized

    def apply_funding(self, symbol: str, rate: float, mark: float) -> Decimal:
        """Funding on a perp: longs pay a positive rate, shorts receive it. Returns the cash change."""
        p = self.positions.get(symbol)
        if not p or not p.qty:
            return ZERO
        amount = -p.qty * D(mark) * D(rate)
        p.funding += amount
        self.cash += amount
        self.funding_total += amount
        return amount

    def mark(self, symbol: str, px: float) -> None:
        self.marks[symbol] = px

    def _mark(self, s: str, p: Position) -> float:
        return self.marks.get(s, float(p.avg_px))

    def equity(self) -> float:
        """Mark-to-market equity (float estimate: the marks are market prices). The ledger itself is exact."""
        return float(self.cash) + sum(p.unrealized(self._mark(s, p)) for s, p in self.positions.items())

    def gross_exposure(self) -> float:
        return sum(abs(float(p.qty)) * self._mark(s, p) for s, p in self.positions.items())

    def net_exposure(self) -> float:
        return sum(float(p.qty) * self._mark(s, p) for s, p in self.positions.items())

    def exposure(self, symbol: str) -> float:
        p = self.positions.get(symbol)
        return float(p.qty) * self._mark(symbol, p) if p else 0.0

    def to_dict(self) -> dict:
        pos = {s: {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(p).items()}
               for s, p in self.positions.items()}
        return {"cash": str(self.cash), "positions": pos, "marks": dict(self.marks), "fees_total": str(self.fees_total),
                "funding_total": str(self.funding_total), "traded_notional": str(self.traded_notional)}

    @staticmethod
    def from_dict(d: dict) -> "Portfolio":
        pf = Portfolio(cash=d.get("cash", 0), marks=dict(d.get("marks", {})), fees_total=d.get("fees_total", 0),
                       funding_total=d.get("funding_total", 0), traded_notional=d.get("traded_notional", 0))
        pf.positions = {s: Position(**p) for s, p in d.get("positions", {}).items()}
        return pf


def side_of(qty) -> Side:
    return Side.BUY if qty > 0 else Side.SELL

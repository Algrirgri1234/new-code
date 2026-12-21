"""Accounting: positions, cash, fees, funding and equity. Perpetual futures style (cash + unrealized PnL)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict

from .events import Fill, Side


@dataclass
class Position:
    symbol: str
    qty: float = 0.0          # signed: + long, - short
    avg_px: float = 0.0
    realized: float = 0.0
    fees: float = 0.0
    funding: float = 0.0      # + received, - paid

    def notional(self, px: float) -> float:
        return self.qty * px

    def unrealized(self, px: float) -> float:
        return self.qty * (px - self.avg_px) if self.qty else 0.0


@dataclass
class Portfolio:
    cash: float = 0.0                       # starting capital + realized - fees + funding
    positions: Dict[str, Position] = field(default_factory=dict)
    marks: Dict[str, float] = field(default_factory=dict)
    fees_total: float = 0.0
    funding_total: float = 0.0
    traded_notional: float = 0.0

    def pos(self, symbol: str) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol)
        return self.positions[symbol]

    def qty(self, symbol: str) -> float:
        p = self.positions.get(symbol)
        return p.qty if p else 0.0

    def apply_fill(self, f: Fill) -> float:
        """Update the position; returns the realized PnL of this fill (before fees)."""
        p = self.pos(f.symbol)
        dq = f.qty * f.side.sign
        realized = 0.0
        if p.qty == 0 or (p.qty > 0) == (dq > 0):            # opening or adding
            new_qty = p.qty + dq
            p.avg_px = (p.avg_px * abs(p.qty) + f.px * abs(dq)) / abs(new_qty)
            p.qty = new_qty
        else:                                                  # reducing, closing or flipping
            closing = min(abs(dq), abs(p.qty))
            realized = closing * (f.px - p.avg_px) * (1 if p.qty > 0 else -1)
            rest = abs(dq) - closing
            p.qty += dq
            if abs(p.qty) < 1e-12:
                p.qty, p.avg_px = 0.0, 0.0
            elif rest > 0:                                     # flipped: the rest opens at the fill price
                p.avg_px = f.px
        p.realized += realized
        p.fees += f.fee
        self.cash += realized - f.fee
        self.fees_total += f.fee
        self.traded_notional += abs(f.qty * f.px)
        self.marks[f.symbol] = self.marks.get(f.symbol, f.px)
        return realized

    def apply_funding(self, symbol: str, rate: float, mark: float) -> float:
        """Funding on a perp: longs pay a positive rate, shorts receive it. Returns the cash change."""
        p = self.positions.get(symbol)
        if not p or not p.qty:
            return 0.0
        amount = -p.qty * mark * rate
        p.funding += amount
        self.cash += amount
        self.funding_total += amount
        return amount

    def mark(self, symbol: str, px: float) -> None:
        self.marks[symbol] = px

    def equity(self) -> float:
        return self.cash + sum(p.unrealized(self.marks.get(s, p.avg_px)) for s, p in self.positions.items())

    def gross_exposure(self) -> float:
        return sum(abs(p.qty) * self.marks.get(s, p.avg_px) for s, p in self.positions.items())

    def exposure(self, symbol: str) -> float:
        p = self.positions.get(symbol)
        return p.qty * self.marks.get(symbol, p.avg_px) if p else 0.0

    def to_dict(self) -> dict:
        return {"cash": self.cash, "positions": {s: asdict(p) for s, p in self.positions.items()},
                "marks": dict(self.marks), "fees_total": self.fees_total, "funding_total": self.funding_total,
                "traded_notional": self.traded_notional}

    @staticmethod
    def from_dict(d: dict) -> "Portfolio":
        pf = Portfolio(cash=d.get("cash", 0.0), marks=dict(d.get("marks", {})), fees_total=d.get("fees_total", 0.0),
                       funding_total=d.get("funding_total", 0.0), traded_notional=d.get("traded_notional", 0.0))
        pf.positions = {s: Position(**p) for s, p in d.get("positions", {}).items()}
        return pf


def side_of(qty: float) -> Side:
    return Side.BUY if qty > 0 else Side.SELL

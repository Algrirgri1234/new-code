"""Typed events shared by every package. Times are UTC epoch milliseconds."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @staticmethod
    def of(qty: float) -> "Side":
        return Side.BUY if qty > 0 else Side.SELL


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, Enum):
    NEW = "NEW"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"

    @property
    def terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED)


@dataclass
class Bar:
    """One OHLCV candle in the common schema, whatever the source."""
    symbol: str
    tf: str            # "1m", "5m", "15m", "1h", "4h", "1d"
    t: int             # open time
    o: float
    h: float
    l: float
    c: float
    v: float           # volume in base units
    closed: bool = True
    source: str = ""

    @property
    def t_close(self) -> int:
        return self.t + TF_MS[self.tf]


@dataclass
class Book:
    """Top of book plus resting size near the touch (both sides), in the common schema."""
    symbol: str
    t: int
    bid: float
    ask: float
    bid_sz: float = 0.0
    ask_sz: float = 0.0
    bid_depth_usd: float = 0.0   # USD resting within `depth_bps` of the mid
    ask_depth_usd: float = 0.0
    depth_bps: float = 10.0
    source: str = ""

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 1e4 if self.mid > 0 else float("inf")


@dataclass
class Signal:
    """A strategy's view on one symbol. It says nothing about size: that is the risk engine's job."""
    symbol: str
    t: int
    strategy: str
    direction: int            # +1 long, -1 short, 0 flat
    strength: float           # 0..1, how far toward a full position the strategy wants to be
    confidence: float         # 0..1
    horizon: int              # how long the view is meant to hold, in milliseconds
    expected_edge: float      # expected return over the horizon after costs, in basis points
    regime: str               # e.g. "trend", "range", "high_vol", "no_data"
    features: Dict[str, float] = field(default_factory=dict)
    reason: str = ""


@dataclass
class OrderIntent:
    """What the portfolio wants to do. Becomes orders only after the risk engine approves it."""
    intent_id: str
    symbol: str
    side: Side
    qty: float
    order_type: OrderType = OrderType.LIMIT
    limit_px: Optional[float] = None
    post_only: bool = True
    reduce_only: bool = False
    algo: str = "passive"          # passive (post-only at touch, then fall back) | twap | market
    urgency: float = 0.0           # 0 = patient, 1 = take liquidity now
    reason: str = ""
    t: int = 0


@dataclass
class Order:
    client_id: str                 # idempotency key: the same id is never sent twice
    intent_id: str
    symbol: str
    side: Side
    qty: float
    order_type: OrderType
    limit_px: Optional[float] = None
    post_only: bool = False
    reduce_only: bool = False
    status: OrderStatus = OrderStatus.NEW
    filled_qty: float = 0.0
    avg_px: float = 0.0
    fees: float = 0.0
    venue_id: str = ""
    created_t: int = 0
    updated_t: int = 0
    reject_reason: str = ""
    parent_id: str = ""            # TWAP child orders point to the parent

    @property
    def remaining(self) -> float:
        return max(0.0, self.qty - self.filled_qty)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"], d["order_type"], d["status"] = self.side.value, self.order_type.value, self.status.value
        return d

    @staticmethod
    def from_dict(d: dict) -> "Order":
        d = dict(d)
        d["side"], d["order_type"], d["status"] = Side(d["side"]), OrderType(d["order_type"]), OrderStatus(d["status"])
        return Order(**d)


@dataclass
class Fill:
    client_id: str
    symbol: str
    side: Side
    qty: float
    px: float
    fee: float
    liquidity: str                 # "maker" | "taker"
    t: int
    fill_id: str = ""              # unique per fill: lets accounting apply each fill exactly once


@dataclass
class OrderUpdate:
    order: Order
    t: int
    note: str = ""


@dataclass
class RiskDecision:
    intent_id: str
    symbol: str
    approved: bool
    qty: float
    reasons: List[str] = field(default_factory=list)
    t: int = 0


@dataclass
class Alert:
    level: str                     # info | warn | error | critical
    text: str
    t: int = 0
    key: str = ""                  # same key = same incident (used to rate-limit)


@dataclass
class DataGap:
    symbol: str
    tf: str
    start: int
    end: int
    filled: bool
    t: int = 0


@dataclass
class Timer:
    t: int


@dataclass
class Flatten:
    """Close everything now (kill switch)."""
    reason: str
    t: int = 0


@dataclass
class EquityMark:
    t: int
    equity: float


TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}

"""Typed events shared by every package. Times are UTC epoch milliseconds."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from .num import D, D_opt, ZERO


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
    """INTENT -> VALIDATED -> SENT -> ACK -> PARTIAL_FILL -> FILLED / CANCELED / REJECTED / EXPIRED.

    INTENT: the portfolio wants it, risk hasn't looked yet. VALIDATED: risk approved and the size/price are rounded
    to exchange rules (journaled). SENT: handed to the venue (journaled before the network call, so a crash in
    between is recovered by asking the venue about that client id). ACK: the venue has it on the book.
    EXPIRED: the venue ended it without our asking (IOC remainder, time in force)."""
    INTENT = "INTENT"
    VALIDATED = "VALIDATED"
    SENT = "SENT"
    ACK = "ACK"
    PARTIAL_FILL = "PARTIAL_FILL"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"

    @classmethod
    def _missing_(cls, value):            # state files written before the 9-state machine
        return {"NEW": cls.ACK, "PARTIAL": cls.PARTIAL_FILL}.get(value)

    @property
    def terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED)

    @property
    def working(self) -> bool:
        """On the venue (or on its way there) and able to fill."""
        return self in (OrderStatus.SENT, OrderStatus.ACK, OrderStatus.PARTIAL_FILL)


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
    rt: int = 0        # local receive time (0 = unknown: treated as available at the close)

    @property
    def t_close(self) -> int:
        return self.t + TF_MS[self.tf]


@dataclass
class Book:
    """Top of book, the first levels and resting size near the touch, in the common schema.

    Three clocks: `t` is the exchange's time (exchange_ts), `rt` when we received it (local_recv_ts), and the bus
    hands it on at the clock's now (event_ts). Latency checks use rt - t and now - rt."""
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
    rt: int = 0                  # local receive time; 0 = same as t (backtests)
    bids: List[Tuple[float, float]] = field(default_factory=list)   # [(px, size)] best first, up to 5+
    asks: List[Tuple[float, float]] = field(default_factory=list)

    def __post_init__(self):
        if not self.rt:
            self.rt = self.t
        if not self.bids and self.bid_sz:
            self.bids = [(self.bid, self.bid_sz)]
        if not self.asks and self.ask_sz:
            self.asks = [(self.ask, self.ask_sz)]

    @property
    def exchange_ts(self) -> int:
        return self.t

    @property
    def local_recv_ts(self) -> int:
        return self.rt

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> float:
        return (self.ask - self.bid) / self.mid * 1e4 if self.mid > 0 else float("inf")


@dataclass
class Trade:
    """One public trade. side is the aggressor ("buy" lifted the ask, "sell" hit the bid)."""
    symbol: str
    t: int
    px: float
    sz: float
    side: str
    rt: int = 0
    tid: int = 0

    def __post_init__(self):
        if not self.rt:
            self.rt = self.t


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"

    @property
    def sign(self) -> int:
        return {"LONG": 1, "SHORT": -1, "FLAT": 0}[self.value]

    @staticmethod
    def of(x) -> "Direction":
        if isinstance(x, Direction):
            return x
        if isinstance(x, str):
            return Direction(x.upper())
        return Direction.LONG if x > 0 else Direction.SHORT if x < 0 else Direction.FLAT


@dataclass
class Signal:
    """SignalEvent: a strategy's view on one symbol. It never sends orders and says nothing about size in money:
    that is the risk engine's job. `to_event()` gives the unified schema shared by every strategy."""
    symbol: str
    t: int
    strategy_id: str
    direction: Direction          # LONG | SHORT | FLAT (ints +1/-1/0 are accepted and converted)
    strength: float               # 0..1, how far toward a full position the strategy wants to be
    confidence: float             # 0..1
    horizon_ms: int               # how long the view is meant to hold
    expected_edge_bps: float      # expected return over the horizon after costs
    regime: str                   # TRENDING | MEAN_REVERTING | HIGH_VOL_CHOP | ILLIQUID_SHOCK | UNKNOWN
    features: Dict[str, float] = field(default_factory=dict)
    reason: str = ""              # for humans
    reason_code: str = ""         # for machines, e.g. TREND_LONG, FLAT_RANGE
    max_slippage_bps: float = 0.0 # beyond this, crossing the spread eats the edge: execution must not pay more
    component: bool = False       # one input of a combined signal (audited, not traded on its own)

    def __post_init__(self):
        self.direction = Direction.of(self.direction)
        for name in ("strength", "confidence"):
            v = getattr(self, name)
            if not 0.0 <= v <= 1.0:
                raise ValueError(f"{name} must be within 0..1, got {v}")
        if self.horizon_ms < 0:
            raise ValueError("horizon_ms must be >= 0")
        if self.expected_edge_bps != self.expected_edge_bps:
            raise ValueError("expected_edge_bps is NaN")
        if not self.reason_code:
            self.reason_code = f"{self.strategy_id.upper()}_{self.direction.value}"

    @property
    def sign(self) -> int:
        return self.direction.sign

    def to_event(self) -> dict:
        return {"strategy_id": self.strategy_id, "symbol": self.symbol, "direction": self.direction.value,
                "expected_edge_bps": self.expected_edge_bps, "confidence": self.confidence,
                "horizon_ms": self.horizon_ms, "max_slippage_bps": self.max_slippage_bps, "regime": self.regime,
                "reason_code": self.reason_code}


@dataclass
class OrderIntent:
    """What the portfolio wants to do. Becomes orders only after the risk engine approves it."""
    intent_id: str
    symbol: str
    side: Side
    qty: Decimal
    order_type: OrderType = OrderType.LIMIT
    limit_px: Optional[Decimal] = None
    post_only: bool = True
    reduce_only: bool = False
    algo: str = "passive"          # passive (post-only at touch, then fall back) | twap | market
    urgency: float = 0.0           # 0 = patient, 1 = take liquidity now
    reason: str = ""
    t: int = 0
    expected_edge_bps: float = 0.0     # from the signal: what the trade is expected to earn after costs
    max_slippage_bps: float = 0.0      # from the signal: 0 = use the execution default

    def __post_init__(self):
        self.qty, self.limit_px = D(self.qty), D_opt(self.limit_px)


@dataclass
class Order:
    client_id: str                 # idempotency key: the same id is never sent twice
    intent_id: str
    symbol: str
    side: Side
    qty: Decimal
    order_type: OrderType
    limit_px: Optional[Decimal] = None
    post_only: bool = False
    reduce_only: bool = False
    status: OrderStatus = OrderStatus.VALIDATED
    filled_qty: Decimal = ZERO
    avg_px: Decimal = ZERO
    fees: Decimal = ZERO
    venue_id: str = ""
    created_t: int = 0
    updated_t: int = 0
    reject_reason: str = ""
    parent_id: str = ""            # TWAP child orders point to the parent

    def __post_init__(self):
        self.qty, self.filled_qty, self.avg_px, self.fees = D(self.qty), D(self.filled_qty), D(self.avg_px), D(self.fees)
        self.limit_px = D_opt(self.limit_px)

    @property
    def remaining(self) -> Decimal:
        return max(ZERO, self.qty - self.filled_qty)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"], d["order_type"], d["status"] = self.side.value, self.order_type.value, self.status.value
        for k in ("qty", "limit_px", "filled_qty", "avg_px", "fees"):
            d[k] = None if d[k] is None else str(d[k])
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
    qty: Decimal
    px: Decimal
    fee: Decimal
    liquidity: str                 # "maker" | "taker"
    t: int
    fill_id: str = ""              # unique per fill: lets accounting apply each fill exactly once

    def __post_init__(self):
        self.qty, self.px, self.fee = D(self.qty), D(self.px), D(self.fee)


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
    qty: Decimal
    reasons: List[str] = field(default_factory=list)
    t: int = 0

    def __post_init__(self):
        self.qty = D(self.qty)


@dataclass
class ExecutionReport:
    """One intent, start to finish: what was decided, what the book looked like when we sent, what we got.
    implementation shortfall = (average fill - mid when decided) signed by side, in bps; positive is a cost."""
    intent_id: str
    symbol: str
    side: str
    qty: Decimal
    filled: Decimal
    avg_px: Decimal
    arrival_mid: float
    shortfall_bps: float
    fees_bps: float
    fill_ratio: float
    algo: str
    why: str
    t: int
    book_at_send: Dict[str, float] = field(default_factory=dict)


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

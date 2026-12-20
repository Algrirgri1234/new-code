"""Plain data containers shared by every module."""
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class Candle:
    t: int          # open time, ms
    o: float
    h: float
    l: float
    c: float
    v: float        # volume in base units


@dataclass
class MarketInfo:
    name: str               # our key, e.g. "BTC"
    display: str            # "Bitcoin"
    kind: str               # crypto | stock | commodity
    symbol: str             # venue id: "BTC", "xyz:NVDA", "BTC/USDT:USDT"
    leverage: int           # min(video leverage, venue max, MAX_LEVERAGE)
    venue_max_leverage: int
    dex: str = ""           # Hyperliquid builder dex ("" = main)
    sz_decimals: Optional[int] = None


@dataclass
class Ctx:
    mark: float
    funding_8h_pct: float       # funding normalised to 8 hours, in %
    funding_raw_pct: float      # funding as the venue shows it, in %
    funding_interval_h: float
    oi_usd: float
    change_24h_pct: float


@dataclass
class Signal:
    market: str
    side: Optional[str]         # "long" | "short" | None
    score: int
    price: float
    sl: float = 0.0
    tp: float = 0.0
    leverage: int = 0
    reason: str = ""
    sweep_px: float = 0.0
    level_px: float = 0.0
    level_touches: int = 0
    level_usd: float = 0.0
    entry_clusters: List[Tuple[float, float]] = field(default_factory=list)       # (price, usd)
    stop_clusters: List[Tuple[float, float, int, str]] = field(default_factory=list)  # (price, usd, touches, kind)
    pivots: List[Tuple[int, float, str, int]] = field(default_factory=list)        # (bar index, price, kind, touches)
    details: dict = field(default_factory=dict)

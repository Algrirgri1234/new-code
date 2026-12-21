"""Engine settings. Defaults are conservative; override with ENGINE_* variables in .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))
except Exception:
    pass


def env(key, default, cast=None):
    v = os.getenv(key)
    if v is None or v.strip() == "":
        return default
    v = v.strip()
    cast = cast or type(default)
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    if cast in (list, tuple):
        return [x.strip() for x in v.split(",") if x.strip()]
    try:
        return cast(v)
    except Exception:
        return default


# canonical name: (Hyperliquid coin, Binance USDT-M symbol, sector)
MARKETS: Dict[str, Tuple[str, str, str]] = {
    "BTC": ("BTC", "BTCUSDT", "crypto-major"),
    "ETH": ("ETH", "ETHUSDT", "crypto-major"),
    "SOL": ("SOL", "SOLUSDT", "crypto-alt"),
    "XRP": ("XRP", "XRPUSDT", "crypto-alt"),
    "HYPE": ("HYPE", "HYPEUSDT", "crypto-alt"),
    "ZEC": ("ZEC", "ZECUSDT", "crypto-alt"),
    "NEAR": ("NEAR", "NEARUSDT", "crypto-alt"),
    "NVDA": ("xyz:NVDA", "NVDAUSDT", "equity"),
    "XYZ100": ("xyz:XYZ100", "", "equity"),
    "CL": ("xyz:CL", "CLUSDT", "commodity"),
    "SILVER": ("xyz:SILVER", "XAGUSDT", "commodity"),
}


@dataclass
class StrategyCfg:
    tf: str = "4h"
    lookbacks: List[int] = field(default_factory=lambda: [6, 18, 42, 90])   # 1, 3, 7, 15 days of 4h bars
    vol_halflife: int = 30                     # bars, EWMA volatility
    er_window: int = 42                        # efficiency ratio window (trend vs range)
    er_min: float = 0.25                       # below this the market is called a range: stand aside
    exit_er_frac: float = 0.6                  # hysteresis: an open trend is kept until efficiency < er_min * 0.6
    min_agreement: float = 0.5                 # |mean sign of lookbacks| needed to take a side
    vol_pct_window: int = 180
    high_vol_pct: float = 0.9                  # above this volatility percentile: half size
    horizon_bars: int = 42
    edge_beta: float = 0.08                    # expected return per unit signal, in volatility units (calibrated)
    min_edge_bps: float = 5.0                  # skip when expected edge after costs is below this
    allow_short: bool = True
    warmup_bars: int = 200


@dataclass
class RiskCfg:
    target_vol: float = 0.20                   # portfolio annualized volatility target
    asset_vol_cap: float = 0.40                # one asset's share of the risk budget, annualized
    kelly_fraction: float = 0.25               # fraction of full Kelly
    kelly_cap: float = 1.0                     # max notional/equity from Kelly
    max_asset_frac: float = 1.0                # max |notional| per asset / equity
    max_sector_frac: float = 1.5               # max |notional| per sector / equity
    max_gross: float = 2.5                     # max sum |notional| / equity
    max_corr_cluster: float = 1.5              # max correlated same-direction exposure / equity
    corr_threshold: float = 0.7
    corr_window: int = 120                     # bars
    daily_dd_kill: float = 0.03                # flatten and stop for the day after -3% from the day start
    max_dd_kill: float = 0.15                  # flatten and stop until reset after -15% from the peak
    max_spread_bps: float = 15.0
    min_depth_mult: float = 3.0                # resting depth near the touch must be >= 3x the order notional
    stale_after_s: float = 120.0               # no market data for this long: no new risk
    rebalance_band: float = 0.40               # trade only if the target moved >40% of the current size
    min_trade_frac: float = 0.02               # and by at least 2% of equity
    resize_every_bars: int = 6                 # size changes (not entries/exits/flips) only once a day on 4h bars
    max_orders_per_min: int = 30
    day_start_hour_utc: int = 0


@dataclass
class ExecCfg:
    maker_fee_bps: float = 1.5                 # Hyperliquid base tier
    taker_fee_bps: float = 4.5
    slippage_bps: float = 2.0
    impact_bps_per_depth: float = 5.0          # extra bps when the order equals the resting depth
    latency_ms: int = 250
    passive_timeout_s: float = 90.0            # post-only at the touch this long, then cross
    passive_reprices: int = 2
    max_cross_bps: float = 25.0                # marketable orders never pay more than this past the touch
    twap_slices: int = 4
    twap_minutes: float = 8.0
    twap_above_frac: float = 0.5               # TWAP when the trade is more than 50% of equity


@dataclass
class EngineCfg:
    mode: str = "paper"                        # paper only; live needs an exchange adapter
    equity: float = 1000.0
    data_dir: str = os.path.join(ROOT, "engine_data")
    markets: List[str] = field(default_factory=lambda: list(MARKETS))
    strategy: StrategyCfg = field(default_factory=StrategyCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    exec: ExecCfg = field(default_factory=ExecCfg)
    reconcile_every_s: float = 300.0
    snapshot_every_s: float = 300.0
    record_ticks: bool = True
    tick_retention_days: int = 14
    telegram_token: str = ""
    telegram_chat: str = ""


def load() -> EngineCfg:
    c = EngineCfg()
    c.mode = env("ENGINE_MODE", c.mode)
    c.equity = env("ENGINE_EQUITY", c.equity, float)
    c.data_dir = env("ENGINE_DATA_DIR", c.data_dir)
    c.markets = env("ENGINE_MARKETS", c.markets, list)
    c.strategy.tf = env("ENGINE_TF", c.strategy.tf)
    c.strategy.er_min = env("ENGINE_ER_MIN", c.strategy.er_min, float)
    c.strategy.edge_beta = env("ENGINE_EDGE_BETA", c.strategy.edge_beta, float)
    c.strategy.allow_short = env("ENGINE_ALLOW_SHORT", c.strategy.allow_short, bool)
    c.risk.target_vol = env("ENGINE_TARGET_VOL", c.risk.target_vol, float)
    c.risk.daily_dd_kill = env("ENGINE_DAILY_DD", c.risk.daily_dd_kill, float)
    c.risk.max_dd_kill = env("ENGINE_MAX_DD", c.risk.max_dd_kill, float)
    c.risk.max_gross = env("ENGINE_MAX_GROSS", c.risk.max_gross, float)
    c.record_ticks = env("ENGINE_RECORD_TICKS", c.record_ticks, bool)
    c.telegram_token = env("TELEGRAM_TOKEN", "")
    c.telegram_chat = env("TELEGRAM_CHAT_ID", "")
    return c

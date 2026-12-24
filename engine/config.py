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
    max_net: float = 1.5                       # max |longs - shorts| / equity
    max_corr_cluster: float = 1.5              # max correlated same-direction exposure / equity
    corr_threshold: float = 0.7
    corr_window: int = 120                     # bars
    daily_dd_kill: float = 0.03                # flatten and stop for the day after -3% from the day start
    max_dd_kill: float = 0.15                  # flatten and stop until reset after -15% from the peak
    max_spread_bps: float = 15.0
    min_depth_mult: float = 3.0                # resting depth near the touch must be >= 3x the order notional
    stale_after_s: float = 120.0               # no market data for this long: no new risk
    max_latency_ms: int = 3000                 # exchange time -> our receive time above this: no new risk
    max_consecutive_losses: int = 5            # rolling loss window (watchdog): pause after this many losers
    loss_window_trades: int = 20               # ... or when the win rate of the last N closed trades
    min_win_rate: float = 0.25                 # ... falls below this
    loss_pause_h: float = 6.0                  # how long that pause lasts
    heartbeat_timeout_s: float = 90.0          # engine silent this long: watchdog cancels every open order
    disconnect_cancel_s: float = 15.0          # market data down this long: the engine cancels its open orders
    sizing: str = "vol_target"                 # vol_target | fixed_usd (each coin trades a fixed dollar amount)
    coin_budget_usd: float = 100.0             # fixed_usd: position size per coin, in dollars of notional
    coin_budgets: str = ""                     # fixed_usd: per-coin overrides, e.g. "BTC:150,ZEC:50"
    max_corr_same_dir: int = 0                 # 0 = off; else at most this many same-direction positions among
                                               # assets correlated above corr_threshold (e.g. SOL, NEAR)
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
    large_order_algo: str = "twap"             # twap | iceberg, for trades above twap_above_frac
    iceberg_display_frac: float = 0.2          # Iceberg shows this share of the order at a time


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


# ---------------------------------------------------------------- strict schema
class ConfigError(ValueError):
    """Settings that can't be trusted. The engine refuses to start rather than trade on a typo."""


_SECTIONS = {"STRATEGY": "strategy", "RISK": "risk", "EXEC": "exec"}
_ALIASES = {                      # short names kept from earlier versions
    "ENGINE_TF": ("strategy", "tf"), "ENGINE_ER_MIN": ("strategy", "er_min"),
    "ENGINE_EDGE_BETA": ("strategy", "edge_beta"), "ENGINE_ALLOW_SHORT": ("strategy", "allow_short"),
    "ENGINE_TARGET_VOL": ("risk", "target_vol"), "ENGINE_DAILY_DD": ("risk", "daily_dd_kill"),
    "ENGINE_MAX_DD": ("risk", "max_dd_kill"), "ENGINE_MAX_GROSS": ("risk", "max_gross"),
}
_NOT_FROM_ENV = {"strategy", "risk", "exec", "telegram_token", "telegram_chat"}

# (section or "", field) -> (low, high) inclusive. Anything outside is refused.
RANGES = {
    ("", "equity"): (1.0, 1e9),
    ("", "reconcile_every_s"): (5, 86_400), ("", "snapshot_every_s"): (5, 86_400),
    ("", "tick_retention_days"): (1, 365),
    ("strategy", "vol_halflife"): (2, 1000), ("strategy", "er_window"): (5, 1000),
    ("strategy", "er_min"): (0.0, 1.0), ("strategy", "exit_er_frac"): (0.0, 1.0),
    ("strategy", "min_agreement"): (0.0, 1.0), ("strategy", "vol_pct_window"): (20, 5000),
    ("strategy", "high_vol_pct"): (0.5, 1.0), ("strategy", "horizon_bars"): (1, 1000),
    ("strategy", "edge_beta"): (-1.0, 1.0), ("strategy", "min_edge_bps"): (0.0, 1000.0),
    ("strategy", "warmup_bars"): (10, 10_000),
    ("risk", "target_vol"): (0.01, 1.0), ("risk", "asset_vol_cap"): (0.01, 2.0),
    ("risk", "kelly_fraction"): (0.05, 0.5), ("risk", "kelly_cap"): (0.0, 5.0),
    ("risk", "max_asset_frac"): (0.0, 5.0), ("risk", "max_sector_frac"): (0.0, 10.0),
    ("risk", "max_gross"): (0.0, 10.0), ("risk", "max_net"): (0.0, 10.0),
    ("risk", "max_corr_cluster"): (0.0, 10.0), ("risk", "corr_threshold"): (0.0, 1.0),
    ("risk", "corr_window"): (10, 5000),
    ("risk", "daily_dd_kill"): (0.001, 0.2), ("risk", "max_dd_kill"): (0.01, 0.5),
    ("risk", "max_spread_bps"): (0.1, 500.0), ("risk", "min_depth_mult"): (0.0, 100.0),
    ("risk", "stale_after_s"): (1.0, 3600.0), ("risk", "max_latency_ms"): (50, 60_000),
    ("risk", "rebalance_band"): (0.0, 1.0), ("risk", "min_trade_frac"): (0.0, 1.0),
    ("risk", "resize_every_bars"): (1, 1000), ("risk", "max_orders_per_min"): (1, 1000),
    ("risk", "day_start_hour_utc"): (0, 23), ("risk", "max_consecutive_losses"): (1, 100),
    ("risk", "loss_window_trades"): (2, 1000), ("risk", "min_win_rate"): (0.0, 1.0),
    ("risk", "loss_pause_h"): (0.0, 720.0), ("risk", "heartbeat_timeout_s"): (10.0, 3600.0),
    ("risk", "disconnect_cancel_s"): (1.0, 3600.0), ("risk", "max_corr_same_dir"): (0, 50),
    ("risk", "coin_budget_usd"): (0.0, 1e7),
    ("exec", "maker_fee_bps"): (-5.0, 50.0), ("exec", "taker_fee_bps"): (0.0, 50.0),
    ("exec", "slippage_bps"): (0.0, 200.0), ("exec", "impact_bps_per_depth"): (0.0, 500.0),
    ("exec", "latency_ms"): (0, 60_000), ("exec", "passive_timeout_s"): (1.0, 3600.0),
    ("exec", "passive_reprices"): (0, 20), ("exec", "max_cross_bps"): (0.5, 500.0),
    ("exec", "twap_slices"): (1, 100), ("exec", "twap_minutes"): (0.1, 1440.0),
    ("exec", "twap_above_frac"): (0.0, 10.0), ("exec", "iceberg_display_frac"): (0.01, 1.0),
}


def _cast(raw: str, current, name: str):
    """Convert an environment string to the type of the current value, strictly."""
    v = raw.strip()
    if isinstance(current, bool):
        low = v.lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"{name}={raw!r}: expected true/false")
    if isinstance(current, int):
        try:
            return int(v)
        except ValueError:
            raise ConfigError(f"{name}={raw!r}: expected a whole number") from None
    if isinstance(current, float):
        try:
            x = float(v)
        except ValueError:
            raise ConfigError(f"{name}={raw!r}: expected a number") from None
        if x != x or x in (float("inf"), float("-inf")):
            raise ConfigError(f"{name}={raw!r}: not a finite number")
        return x
    if isinstance(current, list):
        items = [x.strip() for x in v.split(",") if x.strip()]
        if current and isinstance(current[0], int):
            try:
                return [int(x) for x in items]
            except ValueError:
                raise ConfigError(f"{name}={raw!r}: expected whole numbers separated by commas") from None
        return items
    return v


def parse_budgets(text: str) -> Dict[str, float]:
    """"BTC:150, ZEC:50" -> {"BTC": 150.0, "ZEC": 50.0}. Unknown market, bad number or negative amount -> ValueError."""
    out: Dict[str, float] = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, amount = part.partition(":")
        name = name.strip().upper()
        if not sep or name not in MARKETS:
            raise ValueError(f"{part!r}: expected MARKET:dollars with a known market")
        try:
            v = float(amount)
        except ValueError:
            raise ValueError(f"{part!r}: {amount!r} is not a number") from None
        if not 0 <= v <= 1e7 or v != v:
            raise ValueError(f"{part!r}: amount out of range")
        out[name] = v
    return out


def validate(c: EngineCfg) -> EngineCfg:
    """Every problem at once, so one restart fixes them all."""
    errs = []
    if c.mode != "paper":
        errs.append(f"mode={c.mode!r}: only 'paper' exists (no live exchange adapter)")
    bad = [m for m in c.markets if m not in MARKETS]
    if bad or not c.markets:
        errs.append(f"markets: unknown {bad}" if bad else "markets: empty")
    from .core.events import TF_MS
    if c.strategy.tf not in TF_MS:
        errs.append(f"strategy.tf={c.strategy.tf!r}: one of {sorted(TF_MS)}")
    lb = c.strategy.lookbacks
    if not lb or any(x < 1 for x in lb) or lb != sorted(set(lb)):
        errs.append(f"strategy.lookbacks={lb}: positive, increasing, no repeats")
    if c.risk.sizing not in ("vol_target", "fixed_usd"):
        errs.append(f"risk.sizing={c.risk.sizing!r}: vol_target or fixed_usd")
    try:
        parse_budgets(c.risk.coin_budgets)
    except ValueError as e:
        errs.append(f"risk.coin_budgets: {e}")
    if c.exec.large_order_algo not in ("twap", "iceberg"):
        errs.append(f"exec.large_order_algo={c.exec.large_order_algo!r}: twap or iceberg")
    for (sec, name), (lo, hi) in RANGES.items():
        obj = getattr(c, sec) if sec else c
        v = getattr(obj, name)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errs.append(f"{sec + '.' if sec else ''}{name}={v!r}: not a number")
        elif not lo <= v <= hi:
            errs.append(f"{sec + '.' if sec else ''}{name}={v}: must be between {lo} and {hi}")
    if c.risk.max_dd_kill <= c.risk.daily_dd_kill:
        errs.append("risk.max_dd_kill must be bigger than risk.daily_dd_kill")
    if c.strategy.warmup_bars < max(lb or [0]) + 2:
        errs.append("strategy.warmup_bars must cover the longest lookback")
    if errs:
        raise ConfigError("bad settings:\n  - " + "\n  - ".join(errs))
    return c


def load(environ=None) -> EngineCfg:
    """Read ENGINE_* settings strictly: unknown names, wrong types and values out of range all stop the engine.
    Names: ENGINE_<FIELD> (e.g. ENGINE_EQUITY) or ENGINE_<SECTION>_<FIELD> (e.g. ENGINE_RISK_MAX_NET)."""
    env_ = os.environ if environ is None else environ
    c = EngineCfg()
    errs = []
    for key, raw in sorted(env_.items()):
        if not key.startswith("ENGINE_") or raw is None or raw.strip() == "":
            continue
        try:
            if key in _ALIASES:
                sec, name = _ALIASES[key]
                obj = getattr(c, sec)
            else:
                rest = key[len("ENGINE_"):].lower()
                head = rest.split("_", 1)[0].upper()
                if head in _SECTIONS and "_" in rest:
                    obj, name = getattr(c, _SECTIONS[head]), rest.split("_", 1)[1]
                else:
                    obj, name = c, rest
                if name in _NOT_FROM_ENV or not hasattr(obj, name) or name.startswith("_"):
                    raise ConfigError(f"{key}: unknown setting (typo?)")
            setattr(obj, name, _cast(raw, getattr(obj, name), key))
        except ConfigError as e:
            errs.append(str(e))
    if errs:
        raise ConfigError("bad settings:\n  - " + "\n  - ".join(errs))
    c.telegram_token = env_.get("TELEGRAM_TOKEN", "") or ""
    c.telegram_chat = env_.get("TELEGRAM_CHAT_ID", "") or ""
    return validate(c)

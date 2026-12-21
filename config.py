"""All settings. Change them in the .env file, not here."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(HERE, ".env"))
except Exception:
    pass


def _env(key, default=None, cast=str):
    v = os.getenv(key)
    if v is None or v.strip() == "":
        return default
    v = v.strip()
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    try:
        return cast(v)
    except Exception:
        return default


# The 11 markets from the video, with the leverage the video used on each.
# (key, display name, type, video leverage, names to look for on the venue)
MARKETS = [
    ("BTC", "Bitcoin", "crypto", 40, ["BTC"]),
    ("ETH", "Ethereum", "crypto", 25, ["ETH"]),
    ("SOL", "Solana", "crypto", 20, ["SOL"]),
    ("XRP", "XRP", "crypto", 20, ["XRP"]),
    ("HYPE", "Hyperliquid", "crypto", 10, ["HYPE"]),
    ("ZEC", "Zcash", "crypto", 10, ["ZEC"]),
    ("NEAR", "NEAR", "crypto", 10, ["NEAR"]),
    ("NVDA", "NVIDIA", "stock", 10, ["NVDA"]),
    ("XYZ100", "XYZ100 Index", "stock", 30, ["XYZ100", "NDX", "NAS100", "US100"]),
    ("CL", "WTI Crude Oil", "commodity", 20, ["CL", "WTI", "OIL", "USOIL", "CRUDE"]),
    ("SILVER", "Silver", "commodity", 25, ["SILVER", "XAG"]),
]


class Config:
    def __init__(self):
        # where it trades
        self.VENUE = _env("VENUE", "paper").lower()            # paper | binance_demo | binance_live
        self.DATA_SOURCE = _env("DATA_SOURCE", "hyperliquid").lower()  # paper mode only: hyperliquid | binance
        self.LIVE_TRADING = _env("LIVE_TRADING", False, bool)  # must be true for binance_live

        # money and risk
        self.START_BALANCE = _env("START_BALANCE", 100.0, float)
        self.RISK_MODE = _env("RISK_MODE", "video").lower()    # video | safe
        self.MARGIN_FRACTION = _env("MARGIN_FRACTION", 0.95, float)   # video mode: share of the bankroll used as margin
        self.MAX_LEVERAGE = _env("MAX_LEVERAGE", 40, int)
        self.RISK_PER_TRADE_PCT = _env("RISK_PER_TRADE_PCT", 1.0, float)  # safe mode
        self.SAFE_MAX_LEVERAGE = _env("SAFE_MAX_LEVERAGE", 5, int)        # safe mode
        self.MIN_SCORE = _env("MIN_SCORE", 70, int)
        self.HALT_AT_PCT = _env("HALT_AT_PCT", 50.0, float)    # stop opening trades below this % of the start
        # stop opening trades for the rest of the session once it is down this % (0 = off)
        self.SESSION_STOP_PCT = _env("SESSION_STOP_PCT", 0.0, float)
        self.MAX_HOLD_MINUTES = _env("MAX_HOLD_MINUTES", 90, int)

        # session (the video ran 22:00 -> 08:00)
        self.TIMEZONE = _env("TIMEZONE", "Asia/Riyadh")
        self.SESSION_START = _env("SESSION_START", "22:00")
        self.SESSION_END = _env("SESSION_END", "08:00")
        self.ALWAYS_ON = _env("ALWAYS_ON", False, bool)
        self.CLOSE_AT_SESSION_END = _env("CLOSE_AT_SESSION_END", True, bool)

        # paper-trading realism
        self.FEE_RATE_PCT = _env("FEE_RATE_PCT", 0.05, float)  # per side, on the full position size
        self.SLIPPAGE_PCT = _env("SLIPPAGE_PCT", 0.02, float)

        # alerts
        self.TELEGRAM_TOKEN = _env("TELEGRAM_TOKEN", "")
        self.TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID", "")
        self.SEND_CARDS = _env("SEND_CARDS", True, bool)
        self.STATUS_MINUTES = _env("STATUS_MINUTES", 60, int)

        # keys
        self.BINANCE_API_KEY = _env("BINANCE_API_KEY", "")
        self.BINANCE_API_SECRET = _env("BINANCE_API_SECRET", "")
        self.ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY", "")
        self.CLAUDE_MODEL = _env("CLAUDE_MODEL", "claude-fable-5-2")
        use = _env("USE_CLAUDE", None, bool)
        self.USE_CLAUDE = bool(self.ANTHROPIC_API_KEY) if use is None else (use and bool(self.ANTHROPIC_API_KEY))
        self.BRAIN_FALLBACK = _env("BRAIN_FALLBACK", "rules").lower()  # rules | skip

        # loop
        self.TICK_SECONDS = _env("TICK_SECONDS", 15, int)
        self.MARKETS = MARKETS

        # speed: fast = 1-minute candles and quick trades like the video, normal = 5-minute candles
        self.SPEED = _env("SPEED", "fast").lower()
        if self.SPEED == "fast":
            self.TIMEFRAME = "1m"
            self.CANDLES = 360                      # 6 hours of 1-minute candles
            self.MIN_SCORE = _env("FAST_MIN_SCORE", 65, int)
            self.MAX_HOLD_MINUTES = _env("FAST_MAX_HOLD_MINUTES", 30, int)
            self.OI_WINDOW_MIN = 5
            self.STRATEGY = dict(pivot_left=3, pivot_right=3, sweep_lookback=2, min_level_age=5,
                                 sl_buffer_atr=0.2, min_sl_pct=0.08, tp_min_r=1.0, tp_default_r=1.5,
                                 tp_max_r=2.5, profile_bars=180, chart_bars=90)
        else:
            self.TIMEFRAME = "5m"
            self.CANDLES = 300
            self.OI_WINDOW_MIN = 15
            self.STRATEGY = {}
        # TradingView-style trend rating on higher timeframes: off | buy | strong
        self.TREND_RATING = _env("TREND_RATING", "off").lower()
        self.TREND_TFS = [x.strip() for x in _env("TREND_TFS", "15m,1h").split(",") if x.strip()]
        trend = _env("TREND_FILTER_BARS", 0, int)   # 0 = off; e.g. 120 on 1-minute candles = 2 hours
        if trend:
            self.STRATEGY["trend_len"] = trend
        for k, v in (("tp_min_r", "TP_MIN_R"), ("tp_default_r", "TP_DEFAULT_R"), ("tp_max_r", "TP_MAX_R")):
            if _env(v, None, float) is not None:
                self.STRATEGY[k] = _env(v, None, float)
        only = [x.strip().upper() for x in _env("ONLY_MARKETS", "").split(",") if x.strip()]
        if only:
            self.MARKETS = [m for m in self.MARKETS if m[0] in only]
        # fee guard: skip a setup whose target is closer than 2 round trips of fees
        self.STRATEGY["min_tp_pct"] = 2 * 2 * self.FEE_RATE_PCT
        # skip trades whose round-trip fees + slippage would be more than this share of the risk (0 = off)
        self.MAX_COST_R = _env("MAX_COST_R", 0.0, float)
        # order type: market (default) or limit = a resting entry order + a resting take-profit (lower "maker" fee).
        # Limit orders work on the paper venue; on Binance the bot keeps using market orders.
        self.ORDER_TYPE = _env("ORDER_TYPE", "market").lower()
        self.MAKER_FEE_PCT = _env("MAKER_FEE_PCT", 0.02, float)
        self.LIMIT_WAIT_MIN = _env("LIMIT_WAIT_MIN", 3, int)        # cancel the entry if not filled by then
        self.LIMIT_OFFSET_R = _env("LIMIT_OFFSET_R", 0.0, float)    # place the entry this many R better than the signal price
        self.BE_AT_R = _env("BE_AT_R", 0.0, float)    # paper venue: move the stop to entry once the trade is this many R up (0 = off)
        self.STRATEGY["cost_pct"] = self.cost_pct()
        self.STRATEGY["max_cost_r"] = self.MAX_COST_R
        self.DATA_DIR = _env("DATA_DIR", HERE)

    def cost_pct(self):
        """Round-trip costs in % of the position: limit = maker entry + market stop with slippage."""
        if self.ORDER_TYPE == "limit":
            return self.MAKER_FEE_PCT + self.FEE_RATE_PCT + self.SLIPPAGE_PCT
        return 2 * (self.FEE_RATE_PCT + self.SLIPPAGE_PCT)

    @property
    def venue_label(self):
        return {
            "paper": f"paper · {self.DATA_SOURCE} prices",  # noqa
            "binance_demo": "Binance demo",
            "binance_live": "Binance LIVE",
        }.get(self.VENUE, self.VENUE)

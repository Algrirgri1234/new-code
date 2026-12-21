"""Market data and order execution.

paper         - live prices from Hyperliquid (the engine behind pump.fun perps) or
                Binance, fills simulated with fees and slippage. No keys needed.
binance_demo  - real orders on your Binance Futures demo account (ccxt).
binance_live  - real money. Refuses to start unless LIVE_TRADING=true.
"""
import logging
import time

import requests

from models import Candle, Ctx, MarketInfo

log = logging.getLogger("bot")

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}


class RealClock:
    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)


def _interval_hours(v, default):
    try:
        s = str(v).strip().lower()
        return float(s[:-1]) if s.endswith("h") else float(s)
    except Exception:
        return default


def match_markets(universe: dict, cfg) -> dict:
    """Find the video's 11 markets on the venue. universe: name -> {base, dex, maxLeverage, szDecimals}"""
    found = {}
    for key, display, kind, video_lev, aliases in cfg.MARKETS:
        pick = None
        for alias in aliases:
            names = [n for n, info in universe.items() if info["base"] == alias.upper()]
            if names:
                names.sort(key=lambda n: (universe[n]["dex"] != "", n))  # main dex first
                pick = names[0]
                break
        if pick:
            info = universe[pick]
            lev = max(1, min(video_lev, int(info["maxLeverage"]), cfg.MAX_LEVERAGE))
            found[key] = MarketInfo(key, display, kind, pick, lev, int(info["maxLeverage"]),
                                    info.get("dex", ""), info.get("szDecimals"))
    return found


# ---------------------------------------------------------------- market data

class HyperliquidData:
    """Public Hyperliquid info API. Same order book and prices pump.fun perps trade on."""
    source = "hyperliquid"

    def __init__(self, url="https://api.hyperliquid.xyz/info", timeout=10):
        self.url = url
        self.timeout = timeout
        self.s = requests.Session()
        self._dexes = None

    def _post(self, body):
        r = self.s.post(self.url, json=body, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def dexes(self):
        if self._dexes is None:
            out = [""]
            try:
                for d in self._post({"type": "perpDexs"}) or []:
                    if isinstance(d, dict) and d.get("name"):
                        out.append(d["name"])
            except Exception as e:
                log.warning("perpDexs failed (%s); stocks/commodities may be missing", e)
            self._dexes = out
        return self._dexes

    def _meta_ctx(self, dex):
        body = {"type": "metaAndAssetCtxs"}
        if dex:
            body["dex"] = dex
        meta, ctxs = self._post(body)
        for a, c in zip(meta["universe"], ctxs):
            name = a["name"]
            if dex and ":" not in name:
                name = f"{dex}:{name}"
            yield name, a, c

    def universe(self):
        out = {}
        for dex in self.dexes():
            try:
                for name, a, _ in self._meta_ctx(dex):
                    if a.get("isDelisted"):
                        continue
                    out[name] = {"base": name.split(":")[-1].upper(), "dex": dex,
                                 "maxLeverage": int(a.get("maxLeverage", 1)),
                                 "szDecimals": a.get("szDecimals")}
            except Exception as e:
                if dex == "":
                    raise  # main market list unreachable: let the bot retry instead of starting empty
                log.warning("could not load dex %r: %s", dex, e)
        return out

    def contexts(self, markets: dict) -> dict:
        by_name = {}
        for dex in sorted({m.dex for m in markets.values()}):
            try:
                for name, _, c in self._meta_ctx(dex):
                    by_name[name] = c
            except Exception as e:
                log.warning("contexts for dex %r failed: %s", dex, e)
        out = {}
        for key, m in markets.items():
            c = by_name.get(m.symbol)
            if not c:
                continue
            mark = float(c.get("markPx") or c.get("oraclePx") or 0)
            f_h = float(c.get("funding") or 0) * 100          # Hyperliquid funding is hourly
            prev = float(c.get("prevDayPx") or 0)
            out[key] = Ctx(mark=mark, funding_8h_pct=f_h * 8, funding_raw_pct=f_h, funding_interval_h=1,
                           oi_usd=float(c.get("openInterest") or 0) * mark,
                           change_24h_pct=(mark / prev - 1) * 100 if prev else 0.0)
        return out

    def candles(self, m: MarketInfo, interval, n, now_ms):
        step = INTERVAL_MS[interval]
        raw = self._post({"type": "candleSnapshot",
                          "req": {"coin": m.symbol, "interval": interval,
                                  "startTime": now_ms - n * step, "endTime": now_ms}})
        return [Candle(int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]), float(k["v"]))
                for k in raw]


class BinanceData:
    """Public Binance USDT-M futures data (no keys)."""
    source = "binance"

    def __init__(self):
        import ccxt
        self.ex = ccxt.binanceusdm({"enableRateLimit": True})

    def universe(self):
        self.ex.load_markets()
        out = {}
        for sym, mk in self.ex.markets.items():
            if mk.get("swap") and mk.get("linear") and mk.get("settle") == "USDT" and mk.get("active", True):
                lev = ((mk.get("limits") or {}).get("leverage") or {}).get("max") or 50
                out[sym] = {"base": str(mk["base"]).upper(), "dex": "", "maxLeverage": int(lev), "szDecimals": None}
        return out

    def contexts(self, markets: dict) -> dict:
        syms = [m.symbol for m in markets.values()]
        try:
            frs = self.ex.fetch_funding_rates(syms)
        except Exception as e:
            log.warning("funding fetch failed: %s", e)
            frs = {}
        try:
            tks = self.ex.fetch_tickers(syms)
        except Exception as e:
            log.warning("ticker fetch failed: %s", e)
            tks = {}
        out = {}
        for key, m in markets.items():
            fr, tk = frs.get(m.symbol) or {}, tks.get(m.symbol) or {}
            mark = float(fr.get("markPrice") or tk.get("last") or 0)
            if not mark:
                continue
            raw = float(fr.get("fundingRate") or 0) * 100
            ih = _interval_hours(fr.get("interval"), 8.0)
            oi_usd = 0.0
            try:
                oi = self.ex.fetch_open_interest(m.symbol)
                oi_usd = float(oi.get("openInterestValue") or 0) or float(oi.get("openInterestAmount") or 0) * mark
            except Exception:
                pass
            out[key] = Ctx(mark=mark, funding_8h_pct=raw * 8 / ih, funding_raw_pct=raw, funding_interval_h=ih,
                           oi_usd=oi_usd, change_24h_pct=float(tk.get("percentage") or 0))
        return out

    def candles(self, m: MarketInfo, interval, n, now_ms):
        rows = self.ex.fetch_ohlcv(m.symbol, interval, limit=n)
        return [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5] or 0)) for r in rows]


# ---------------------------------------------------------------- venues

class PaperVenue:
    """Simulated fills on live prices. Stops and targets are checked on 1-minute candles."""

    def __init__(self, cfg, data, clock):
        self.cfg = cfg
        self.data = data
        self.clock = clock
        self.name = "paper"
        self.markets = {}

    def now_ms(self):
        return int(self.clock.now() * 1000)

    def load_markets(self):
        self.markets = match_markets(self.data.universe(), self.cfg)
        return self.markets

    def contexts(self, markets):
        return self.data.contexts(markets)

    def candles(self, m, interval="5m", n=300):
        return self.data.candles(m, interval, n, self.now_ms())

    def last_price(self, m):
        cs = self.data.candles(m, "1m", 3, self.now_ms())
        if not cs:
            raise RuntimeError(f"no price for {m.name}")
        return cs[-1].c

    def open_position(self, m, side, notional, lev, sl_pct, tp_pct, limit=None):
        if limit:       # resting entry order: filled later in poll_position, or cancelled when it expires
            now = self.now_ms()
            lim = limit["price"]
            return {"pending": True, "limit": lim, "entry": lim, "qty": notional / lim, "notional": notional,
                    "lev": lev, "sl": limit["sl"], "tp": limit["tp"], "fee_open": 0.0, "opened_ms": now,
                    "expires_ms": now + self.cfg.LIMIT_WAIT_MIN * 60_000, "entry_bar_ms": now - now % 60_000,
                    "last_px": lim}
        px = self.last_price(m)
        slip = self.cfg.SLIPPAGE_PCT / 100
        entry = px * (1 + slip) if side == "long" else px * (1 - slip)
        if side == "long":
            sl, tp = entry * (1 - sl_pct), entry * (1 + tp_pct)
        else:
            sl, tp = entry * (1 + sl_pct), entry * (1 - tp_pct)
        now = self.now_ms()
        return {"entry": entry, "qty": notional / entry, "notional": notional, "lev": lev,
                "sl": sl, "tp": tp, "fee_open": notional * self.cfg.FEE_RATE_PCT / 100,
                "opened_ms": now, "entry_bar_ms": now - now % 60_000, "last_px": px}

    def poll_position(self, pos):
        m = self.markets[pos["market"]]
        cs = self.data.candles(m, "1m", 15, self.now_ms())
        if not cs:
            return None
        pos["last_px"] = cs[-1].c
        long = pos["side"] == "long"
        through = self.cfg.SLIPPAGE_PCT / 100   # a resting order only counts as filled when price trades through it
        if pos.get("pending"):
            lim = pos["limit"]
            for c in cs:
                if c.t < pos["entry_bar_ms"]:
                    continue
                if (long and c.l <= lim * (1 - through)) or (not long and c.h >= lim * (1 + through)):
                    pos.update(pending=False, entry=lim, qty=pos["notional"] / lim, limit_fill=True,
                               fee_open=pos["notional"] * self.cfg.MAKER_FEE_PCT / 100, entry_bar_ms=c.t)
                    return {"filled": True}
            if self.now_ms() >= pos["expires_ms"]:
                return {"cancelled": True}
            return None
        tp_hit = pos["tp"] * ((1 + through) if long else (1 - through)) if pos.get("limit_fill") else pos["tp"]
        be_r = getattr(self.cfg, "BE_AT_R", 0.0)
        sl0 = pos.get("sl0", pos["sl"])                 # the stop before any move to entry
        for c in cs:
            if c.t < pos["entry_bar_ms"]:
                continue
            moved = pos.get("be_t") is not None and c.t > pos["be_t"]
            sl = pos["sl"] if moved else sl0
            if c.t == pos["entry_bar_ms"]:
                # entry minute: we can't know what came before the fill. A market fill checks only the close;
                # a limit fill (price came to us) also takes the stop if the low/high reached it.
                hi, lo = c.c, c.c
                if pos.get("limit_fill"):
                    hi, lo = (c.c, c.l) if long else (c.h, c.c)
            else:
                hi, lo = c.h, c.l
            stop_reason = "stop at entry" if moved else "stop hit"
            if long:
                if lo <= sl:
                    return self._exit(pos, sl, stop_reason)
                if hi >= tp_hit:
                    return self._exit(pos, pos["tp"], "take profit")
            else:
                if hi >= sl:
                    return self._exit(pos, sl, stop_reason)
                if lo <= tp_hit:
                    return self._exit(pos, pos["tp"], "take profit")
            if be_r and pos.get("be_t") is None:      # move the stop to entry (+ costs) from the next candle on
                rp = abs(pos["entry"] - sl0)
                if (long and hi >= pos["entry"] + be_r * rp) or (not long and lo <= pos["entry"] - be_r * rp):
                    buf = self.cfg.cost_pct() / 100
                    pos["sl0"] = sl0
                    pos["sl"] = pos["entry"] * (1 + buf) if long else pos["entry"] * (1 - buf)
                    pos["be_t"] = c.t
        return None

    def close_position(self, pos, reason):
        return self._exit(pos, self.last_price(self.markets[pos["market"]]), reason)

    def _exit(self, pos, px, reason):
        slip = self.cfg.SLIPPAGE_PCT / 100
        long = pos["side"] == "long"
        maker = pos.get("limit_fill") and reason == "take profit"     # resting take-profit order
        exit_px = px if maker else (px * (1 - slip) if long else px * (1 + slip))
        gross = (exit_px - pos["entry"]) * pos["qty"] * (1 if long else -1)
        fee_close = exit_px * pos["qty"] * (self.cfg.MAKER_FEE_PCT if maker else self.cfg.FEE_RATE_PCT) / 100
        margin = pos["notional"] / pos["lev"]
        pnl = max(gross - pos["fee_open"] - fee_close, -margin)   # isolated margin: can't lose more than the margin
        return {"exit": exit_px, "pnl": pnl, "reason": reason, "fees": pos["fee_open"] + fee_close}


class BinanceVenue:
    """Binance USDT-M futures through ccxt. Demo by default; live only with LIVE_TRADING=true."""

    def __init__(self, cfg, clock, live=False):
        import ccxt
        self.cfg = cfg
        self.clock = clock
        self.live = live
        self.name = "binance_live" if live else "binance_demo"
        self.data = BinanceData()
        self.ex = ccxt.binanceusdm({
            "apiKey": cfg.BINANCE_API_KEY, "secret": cfg.BINANCE_API_SECRET,
            "enableRateLimit": True, "options": {"adjustForTimeDifference": True},
        })
        if not live:
            self.ex.enable_demo_trading(True)
        self.markets = {}

    def load_markets(self):
        uni = self.data.universe()
        self.ex.load_markets()
        uni = {s: i for s, i in uni.items() if s in self.ex.markets}
        self.markets = match_markets(uni, self.cfg)
        return self.markets

    def open_positions_on_exchange(self):
        """Symbols that already have a position (so we don't trade over them)."""
        syms = [m.symbol for m in self.markets.values()]
        out = []
        try:
            for p in self.ex.fetch_positions(syms):
                if abs(float(p.get("contracts") or 0)) > 0:
                    out.append(p.get("symbol"))
        except Exception as e:
            log.warning("could not read positions: %s", e)
        return out

    def contexts(self, markets):
        return self.data.contexts(markets)

    def candles(self, m, interval="5m", n=300):
        return self.data.candles(m, interval, n, int(self.clock.now() * 1000))

    def last_price(self, m):
        return float(self.ex.fetch_ticker(m.symbol)["last"])

    def _prepare(self, sym, lev):
        try:
            self.ex.set_margin_mode("isolated", sym)
        except Exception as e:
            if "No need to change" not in str(e):
                log.info("margin mode note for %s: %s", sym, e)
        for L in sorted({lev, 50, 40, 30, 25, 20, 15, 10, 5, 3, 2, 1}, reverse=True):
            if L > lev:
                continue
            try:
                self.ex.set_leverage(L, sym)
                return L
            except Exception:
                continue
        raise RuntimeError(f"could not set leverage on {sym}")

    def open_position(self, m, side, notional, lev, sl_pct, tp_pct, limit=None):
        sym = m.symbol
        lev = self._prepare(sym, lev)
        px = self.last_price(m)
        qty = float(self.ex.amount_to_precision(sym, notional / px))
        if qty <= 0:
            raise RuntimeError("position size rounds to zero")
        order = self.ex.create_order(sym, "market", "buy" if side == "long" else "sell", qty)
        entry = float(order.get("average") or 0) or px
        if side == "long":
            sl, tp = entry * (1 - sl_pct), entry * (1 + tp_pct)
        else:
            sl, tp = entry * (1 + sl_pct), entry * (1 - tp_pct)
        sl = float(self.ex.price_to_precision(sym, sl))
        tp = float(self.ex.price_to_precision(sym, tp))
        close_side = "sell" if side == "long" else "buy"
        try:
            self.ex.create_order(sym, "market", close_side, qty, None,
                                 {"stopLossPrice": sl, "reduceOnly": True, "workingType": "MARK_PRICE"})
        except Exception as e:
            # never leave a position without a stop
            try:
                self.ex.create_order(sym, "market", close_side, qty, None, {"reduceOnly": True})
            except Exception as e2:
                raise RuntimeError(f"STOP FAILED AND CLOSE FAILED on {sym}: {e} / {e2} - close it by hand now")
            raise RuntimeError(f"stop-loss order was rejected, so the position was closed right away: {e}")
        tp_ok = True
        try:
            self.ex.create_order(sym, "market", close_side, qty, None,
                                 {"takeProfitPrice": tp, "reduceOnly": True, "workingType": "MARK_PRICE"})
        except Exception as e:
            tp_ok = False  # the bot will watch the target itself
            log.warning("take-profit order rejected on %s (%s); the bot will close at target itself", sym, e)
        now = int(self.clock.now() * 1000)
        return {"entry": entry, "qty": qty, "notional": qty * entry, "lev": lev, "sl": sl, "tp": tp,
                "fee_open": qty * entry * self.cfg.FEE_RATE_PCT / 100, "opened_ms": now,
                "entry_bar_ms": now - now % 60_000, "last_px": px, "tp_ok": tp_ok}

    def _open_amount(self, sym):
        amt, mark = 0.0, None
        for p in self.ex.fetch_positions([sym]):
            if p.get("symbol") == sym:
                amt += abs(float(p.get("contracts") or 0))
                mark = p.get("markPrice") or mark
        return amt, (float(mark) if mark else None)

    def poll_position(self, pos):
        sym = self.markets[pos["market"]].symbol
        amt, mark = self._open_amount(sym)
        if mark:
            pos["last_px"] = mark
        if amt > 0:
            if not pos.get("tp_ok", True) and mark:
                hit = mark >= pos["tp"] if pos["side"] == "long" else mark <= pos["tp"]
                if hit:
                    return self.close_position(pos, "take profit")
            return None
        return self._settle(pos, None)

    def close_position(self, pos, reason):
        sym = self.markets[pos["market"]].symbol
        amt, _ = self._open_amount(sym)
        if amt > 0:
            close_side = "sell" if pos["side"] == "long" else "buy"
            self.ex.create_order(sym, "market", close_side, amt, None, {"reduceOnly": True})
        return self._settle(pos, reason)

    def _cancel_all(self, sym):
        for params in ({"trigger": True}, {}):
            try:
                self.ex.cancel_all_orders(sym, params)
            except Exception:
                pass

    def _settle(self, pos, reason):
        sym = self.markets[pos["market"]].symbol
        self._cancel_all(sym)
        close_side = "sell" if pos["side"] == "long" else "buy"
        realized = fees = qty_x = val_x = 0.0
        try:
            trades = self.ex.fetch_my_trades(sym, since=pos["opened_ms"] - 2000)
        except Exception as e:
            log.warning("could not read fills for %s: %s", sym, e)
            trades = []
        for t in trades:
            info = t.get("info") or {}
            realized += float(info.get("realizedPnl") or 0)
            fee = t.get("fee") or {}
            if (fee.get("currency") or "USDT") in ("USDT", "USDC"):
                fees += float(fee.get("cost") or 0)
            if t.get("side") == close_side:
                qty_x += float(t.get("amount") or 0)
                val_x += float(t.get("amount") or 0) * float(t.get("price") or 0)
        exit_px = val_x / qty_x if qty_x else pos.get("last_px", pos["entry"])
        if not trades:  # fall back to an estimate
            long = pos["side"] == "long"
            realized = (exit_px - pos["entry"]) * pos["qty"] * (1 if long else -1)
            fees = pos["fee_open"] * 2
        if reason is None:
            reason = "take profit" if abs(exit_px - pos["tp"]) < abs(exit_px - pos["sl"]) else "stop hit"
        return {"exit": exit_px, "pnl": realized - fees, "reason": reason, "fees": fees}


def make_venue(cfg, clock):
    if cfg.VENUE == "paper":
        data = BinanceData() if cfg.DATA_SOURCE == "binance" else HyperliquidData()
        return PaperVenue(cfg, data, clock)
    if cfg.VENUE in ("binance_demo", "binance_live"):
        if not (cfg.BINANCE_API_KEY and cfg.BINANCE_API_SECRET):
            raise SystemExit("BINANCE_API_KEY / BINANCE_API_SECRET are empty in .env")
        live = cfg.VENUE == "binance_live"
        if live and not cfg.LIVE_TRADING:
            raise SystemExit("VENUE=binance_live needs LIVE_TRADING=true in .env (real money).")
        return BinanceVenue(cfg, clock, live=live)
    raise SystemExit(f"Unknown VENUE '{cfg.VENUE}'. Use paper, binance_demo or binance_live.")

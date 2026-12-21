"""Perps desk bot - the method from the video, run on paper or a demo account.

Run:  python3 bot.py
"""
import csv
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8
    ZoneInfo = None


def get_tz(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=3))  # Riyadh has no daylight saving

import card
import ratings
import strategy
from card import fmt_pnl, fmt_px
from config import Config
from notify import Notifier
from state import State
from venues import INTERVAL_MS, RealClock, make_venue

log = logging.getLogger("bot")


def setup_logging(data_dir):
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(os.path.join(data_dir, "bot.log"), maxBytes=2_000_000, backupCount=3)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


class Bot:
    def __init__(self, cfg, venue, notifier, clock, brain=None):
        self.cfg = cfg
        self.venue = venue
        self.notifier = notifier
        self.clock = clock
        self.brain = brain
        self.tz = get_tz(cfg.TIMEZONE)
        os.makedirs(os.path.join(cfg.DATA_DIR, "cards"), exist_ok=True)
        self.state = State(os.path.join(cfg.DATA_DIR, "state.json"), cfg.START_BALANCE)
        self.markets, self.ctxs, self.candles = {}, {}, {}
        self.oi_hist = {}
        self.last_scan = []
        self.last_bucket = None
        self.last_status = 0.0
        self.was_in_session = None
        self.last_error_alert = 0.0
        self.brain_failed_alerted = False
        self.who = "Claude" if brain else "Bot"
        self.tf_ms = INTERVAL_MS[cfg.TIMEFRAME]
        self.ratings = {}          # market -> {timeframe: rating}
        self.last_ratings = 0.0

    # ------------------------------------------------------------ time
    def local(self, ts=None):
        return datetime.fromtimestamp(self.clock.now() if ts is None else ts, self.tz)

    def hhmm(self, ts=None):
        return self.local(ts).strftime("%H:%M")

    def in_session(self, ts=None):
        if self.cfg.ALWAYS_ON:
            return True
        t = self.local(ts).time()
        s = datetime.strptime(self.cfg.SESSION_START, "%H:%M").time()
        e = datetime.strptime(self.cfg.SESSION_END, "%H:%M").time()
        return (s <= t < e) if s < e else (t >= s or t < e)

    # ------------------------------------------------------------ main loop
    def start(self, max_steps=None):
        self.markets = self.venue.load_markets()
        if not self.markets:
            raise SystemExit("None of the 11 markets were found on this venue.")
        missing = [m[0] for m in self.cfg.MARKETS if m[0] not in self.markets]
        if hasattr(self.venue, "open_positions_on_exchange"):
            busy = self.venue.open_positions_on_exchange()
            if busy and not self.state.s["position"]:
                self.notifier.text(f"⚠️ positions already open on the account: {', '.join(busy)}. "
                                   f"The bot won't touch them, but close them before testing.")
        self.use_limit = self.cfg.ORDER_TYPE == "limit" and self.venue.name == "paper"
        if self.cfg.ORDER_TYPE == "limit" and not self.use_limit:
            self.notifier.text("ℹ️ limit orders work on the paper venue only for now - using market orders here.")
        kinds = sorted({m.kind for m in self.markets.values()})
        max_lev = max(m.leverage for m in self.markets.values())
        decider = f"Claude ({self.cfg.CLAUDE_MODEL})" if self.brain else "rules"
        sess = "24/7" if self.cfg.ALWAYS_ON else f"{self.cfg.SESSION_START} → {self.cfg.SESSION_END}"
        self.notifier.text(
            f"perps desk · decisions: {decider}\n"
            f"› connect  {self.cfg.venue_label} ✓\n"
            f"› load  {len(self.markets)} markets · {' · '.join(kinds)} ✓"
            + (f"\n   (not on this venue: {', '.join(missing)})" if missing else "") + "\n"
            f"› read  funding · OI · entry & stop clusters ✓\n"
            f"› risk  max {max_lev}× · stop on every trade · mode {self.cfg.RISK_MODE} ✓\n"
            f"› speed  {self.cfg.SPEED} · {self.cfg.TIMEFRAME} candles · max hold {self.cfg.MAX_HOLD_MINUTES} min ✓\n"
            f"› trend  {('rating ' + self.cfg.TREND_RATING + ' on ' + '/'.join(self.cfg.TREND_TFS)) if self.cfg.TREND_RATING != 'off' else 'off'} ✓\n"
            f"› orders  {'limit (lower fee) · wait ' + str(self.cfg.LIMIT_WAIT_MIN) + ' min' if self.use_limit else 'market'}"
            f" · risk {self.cfg.RISK_PER_TRADE_PCT:g}%/trade"
            + (f" · night stop -{self.cfg.SESSION_STOP_PCT:g}%" if self.cfg.SESSION_STOP_PCT else "") + " ✓\n"
            f"session {sess} · bankroll ${self.state.s['bankroll']:,.2f}"
        )
        steps = 0
        while max_steps is None or steps < max_steps:
            try:
                self.step()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                self.on_error(e)
            steps += 1
            self.clock.sleep(self.cfg.TICK_SECONDS)

    def step(self):
        now = self.clock.now()
        if self.notifier.maintain(now) and self.last_scan:
            self.send_status(now)   # Telegram just got connected: show where things stand
        insess = self.in_session(now)
        if self.state.s["position"]:
            self.manage(now, insess)
        if self.was_in_session is not None and insess != self.was_in_session:
            self.on_session_start(now) if insess else self.on_session_end(now)
        if self.was_in_session is None and insess and not self.state.s.get("session"):
            self.on_session_start(now)
        self.was_in_session = insess

        bucket = int((now * 1000 - 5000) // self.tf_ms)   # 5 s after each candle closes
        if bucket != self.last_bucket:
            self.last_bucket = bucket
            self.scan(now)
        if insess and self.last_scan and now - self.last_status >= self.cfg.STATUS_MINUTES * 60:
            if self.last_status:
                self.send_status(now)
            self.last_status = now

    def on_error(self, e):
        log.exception("step failed: %s", e)
        now = self.clock.now()
        if now - self.last_error_alert > 600:
            self.last_error_alert = now
            self.notifier.text(f"⚠️ error: {type(e).__name__}: {str(e)[:300]}")

    # ------------------------------------------------------------ scanning
    def oi_change(self, key, now, minutes=None):
        minutes = minutes or self.cfg.OI_WINDOW_MIN
        h = self.oi_hist.get(key) or []
        if len(h) < 2:
            return None
        target = now - minutes * 60
        old = [x for x in h if x[0] <= target + 90]
        if not old or now - old[-1][0] < minutes * 60 * 0.6 or not old[-1][1]:
            return None
        return (h[-1][1] - old[-1][1]) / old[-1][1] * 100

    def refresh_ratings(self, now):
        """TradingView-style trend ratings on the higher timeframes, every 5 minutes."""
        if self.ratings and now - self.last_ratings < 300:
            return
        self.last_ratings = now
        now_ms = int(now * 1000)
        for k, m in self.markets.items():
            got = {}
            for tf in self.cfg.TREND_TFS:
                try:
                    step = INTERVAL_MS[tf]
                    cs = [c for c in self.venue.candles(m, tf, 300) if c.t + step <= now_ms]
                    got[tf] = ratings.rating(cs)
                except Exception as e:
                    log.warning("trend rating %s %s failed: %s", k, tf, e)
            if got:
                self.ratings[k] = got

    def trend_text(self, key):
        r = self.ratings.get(key) or {}
        return " · ".join(f"{tf} {x['label']}" for tf, x in r.items())

    def scan(self, now):
        now_ms = int(now * 1000)
        self.refresh_ratings(now)
        try:
            self.ctxs = self.venue.contexts(self.markets)
        except Exception as e:
            log.warning("contexts failed: %s", e)
            self.ctxs = {}
        for k, c in self.ctxs.items():
            h = self.oi_hist.setdefault(k, [])
            h.append((now, c.oi_usd))
            self.oi_hist[k] = [x for x in h if x[0] >= now - 3 * 3600]

        sigs = []
        for k, m in self.markets.items():
            try:
                cs = self.venue.candles(m, self.cfg.TIMEFRAME, self.cfg.CANDLES)
            except Exception as e:
                log.warning("candles %s failed: %s", k, e)
                continue
            cs = [c for c in cs if c.t + self.tf_ms <= now_ms]   # closed candles only
            if len(cs) < 60:
                continue
            self.candles[k] = cs
            sigs.append(strategy.analyze(m, cs, self.ctxs.get(k), self.oi_change(k, now), self.cfg.STRATEGY))
        self.state.s["signals_read"] += len(sigs) * 3
        self.last_scan = sigs
        self.state.save()

        s = self.state.s
        if s["position"] or s["halted"] or not self.in_session(now) or self.session_stopped(now):
            return
        cands = sorted([x for x in sigs if x.side and x.score >= self.cfg.MIN_SCORE
                        and ratings.trend_ok(x.side, self.ratings.get(x.market), self.cfg.TREND_RATING)],
                       key=lambda x: x.score, reverse=True)
        for x in cands:
            x.details["trend"] = self.trend_text(x.market)
        if not cands:
            return
        pick = self.ask_brain(cands[:3], now) if self.brain else cands[0]
        if pick:
            self.open_trade(pick, now)

    def ask_brain(self, cands, now):
        s = self.state.s
        account = {"bankroll": round(s["bankroll"], 2), "start": s["start_balance"], "trades": s["trades"],
                   "wins": s["wins"], "losses": s["losses"], "risk_mode": self.cfg.RISK_MODE}
        try:
            d = self.brain.decide(cands, self.ctxs, account, self.candles, self.local(now).strftime("%Y-%m-%d %H:%M"))
        except Exception as e:
            log.warning("Claude call failed: %s", e)
            if not self.brain_failed_alerted:
                self.brain_failed_alerted = True
                self.notifier.text(f"⚠️ Claude API call failed ({str(e)[:150]}). "
                                   f"Falling back to: {self.cfg.BRAIN_FALLBACK}.")
            return cands[0] if self.cfg.BRAIN_FALLBACK == "rules" else None
        if str(d.get("decision", "")).lower() != "trade":
            log.info("Claude skipped: %s", d.get("reason"))
            return None
        pick = next((c for c in cands if c.market == d.get("market") and c.side == d.get("side")), None)
        if not pick:
            log.info("Claude picked something not on the list: %s", d)
            return None
        try:
            sl, tp, px = float(d.get("sl")), float(d.get("tp")), pick.price
            ok = (sl < px < tp) if pick.side == "long" else (tp < px < sl)
            sl_frac = abs(px - sl) / px
            ok = ok and 0.0015 <= sl_frac <= 0.05 and abs(tp - px) >= 0.8 * abs(px - sl)
            if ok:
                pick.sl, pick.tp = sl, tp
                m = self.markets[pick.market]
                pick.leverage = max(1, min(m.leverage, int(0.6 / sl_frac)))
        except (TypeError, ValueError):
            pass
        pick.reason += f" · Claude: {str(d.get('reason', ''))[:120]}"
        return pick

    # ------------------------------------------------------------ trading
    def open_trade(self, sig, now):
        m = self.markets[sig.market]
        s = self.state.s
        bank = s["bankroll"]
        lev = sig.leverage
        limit = None
        if getattr(self, "use_limit", False):
            off = self.cfg.LIMIT_OFFSET_R * abs(sig.price - sig.sl)
            lp = sig.price - off if sig.side == "long" else sig.price + off
            limit = {"price": lp, "sl": sig.sl, "tp": sig.tp}
        ref = limit["price"] if limit else sig.price
        sl_pct = abs(ref - sig.sl) / ref
        tp_pct = abs(sig.tp - ref) / ref
        if self.cfg.RISK_MODE == "safe":
            lev = max(1, min(lev, self.cfg.SAFE_MAX_LEVERAGE))
            notional = min(bank * self.cfg.RISK_PER_TRADE_PCT / 100 / sl_pct, bank * lev)
        else:
            notional = bank * self.cfg.MARGIN_FRACTION * lev
        if notional < 10:
            log.info("position too small (%.2f), skipping", notional)
            return
        try:
            fill = self.venue.open_position(m, sig.side, notional, lev, sl_pct, tp_pct, limit=limit)
        except Exception as e:
            log.exception("open failed")
            self.notifier.text(f"⚠️ could not open {m.name} {sig.side}: {str(e)[:300]}")
            return
        pos = dict(market=m.name, symbol=m.symbol, side=sig.side, score=sig.score, reason=sig.reason,
                   opened_ts=now, **fill)
        pos["margin"] = pos["notional"] / pos["lev"]
        s["position"] = pos
        if pos.get("pending"):
            self.event(now, "LIMIT", m.name, f"{sig.side.upper()} order at {fmt_px(pos['limit'])}", MUTEDC)
            log.info("limit %s %s at %s, waiting up to %s min", m.name, sig.side, pos["limit"], self.cfg.LIMIT_WAIT_MIN)
            self.state.save()
            return
        self.announce_open(pos, now)

    def announce_open(self, pos, now):
        name, side = pos["market"], pos["side"]
        self.event(now, "OPEN", name, f"{side.upper()} {pos['lev']}× · stop set", MUTEDC)
        self.state.save()
        caption = (f"OPEN {name} {side.upper()} {pos['lev']}× · stop set"
                   + (" · limit fill" if pos.get("limit_fill") else "") + "\n"
                   f"entry {fmt_px(pos['entry'])} · SL {fmt_px(pos['sl'])} · TP {fmt_px(pos['tp'])}\n"
                   f"size {fmt_px(pos['notional'])} · margin {fmt_px(pos['margin'])}\n"
                   f"score {pos['score']}% · {pos['reason']}"
                   + (f"\ntrend {self.trend_text(name)}" if self.ratings.get(name) else ""))
        self.send_card(now, caption, focus=name)

    def manage(self, now, insess):
        pos = self.state.s["position"]
        ex = self.venue.poll_position(pos)
        if ex and ex.get("filled"):
            pos["opened_ts"] = now                  # the hold timer starts at the fill
            self.announce_open(pos, now)
            return
        if ex and ex.get("cancelled") or (pos.get("pending") and self.cfg.CLOSE_AT_SESSION_END and not insess):
            self.state.s["position"] = None
            self.event(now, "MISS", pos["market"], "limit not filled · cancelled", MUTEDC)
            log.info("limit %s not filled, cancelled", pos["market"])
            self.state.save()
            return
        if pos.get("pending"):
            self.state.save()
            return
        if pos.get("be_t") is not None and not pos.get("be_told"):
            pos["be_told"] = True
            self.event(now, "MOVE", pos["market"], "stop moved to entry", MUTEDC)
            self.notifier.text(f"🔒 {pos['market']} {pos['side'].upper()}: stop moved to entry ({fmt_px(pos['sl'])}) - this trade can't lose much now.")
        if ex is None:
            held_min = (now - pos["opened_ts"]) / 60
            if held_min >= self.cfg.MAX_HOLD_MINUTES:
                ex = self.venue.close_position(pos, "time stop")
            elif self.cfg.CLOSE_AT_SESSION_END and not insess:
                ex = self.venue.close_position(pos, "session end")
        if ex:
            self.finalize(pos, ex, now)
        else:
            self.state.save()

    def finalize(self, pos, ex, now):
        s = self.state.s
        pnl = float(ex["pnl"])
        s["bankroll"] += pnl
        s["trades"] += 1
        s["fees_paid"] += float(ex.get("fees", 0))
        win = pnl > 0
        s["wins" if win else "losses"] += 1
        if s.get("session"):
            s["session"]["trades"] += 1
            s["session"]["wins" if win else "losses"] += 1
        s["equity"] = (s["equity"] + [[now, s["bankroll"]]])[-500:]
        s["position"] = None
        s["last_trade"] = dict(pos, exit=ex["exit"], pnl=pnl, exit_reason=ex["reason"], closed_ts=now)
        self.event(now, "CLOSE", pos["market"], f"{fmt_pnl(pnl)} · {ex['reason']}", GREENC if win else REDC, pnl)
        self.write_csv(pos, ex, now)
        halt_line = ""
        if not s["halted"] and s["bankroll"] <= s["start_balance"] * self.cfg.HALT_AT_PCT / 100:
            s["halted"] = True
            halt_line = (f"\n⛔ bankroll fell to {self.cfg.HALT_AT_PCT:.0f}% of the start. "
                         f"No new trades until you reset (delete state.json).")
        self.state.save()
        mult = s["bankroll"] / s["start_balance"]
        caption = (f"Closed {pos['market']} {pos['side'].upper()} · {fmt_pnl(pnl)}\n"
                   f"{self.who} · {pos['lev']}× · {ex['reason']} · {self.cfg.venue_label}\n"
                   f"${s['bankroll']:,.2f} · {mult:.2f}× · {s['wins']}W {s['losses']}L" + halt_line)
        self.send_card(now, caption, focus=pos["market"], closed=s["last_trade"])

    def write_csv(self, pos, ex, now):
        path = os.path.join(self.cfg.DATA_DIR, "trades.csv")
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["closed_at", "market", "side", "leverage", "entry", "exit", "sl", "tp", "size_usd",
                            "pnl", "fees", "reason", "score", "bankroll_after"])
            w.writerow([self.local(now).strftime("%Y-%m-%d %H:%M"), pos["market"], pos["side"], pos["lev"],
                        round(pos["entry"], 8), round(ex["exit"], 8), round(pos["sl"], 8), round(pos["tp"], 8),
                        round(pos["notional"], 2), round(ex["pnl"], 2), round(ex.get("fees", 0), 2), ex["reason"],
                        pos["score"], round(self.state.s["bankroll"], 2)])

    def event(self, now, action, market, text, color, pnl=None):
        ev = {"ts": now, "time": self.hhmm(now), "action": action, "market": market, "text": text,
              "color": color, "pnl": pnl}
        self.state.s["events"] = ([ev] + self.state.s["events"])[:50]

    # ------------------------------------------------------------ sessions
    def session_stopped(self, now):
        """True once this session has lost SESSION_STOP_PCT: no new trades until the next session."""
        pct = self.cfg.SESSION_STOP_PCT
        ss = self.state.s.get("session")
        if not pct or not ss:
            return False
        if self.cfg.ALWAYS_ON and now - ss.get("start_ts", now) >= 86400:
            self.on_session_start(now)            # always-on: a fresh 24 h window
            return False
        if self.state.s["bankroll"] > ss["start_bankroll"] * (1 - pct / 100):
            return False
        if not ss.get("stopped"):
            ss["stopped"] = True
            self.state.save()
            self.notifier.text(f"🛑 session loss limit: down {pct:g}% since {self.hhmm(ss['start_ts'])} "
                               f"(${ss['start_bankroll']:,.2f} → ${self.state.s['bankroll']:,.2f}). "
                               f"No new trades until the next session.")
        return True

    def on_session_start(self, now):
        s = self.state.s
        s["session"] = {"start_ts": now, "start_bankroll": s["bankroll"], "trades": 0, "wins": 0, "losses": 0}
        self.state.save()
        self.notifier.text(f"🌙 session started {self.hhmm(now)} · bankroll ${s['bankroll']:,.2f} · "
                           f"scanning {len(self.markets)} markets")

    def on_session_end(self, now):
        s = self.state.s
        ss = s.get("session") or {"start_bankroll": s["bankroll"], "trades": 0, "wins": 0, "losses": 0}
        diff = s["bankroll"] - ss["start_bankroll"]
        self.notifier.text(
            f"☀️ session over {self.hhmm(now)}\n"
            f"${ss['start_bankroll']:,.2f} → ${s['bankroll']:,.2f} ({fmt_pnl(diff)})\n"
            f"{ss['trades']} trades · {ss['wins']}W {ss['losses']}L · fees paid so far ${s['fees_paid']:,.2f}")
        s["session"] = None
        self.state.save()

    # ------------------------------------------------------------ cards
    def send_status(self, now):
        s = self.state.s
        pos = s["position"]
        top = sorted(self.last_scan, key=lambda x: x.score, reverse=True)[:3]
        lines = [f"⏱ {self.hhmm(now)} · ${s['bankroll']:,.2f} · {s['bankroll'] / s['start_balance']:.2f}× · "
                 f"{s['trades']} trades · {s['wins']}W {s['losses']}L"]
        if pos:
            lines.append(f"open: {pos['market']} {pos['side'].upper()} {pos['lev']}× from {fmt_px(pos['entry'])}")
        lines.append("scan: " + " · ".join(f"{x.market} {x.score}%" for x in top))
        self.send_card(now, "\n".join(lines), focus=pos["market"] if pos else (top[0].market if top else None))

    def send_card(self, now, caption, focus=None, closed=None):
        if not self.cfg.SEND_CARDS:
            self.notifier.text(caption)
            return
        try:
            path = os.path.join(self.cfg.DATA_DIR, "cards", "last.png")
            card.render(path, self.build_view(now, focus, closed))
            self.notifier.photo(path, caption)
        except Exception as e:
            log.exception("card render failed: %s", e)
            self.notifier.text(caption)

    def build_view(self, now, focus, closed):
        s = self.state.s
        pos = s["position"]
        value = s["bankroll"]
        upnl = None
        if pos and pos.get("last_px"):
            sign = 1 if pos["side"] == "long" else -1
            upnl = (pos["last_px"] - pos["entry"]) * pos["qty"] * sign - pos["fee_open"]
            value += upnl
        last_pnl = (s["events"][0]["pnl"] if s["events"] and s["events"][0]["pnl"] is not None else
                    next((e["pnl"] for e in s["events"] if e["pnl"] is not None), None))
        eq = [[0, s["start_balance"]]] + s["equity"] + [[now, value]]
        tickers = []
        for k, m in self.markets.items():
            c = self.ctxs.get(k)
            if c:
                tickers.append((k, m.leverage, c.change_24h_pct))
        sig_by = {x.market: x for x in self.last_scan}
        items = sorted(((x.market, x.score) for x in self.last_scan), key=lambda t: -t[1])
        if focus and focus in sig_by:
            items = [(focus, sig_by[focus].score)] + [i for i in items if i[0] != focus]
            items = items[:7]
            mid = len(items) // 2
            items[0], items[mid] = items[mid], items[0]

        mk = None
        if focus and focus in self.markets and focus in self.candles:
            m = self.markets[focus]
            sig = sig_by.get(focus)
            cs = self.candles[focus][-self.cfg.STRATEGY.get("chart_bars", 72):]
            c = self.ctxs.get(focus)
            price = (pos or {}).get("last_px") if pos and pos["market"] == focus else None
            price = price or (c.mark if c else cs[-1].c)
            mk = dict(name=m.name, display=m.display, symbol=m.symbol, lev=m.leverage, price=price,
                      change_pct=c.change_24h_pct if c else 0.0, funding_raw_pct=c.funding_raw_pct if c else 0.0,
                      oi_usd=c.oi_usd if c else 0.0, mark=c.mark if c else price, candles=cs,
                      entry_clusters=sig.entry_clusters if sig else [], stop_clusters=sig.stop_clusters if sig else [],
                      pivots=sig.pivots if sig else [], side=None, pnl=None, trend=self.trend_text(focus))
            t0 = cs[0].t

            def idx(ms):
                return max(0, min(len(cs) - 1, int((ms - t0) // self.tf_ms)))

            trade = pos if pos and pos["market"] == focus else (closed if closed and closed["market"] == focus else None)
            if trade:
                mk.update(lev=trade["lev"], entry_px=trade["entry"], sl=trade["sl"], tp=trade["tp"],
                          entry_index=idx(trade["opened_ms"]))
                if trade is pos:
                    mk.update(side=pos["side"], pnl=upnl)
                else:
                    mk.update(closed_side=trade["side"], pnl=trade["pnl"], exit_px=trade["exit"],
                              exit_index=idx(int(trade["closed_ts"] * 1000)), exit_reason=trade["exit_reason"],
                              status=f"closed {trade['side']} {trade['lev']}× · {trade['exit_reason']}")
            elif sig:
                mk["status"] = f"watching · score {sig.score}%"
        log_rows = []
        for e in s["events"][:3]:
            log_rows.append((e["time"], e["action"], e["market"], e["text"], e.get("color", MUTEDC)))
        decider = f"{self.cfg.CLAUDE_MODEL}" if self.brain else "rules"
        return dict(
            title="perps desk", subtitle=f"{self.cfg.venue_label} · decisions: {decider}",
            live=self.in_session(now) or self.cfg.ALWAYS_ON, who=self.who, n_markets=len(self.markets),
            tickers=tickers,
            account=dict(value=value, start=s["start_balance"], trades=s["trades"],
                         mult=value / s["start_balance"], wins=s["wins"], losses=s["losses"], last_pnl=last_pnl,
                         time=self.hhmm(now), equity=eq),
            market=mk,
            scan=dict(items=items, selected=focus, signals_read=s["signals_read"]),
            log=log_rows,
        )


GREENC, REDC, MUTEDC = card.GREEN, card.RED, card.MUTED


def main():
    cfg = Config()
    os.makedirs(cfg.DATA_DIR, exist_ok=True)
    setup_logging(cfg.DATA_DIR)
    clock = RealClock()
    venue = make_venue(cfg, clock)
    brain = None
    if cfg.USE_CLAUDE:
        from brain import Brain
        brain = Brain(cfg)
    bot = Bot(cfg, venue, Notifier(cfg), clock, brain)
    log.info("starting · venue=%s · mode=%s · claude=%s", cfg.VENUE, cfg.RISK_MODE, bool(brain))
    while True:
        try:
            bot.start()
        except SystemExit:
            raise
        except KeyboardInterrupt:
            log.info("stopped by user")
            return
        except Exception as e:  # e.g. the network was down at start-up
            log.exception("start-up failed: %s", e)
            time.sleep(30)


if __name__ == "__main__":
    main()

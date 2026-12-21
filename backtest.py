"""Replays the strategy on real recent candles and prints what it would have done.

    ./venv/bin/python backtest.py            # last 24 hours, current speed (fast by default)
    ./venv/bin/python backtest.py 48         # last 48 hours

Same rules as the live bot: one position at a time across the 11 markets, the video's
leverage, a stop and a target on every trade, the max-hold limit, fees and slippage.
Funding and open-interest history aren't available for the past, so they count as neutral.
"""
import bisect
import os
import sys
import time

import ratings
import strategy
from config import Config
from venues import INTERVAL_MS, BinanceData, HyperliquidData, match_markets


def fetch(data, markets, tf, bars, end_ms):
    step = INTERVAL_MS[tf]
    out = {}
    for k, m in markets.items():
        try:
            cs = data.candles(m, tf, bars, end_ms)
        except Exception as e:
            print(f"  {k}: no data ({type(e).__name__})")
            continue
        cs = [c for c in cs if c.t + step <= end_ms]
        if len(cs) > 100:
            out[k] = cs
    return out


def could_sweep(cs, p):
    """Cheap pre-check: a sweep needs the last candles to break the recent low or high."""
    k, age = p["sweep_lookback"], p["min_level_age"]
    if len(cs) < k + age + 5:
        return False
    win, prev = cs[-k:], cs[-k - age:-k]
    return min(c.l for c in win) < min(c.l for c in prev) or max(c.h for c in win) > max(c.h for c in prev)


def load(hours, cfg, data=None, end_ms=None, with_trend=True):
    data = data or (BinanceData() if cfg.DATA_SOURCE == "binance" else HyperliquidData())
    step = INTERVAL_MS[cfg.TIMEFRAME]
    end_ms = end_ms or int(time.time() * 1000) // step * step
    markets = match_markets(data.universe(), cfg)
    span = int(hours * 3_600_000 // step)
    series = fetch(data, markets, cfg.TIMEFRAME, cfg.CANDLES + span + 5, end_ms)
    htf = {}
    if with_trend:
        for tf in cfg.TREND_TFS:
            htf[tf] = fetch(data, markets, tf, int(hours * 3_600_000 // INTERVAL_MS[tf]) + 305, end_ms)
    return markets, series, end_ms, htf


_RATING_CACHE = {}
_G = {}


def _scan_market(k):
    m, cs, warm, p, sp = _G["markets"][k], _G["series"][k], _G["warm"], _G["p"], _G["sp"]
    out = {}
    for i in range(warm, len(cs)):
        window = cs[i - warm:i]
        if could_sweep(window, p):
            sig = strategy.analyze(m, window, None, None, sp)
            if sig.side:
                out[cs[i].t] = sig
    return k, out


def precompute(cfg, loaded):
    """Every setup the strategy sees, per market and candle, computed once (in parallel) and reused by all settings."""
    import multiprocessing as mp
    markets, series, _, _ = loaded
    _G.update(markets=markets, series=series, warm=cfg.CANDLES, p=dict(strategy.DEFAULTS, **cfg.STRATEGY),
              sp=dict(cfg.STRATEGY))
    keys = list(series)
    try:
        with mp.get_context("fork").Pool(min(len(keys), os.cpu_count() or 1)) as pool:
            res = pool.map(_scan_market, keys)
    except Exception:
        res = [_scan_market(k) for k in keys]
    return dict(res)


class BinanceHistory(BinanceData):
    """Binance USDT-M candles going back months (paged downloads, cached on disk)."""

    def __init__(self, cache_dir):
        super().__init__()
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)

    def candles(self, m, interval, n, now_ms):
        import json
        from models import Candle
        step = INTERVAL_MS[interval]
        end = now_ms // step * step
        start = end - n * step
        path = os.path.join(self.cache_dir, f"{m.symbol.split(':')[0].replace('/', '')}_{interval}.json")
        have = {}
        if os.path.exists(path):
            with open(path) as f:
                have = {row[0]: row for row in json.load(f)}
        if not have or min(have) > start or max(have) < end - step:
            since = start
            while since < end:
                batch = self.ex.fetch_ohlcv(m.symbol, interval, since=since, limit=1500)
                if not batch:
                    break
                for row in batch:
                    have[row[0]] = row
                nxt = batch[-1][0] + step
                if nxt <= since:
                    break
                since = nxt
            with open(path, "w") as f:
                json.dump([have[t] for t in sorted(have)], f)
        return [Candle(r[0], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                for t, r in sorted(have.items()) if start <= t <= end]


def pro(days=180, oos_days=60):
    """The professional check: months of Binance prices, tuned on the first part, confirmed on the last part."""
    import copy
    os.environ["SPEED"] = "normal"
    base = Config()
    base.DATA_SOURCE = "binance"
    hours, oos_h = days * 24, oos_days * 24
    print(f"downloading {days} days of Binance {base.TIMEFRAME} candles (cached after the first time)...", flush=True)
    data = BinanceHistory(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    loaded = load(hours, base, data)
    markets, series, end_ms, htf = loaded
    print(f"markets: {', '.join(series)}", flush=True)
    big = dict(tp_min_r=1.5, tp_default_r=2.0, tp_max_r=3.0)
    cfg0 = copy.deepcopy(base)
    cfg0.STRATEGY.update(big)
    t0 = time.time()
    pre = precompute(cfg0, loaded)
    print(f"setups found: {sum(len(v) for v in pre.values())} ({time.time() - t0:.0f}s)\n", flush=True)
    A = dict(RISK_MODE="safe", MIN_SCORE=80, TREND_RATING="buy", ORDER_TYPE="limit", LIMIT_WAIT_MIN=5)
    variants = [
        ("A = slow (server now)", dict(A)),
        ("B = A with market orders", dict(A, ORDER_TYPE="market")),
        ("C = A + stop to entry at +1R", dict(A, BE_AT_R=1.0)),
        ("D = A, score 75", dict(A, MIN_SCORE=75)),
        ("E = A, score 85", dict(A, MIN_SCORE=85)),
        ("F = A, night only", dict(A, BT_SESSION=True)),
    ]
    first = f"first {days - oos_days} days"
    last = f"last {oos_days} days"
    print(f"{'setting':32} {'period':14} {'trades':>6} {'win%':>5} {'avgR':>6} {'PF':>5} {'end $':>8} {'worst':>6}")
    for name, v in variants:
        cfg = copy.deepcopy(cfg0)
        for key, val in v.items():
            setattr(cfg, key, val)
        cfg.STRATEGY["cost_pct"] = cfg.cost_pct()
        for label, h, e in ((first, hours - oos_h, end_ms - oos_h * 3_600_000), (last, oos_h, end_ms)):
            r = run(h, cfg, quiet=True, loaded=(markets, series, e, htf), pre=pre)
            win = 100 * r["wins"] / r["trades"] if r["trades"] else 0
            pf = f"{r['pf']:5.2f}" if r["pf"] != float("inf") else "  inf"
            print(f"{name if label == first else '':32} {label:14} {r['trades']:6d} {win:5.0f} {r['avg_r']:6.2f} {pf} "
                  f"{r['bank']:8.2f} {r['max_dd']:5.0f}%", flush=True)
    print("\n(start $100 in each period · fees 0.05% market / 0.02% limit · funding and OI not included)")


def _tz(name):
    from datetime import timedelta, timezone
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=3))


def _in_session(cfg, t_ms, tz):
    from datetime import datetime
    lt = datetime.fromtimestamp(t_ms / 1000, tz).time()
    s = datetime.strptime(cfg.SESSION_START, "%H:%M").time()
    e = datetime.strptime(cfg.SESSION_END, "%H:%M").time()
    return (s <= lt < e) if s < e else (lt >= s or lt < e)


def run(hours=24, cfg=None, data=None, end_ms=None, quiet=False, loaded=None, pre=None):
    cfg = cfg or Config()
    p = dict(strategy.DEFAULTS, **cfg.STRATEGY)
    tf, step = cfg.TIMEFRAME, INTERVAL_MS[cfg.TIMEFRAME]
    markets, series, end_ms, htf = loaded or load(hours, cfg, data, end_ms, cfg.TREND_RATING != "off")
    htimes = {tf: {k: [c.t for c in cs] for k, cs in ser.items()} for tf, ser in htf.items()}
    warm = cfg.CANDLES
    span = int(hours * 3_600_000 // step)
    if not quiet:
        print(f"backtest · {hours}h · {tf} candles · {len(markets)} markets · min score {cfg.MIN_SCORE} · "
              f"max hold {cfg.MAX_HOLD_MINUTES} min · fees {cfg.FEE_RATE_PCT}%/side")
    index = {k: {c.t: i for i, c in enumerate(cs)} for k, cs in series.items()}
    start_ms = end_ms - span * step

    sess = getattr(cfg, "BT_SESSION", False) and not cfg.ALWAYS_ON   # entries only inside the session
    tz = _tz(cfg.TIMEZONE)
    stop_pct = getattr(cfg, "SESSION_STOP_PCT", 0.0)
    sh, sm = map(int, cfg.SESSION_START.split(":"))
    day_start, day_bank = None, None
    bank = cfg.START_BALANCE
    fee, slip = cfg.FEE_RATE_PCT / 100, cfg.SLIPPAGE_PCT / 100
    limit_mode = getattr(cfg, "ORDER_TYPE", "market") == "limit"
    maker = getattr(cfg, "MAKER_FEE_PCT", 0.02) / 100
    wait = max(1, int(getattr(cfg, "LIMIT_WAIT_MIN", 3) * 60_000 // step))   # candles a limit order may wait
    through = slip              # a limit only counts as filled when price trades this far through it
    pos, trades, fees_total, missed = None, [], 0.0, 0
    peak, max_dd = bank, 0.0
    be_r = getattr(cfg, "BE_AT_R", 0.0)          # move the stop to entry (+ costs) once the trade is this many R up
    be_buf = cfg.cost_pct() / 100
    for t in range(start_ms, end_ms, step):
        # 1) manage the open position (or the waiting limit order) on the candle that opens at t
        if pos:
            i = index[pos["k"]].get(t)
            if i is not None:
                c = series[pos["k"]][i]
                long = pos["side"] == "long"
                exit_px = reason = None
                if pos.get("pending"):                   # limit entry waiting for a fill
                    lim = pos["limit"]
                    if (long and c.l <= lim * (1 - through)) or (not long and c.h >= lim * (1 + through)):
                        entry = min(lim, c.o) if long else max(lim, c.o)
                        pos.update(pending=False, entry=entry, qty=pos["notional"] / entry,
                                   fee_open=pos["notional"] * maker, held=1)
                        if (long and c.l <= pos["sl"]) or (not long and c.h >= pos["sl"]):   # worst case
                            exit_px, reason = pos["sl"], "stop"
                    else:
                        pos["waited"] += 1
                        if pos["waited"] >= wait:
                            pos, missed = None, missed + 1      # not filled: cancelled, nothing paid
                else:
                    if pos["held"] == 0:                 # market entry: fill at the open of this candle
                        pos["entry"] = c.o * (1 + slip if long else 1 - slip)
                        pos["sl"] = pos["entry"] * (1 - pos["sl_pct"] if long else 1 + pos["sl_pct"])
                        pos["tp"] = pos["entry"] * (1 + pos["tp_pct"] if long else 1 - pos["tp_pct"])
                        pos["qty"] = pos["notional"] / pos["entry"]
                        pos["fee_open"] = pos["notional"] * fee
                    pos.setdefault("risk_px", abs(pos["entry"] - pos["sl"]))
                    tp_hit = pos["tp"] * (1 + through if long else 1 - through) if limit_mode else pos["tp"]
                    if (long and c.l <= pos["sl"]) or (not long and c.h >= pos["sl"]):
                        exit_px, reason = pos["sl"], ("breakeven" if pos.get("be") else "stop")
                    elif (long and c.h >= tp_hit) or (not long and c.l <= tp_hit):
                        exit_px, reason = pos["tp"], "target"
                    elif (pos["held"] + 1) * step >= cfg.MAX_HOLD_MINUTES * 60_000:
                        exit_px, reason = c.c, "time"
                    elif be_r and not pos.get("be"):          # takes effect from the next candle
                        rp = pos["risk_px"]
                        if (long and c.h >= pos["entry"] + be_r * rp) or (not long and c.l <= pos["entry"] - be_r * rp):
                            pos["sl"] = pos["entry"] * (1 + be_buf) if long else pos["entry"] * (1 - be_buf)
                            pos["be"] = True
                    pos["held"] += 1
                if exit_px is not None:
                    maker_exit = limit_mode and reason == "target"      # resting take-profit order
                    if not maker_exit:
                        exit_px *= (1 - slip if long else 1 + slip)
                    gross = (exit_px - pos["entry"]) * pos["qty"] * (1 if long else -1)
                    f = pos["fee_open"] + exit_px * pos["qty"] * (maker if maker_exit else fee)
                    pnl = max(gross - f, -pos["notional"] / pos["lev"])
                    bank += pnl
                    fees_total += f
                    risk_usd = pos["qty"] * pos.get("risk_px", abs(pos["entry"] - pos["sl"])) or 1e-9
                    trades.append(dict(k=pos["k"], side=pos["side"], lev=pos["lev"], pnl=pnl, fee=f, r=pnl / risk_usd,
                                       reason=reason, minutes=pos["held"] * step / 60_000, t=pos["t"]))
                    peak = max(peak, bank)
                    max_dd = max(max_dd, (peak - bank) / peak * 100 if peak else 0)
                    pos = None
            if pos or bank <= cfg.START_BALANCE * cfg.HALT_AT_PCT / 100:
                continue
        if sess and not _in_session(cfg, t, tz):
            continue
        if stop_pct:
            from datetime import datetime, timedelta
            lt = datetime.fromtimestamp(t / 1000, tz)
            day = (lt - timedelta(hours=sh, minutes=sm)).date()      # windows start at SESSION_START
            if day != day_start:
                day_start, day_bank = day, bank
            if bank <= day_bank * (1 - stop_pct / 100):
                continue
        # 2) look for a setup on the candles closed before t
        best = None
        for k, cs in series.items():
            if pre is not None:
                sig = pre.get(k, {}).get(t)
                if sig is None:
                    continue
            else:
                i = index[k].get(t)
                if i is None or i < warm:
                    continue
                window = cs[i - warm:i]
                if not could_sweep(window, p):
                    continue
                sig = strategy.analyze(markets[k], window, None, None, cfg.STRATEGY)
            if sig.side and sig.score >= cfg.MIN_SCORE and (best is None or sig.score > best.score):
                if cfg.TREND_RATING != "off":
                    rs = {}
                    for tf, ser in htf.items():
                        if k in ser:
                            j = bisect.bisect_right(htimes[tf][k], t - INTERVAL_MS[tf])  # closed by t
                            key = (id(ser[k]), j)
                            if key not in _RATING_CACHE:
                                _RATING_CACHE[key] = ratings.rating(ser[k][max(0, j - 300):j])
                            rs[tf] = _RATING_CACHE[key]
                    if not ratings.trend_ok(sig.side, rs, cfg.TREND_RATING):
                        continue
                best = sig
        if best:
            lev = best.leverage
            if cfg.RISK_MODE == "safe":
                lev = max(1, min(lev, cfg.SAFE_MAX_LEVERAGE))
                notional = min(bank * cfg.RISK_PER_TRADE_PCT / 100 / (abs(best.price - best.sl) / best.price), bank * lev)
            else:
                notional = bank * cfg.MARGIN_FRACTION * lev
            pos = dict(k=best.market, side=best.side, lev=lev, notional=notional, held=0, t=t,
                       sl_pct=abs(best.price - best.sl) / best.price, tp_pct=abs(best.tp - best.price) / best.price)
            if limit_mode:      # resting order at the signal price (or a bit better), stop/target stay where they are
                off = getattr(cfg, "LIMIT_OFFSET_R", 0.0) * abs(best.price - best.sl)
                lim = best.price - off if best.side == "long" else best.price + off
                if cfg.RISK_MODE == "safe":
                    notional = min(bank * cfg.RISK_PER_TRADE_PCT / 100 / (abs(lim - best.sl) / lim), bank * lev)
                pos.update(pending=True, waited=0, limit=lim, sl=best.sl, tp=best.tp, notional=notional)

    n = len(trades)
    wins = sum(1 for x in trades if x["pnl"] > 0)
    gains = sum(x["pnl"] for x in trades if x["pnl"] > 0)
    losses_ = -sum(x["pnl"] for x in trades if x["pnl"] < 0)
    res = dict(trades=n, per_hour=n / hours if hours else 0, wins=wins, losses=n - wins, bank=bank,
               fees=fees_total, max_dd=max_dd, missed=missed,
               avg_r=sum(x["r"] for x in trades) / n if n else 0.0,
               pf=gains / losses_ if losses_ else (float("inf") if gains else 0.0),
               avg_minutes=sum(x["minutes"] for x in trades) / n if n else 0,
               by_reason={r: sum(1 for x in trades if x["reason"] == r) for r in ("target", "stop", "time")},
               by_market={k: sum(1 for x in trades if x["k"] == k) for k in series})
    if not quiet:
        print(f"\ntrades {n} ({res['per_hour']:.1f} per hour) · {wins}W {n - wins}L"
              f" · win rate {100 * wins / n if n else 0:.0f}% · avg hold {res['avg_minutes']:.0f} min")
        print(f"exits: target {res['by_reason']['target']} · stop {res['by_reason']['stop']} · time {res['by_reason']['time']}")
        print(f"$ {cfg.START_BALANCE:.0f} -> ${bank:.2f} · fees paid ${fees_total:.2f} · worst drop {max_dd:.0f}%")
        print("per market: " + " · ".join(f"{k} {v}" for k, v in res["by_market"].items() if v))
        print("(past prices only; funding and OI counted as neutral; real fills can be worse)")
    return res


def compare(hours=24, data=None, end_ms=None, which=1):
    """Same prices, several settings side by side."""
    import copy
    base = Config()
    loaded = load(hours, base, data, end_ms)
    big = dict(tp_min_r=1.5, tp_default_r=2.0, tp_max_r=3.0)
    G = dict(MIN_SCORE=80, RISK_MODE="safe", TREND_RATING="buy")
    variants = [
        ("G = 80 + far + safe + rating BUY", dict(G, S=dict(big))),
        ("G1 = G, entries 22:00-08:00 only", dict(G, S=dict(big), BT_SESSION=True)),
        ("G2 = G + skip if costs > 25% of risk", dict(G, S=dict(big, max_cost_r=0.25))),
        ("G3 = G + skip if costs > 40% of risk", dict(G, S=dict(big, max_cost_r=0.40))),
        ("G4 = G on BTC/ETH/SOL only", dict(G, S=dict(big), ONLY=("BTC", "ETH", "SOL"))),
        ("G5 = G2 + entries 22:00-08:00 only", dict(G, S=dict(big, max_cost_r=0.25), BT_SESSION=True)),
        ("G6 = G at limit-order fees (best case)", dict(G, S=dict(big), FEE_RATE_PCT=0.02, SLIPPAGE_PCT=0.0)),
    ]
    if which == 5:   # around the best 5-minute setting (run with "normal")
        P = dict(RISK_MODE="safe", MIN_SCORE=80, TREND_RATING="buy", ORDER_TYPE="limit", LIMIT_WAIT_MIN=5)
        variants = [
            ("P4 = 5m, 80, rating BUY, limit, all day", dict(P, S=dict(big))),
            ("P4 at night only (22:00-08:00)", dict(P, S=dict(big), BT_SESSION=True)),
            ("P4 + skip if costs > 60% of risk", dict(P, S=dict(big, max_cost_r=0.60))),
            ("P4 + stop the day after -2%", dict(P, S=dict(big), SESSION_STOP_PCT=2.0)),
            ("P4 with market orders", dict(P, S=dict(big), ORDER_TYPE="market")),
        ]
    if which == 4:   # for the slower 5-minute mode (run with "normal"): bigger moves, so fees weigh less
        B = dict(RISK_MODE="safe", S=dict(big))
        variants = [
            ("P0 = 5m, score 70, safe", dict(B, MIN_SCORE=70)),
            ("P1 = 5m, score 80, safe", dict(B, MIN_SCORE=80)),
            ("P2 = P1 + rating BUY", dict(B, MIN_SCORE=80, TREND_RATING="buy")),
            ("P3 = P2, entries 22:00-08:00 only", dict(B, MIN_SCORE=80, TREND_RATING="buy", BT_SESSION=True)),
            ("P4 = P2 + limit orders", dict(B, MIN_SCORE=80, TREND_RATING="buy", ORDER_TYPE="limit")),
            ("P5 = P0 + rating BUY + limit", dict(B, MIN_SCORE=70, TREND_RATING="buy", ORDER_TYPE="limit")),
        ]
    if which == 3:   # limit orders (lower fees) against market orders
        S = dict(MIN_SCORE=80, RISK_MODE="safe", TREND_RATING="buy", BT_SESSION=True,
                 SESSION_STOP_PCT=2.0, RISK_PER_TRADE_PCT=0.5)
        C = dict(MIN_SCORE=80, RISK_MODE="safe", TREND_RATING="buy", BT_SESSION=True)
        L = dict(ORDER_TYPE="limit")
        variants = [
            ("S = safest (server now), market", dict(S, S=dict(big, max_cost_r=0.60))),
            ("S + limit orders", dict(S, **L, S=dict(big, max_cost_r=0.60))),
            ("C = careful at night, market", dict(C, S=dict(big))),
            ("C + limit orders", dict(C, **L, S=dict(big))),
            ("C + limit, entry 0.1R better", dict(C, **L, S=dict(big), LIMIT_OFFSET_R=0.1)),
            ("C + limit, all day", dict(C, **L, S=dict(big), BT_SESSION=False)),
            ("C + limit, score 75", dict(C, **L, S=dict(big), MIN_SCORE=75)),
        ]
    if which == 2:   # built on what the server runs: entries 22:00-08:00 only
        N = dict(G, BT_SESSION=True)
        variants = [
            ("N = G, entries 22:00-08:00 (server now)", dict(N, S=dict(big))),
            ("N1 = N + skip if costs > 40% of risk", dict(N, S=dict(big, max_cost_r=0.40))),
            ("N2 = N + skip if costs > 60% of risk", dict(N, S=dict(big, max_cost_r=0.60))),
            ("N3 = N on BTC/ETH/SOL only", dict(N, S=dict(big), ONLY=("BTC", "ETH", "SOL"))),
            ("N4 = N + stop the night after -2%", dict(N, S=dict(big), SESSION_STOP_PCT=2.0)),
            ("N5 = N2 + N4 + risk 0.5%", dict(N, S=dict(big, max_cost_r=0.60), SESSION_STOP_PCT=2.0, RISK_PER_TRADE_PCT=0.5)),
        ]
    print(f"same {hours}h of real {base.TIMEFRAME} prices · start $100 each\n")
    print(f"{'setting':40} {'trades':>6} {'win%':>5} {'hold':>5} {'end $':>8} {'fees $':>7} {'worst':>6} {'missed':>6}")
    for name, v in variants:
        cfg = copy.deepcopy(base)
        use = loaded
        for key, val in v.items():
            if key == "S":
                cfg.STRATEGY.update(val)
            elif key == "ONLY":
                mk, se, e, hf = loaded
                use = ({k: m for k, m in mk.items() if k in val}, {k: c for k, c in se.items() if k in val}, e,
                       {tf: {k: c for k, c in ser.items() if k in val} for tf, ser in hf.items()})
            else:
                setattr(cfg, key, val)
        cfg.STRATEGY["cost_pct"] = cfg.cost_pct()     # order type may have changed
        r = run(hours, cfg, quiet=True, loaded=use)
        win = 100 * r["wins"] / r["trades"] if r["trades"] else 0
        print(f"{name:40} {r['trades']:6d} {win:5.0f} {r['avg_minutes']:4.0f}m {r['bank']:8.2f} {r['fees']:7.2f} {r['max_dd']:5.0f}% {r['missed']:6d}")
    print("\n(past prices only; funding and OI counted as neutral; a few days is still a small sample)")


if __name__ == "__main__":
    if "pro" in sys.argv:
        nums = [a for a in sys.argv[1:] if a.replace(".", "").isdigit()]
        pro(int(nums[0]) if nums else 180, int(nums[1]) if len(nums) > 1 else 60)
        sys.exit(0)
    if "normal" in sys.argv:            # test the slower 5-minute mode
        os.environ["SPEED"] = "normal"
    args = [a for a in sys.argv[1:] if not a.startswith("compare") and a != "normal"]
    hours = float(args[0]) if args else 24
    if "compare5" in sys.argv:
        compare(hours, which=5)
    elif "compare4" in sys.argv:
        compare(hours, which=4)
    elif "compare3" in sys.argv:
        compare(hours, which=3)
    elif "compare2" in sys.argv:
        compare(hours, which=2)
    elif "compare" in sys.argv:
        compare(hours)
    else:
        run(hours)

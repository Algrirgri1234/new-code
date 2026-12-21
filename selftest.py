"""Offline check: runs one full night (21:30 -> 08:30) on simulated markets in a few seconds.

    python3 selftest.py

It proves the install works (libraries, strategy, cards, state) without touching any
exchange. The simulated prices are random, so the profit/loss it prints means nothing.
"""
import math
import os
import random
import shutil
import sys
import tempfile
from datetime import datetime

from models import Candle, Ctx
from venues import PaperVenue

SIM = {  # coin: (dex, max leverage, start price, minute volatility)
    "BTC": ("", 40, 48000, 0.0009), "ETH": ("", 25, 1460, 0.0011), "SOL": ("", 20, 57.8, 0.0014),
    "XRP": ("", 20, 0.778, 0.0013), "HYPE": ("", 10, 32.0, 0.0018), "ZEC": ("", 10, 745, 0.0017),
    "NEAR": ("", 10, 2.10, 0.0016), "xyz:NVDA": ("xyz", 10, 129, 0.0006),
    "xyz:XYZ100": ("xyz", 30, 26380, 0.0004), "xyz:CL": ("xyz", 20, 76.7, 0.0006),
    "xyz:SILVER": ("xyz", 25, 44.2, 0.0007),
}


class SimClock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class SyntheticData:
    source = "synthetic"

    def __init__(self, start_ms, minutes, seed=7):
        self.start_ms = start_ms
        rnd = random.Random(seed)
        self.series = {}
        for coin, (dex, lev, p0, vol) in SIM.items():
            px, anchor, oi = p0, p0, 1.0
            bars, ois = [], []
            sweep_left, sweep_dir = 0, 0
            for i in range(minutes):
                if sweep_left == 0 and rnd.random() < 1 / 120:
                    sweep_left, sweep_dir = rnd.randint(3, 6), rnd.choice((-1, 1))
                drift = (anchor - px) / anchor * 0.02          # pull back toward a slowly moving anchor
                shock = rnd.gauss(0, vol)
                vmult = 1.0
                if sweep_left:
                    shock += sweep_dir * vol * (2.6 if sweep_left > 2 else -3.2)   # stab, then snap back
                    vmult = rnd.uniform(3, 5)
                    oi *= 1 - rnd.uniform(0.0015, 0.004)
                    sweep_left -= 1
                else:
                    oi *= 1 + rnd.gauss(0.00005, 0.0006)
                o = px
                c = px * (1 + drift + shock)
                h = max(o, c) * (1 + abs(rnd.gauss(0, vol * 0.5)))
                l = min(o, c) * (1 - abs(rnd.gauss(0, vol * 0.5)))
                v = rnd.lognormvariate(0, 0.5) * 1000 / p0 * 50 * vmult
                bars.append((o, h, l, c, v))
                ois.append(oi)
                px = c
                anchor *= 1 + rnd.gauss(0, vol * 0.25)
            self.series[coin] = (bars, ois, rnd.uniform(-0.001, 0.006))

    def _idx(self, now_ms):
        return (now_ms - self.start_ms) // 60_000

    def universe(self):
        return {c: {"base": c.split(":")[-1], "dex": d, "maxLeverage": lev, "szDecimals": 3}
                for c, (d, lev, _, _) in SIM.items()}

    def contexts(self, markets):
        out = {}
        for k, m in markets.items():
            bars, ois, f_h = self.series[m.symbol]
            i = self._idx(int(self.clock_ms()))
            mark = bars[i][3]
            prev = bars[max(0, i - 1440)][3]
            out[k] = Ctx(mark, f_h * 8, f_h, 1, ois[i] * 2e8 * (mark / bars[0][3]), (mark / prev - 1) * 100)
        return out

    def candles(self, m, interval, n, now_ms):
        bars, _, _ = self.series[m.symbol]
        step = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}[interval]
        i_now = self._idx(now_ms)
        first = max(0, i_now - n * step + 1)
        out, cur = [], None
        for i in range(first, i_now + 1):
            t = self.start_ms + i * 60_000
            bucket = t - t % (step * 60_000)
            o, h, l, c, v = bars[i]
            if cur is None or cur.t != bucket:
                cur = Candle(bucket, o, h, l, c, v)
                out.append(cur)
            else:
                cur.h, cur.l, cur.c, cur.v = max(cur.h, h), min(cur.l, l), c, cur.v + v
        return out


def run():
    tmp = tempfile.mkdtemp(prefix="selftest_")
    os.environ.update({"DATA_DIR": tmp, "TELEGRAM_TOKEN": "", "ANTHROPIC_API_KEY": "", "VENUE": "paper",
                       "SPEED": os.environ.get("SELFTEST_SPEED", "normal")})
    from config import Config
    import bot as botmod
    from notify import Notifier

    cfg = Config()
    cfg.DATA_DIR = tmp
    cfg.TICK_SECONDS = 30
    botmod.setup_logging(tmp)
    botmod.log.handlers = [h for h in botmod.log.handlers if not hasattr(h, "stream") or h.stream is not sys.stdout]

    tz = botmod.get_tz(cfg.TIMEZONE)
    start = datetime(2026, 12, 20, 21, 30, tzinfo=tz).timestamp()
    # the trend rating needs 60+ closed 1h candles, so give it 4 days of history when it is on
    history_min = (4 if os.environ.get("TREND_RATING", "off").lower() != "off" else 2) * 1440
    data = SyntheticData(int((start - history_min * 60) * 1000), history_min + 12 * 60)
    clock = SimClock(start)
    data.clock_ms = lambda: clock.now() * 1000
    venue = PaperVenue(cfg, data, clock)

    saved = []

    class KeepCards(Notifier):
        def photo(self, path, caption):
            super().photo(path, caption)
            if len(saved) < 40:
                dst = os.path.join(tmp, f"card_{len(saved):02d}.png")
                shutil.copy(path, dst)
                saved.append((dst, caption.split("\n")[0]))

    b = botmod.Bot(cfg, venue, KeepCards(cfg), clock)
    steps = int(11 * 3600 / cfg.TICK_SECONDS)
    b.start(max_steps=steps)
    s = b.state.s
    print(f"\nselftest OK · data in {tmp}")
    print(f"markets loaded: {', '.join(b.markets)}")
    print(f"trades {s['trades']} · {s['wins']}W {s['losses']}L · bankroll ${s['bankroll']:.2f} "
          f"(random prices: this number means nothing) · fees ${s['fees_paid']:.2f}")
    print(f"cards saved: {len(saved)}")
    for p, cap in saved[:6]:
        print("  ", os.path.basename(p), "·", cap)
    return tmp, saved, b


if __name__ == "__main__":
    run()

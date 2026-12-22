import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config import EngineCfg
from engine.core.events import TF_MS, Bar, Book
from engine.core.instruments import Instrument

T0 = 1_700_000_000_000 - (1_700_000_000_000 % TF_MS["4h"])


def make_bars(symbol="BTC", n=600, tf="4h", start=T0, px=100.0, drift=0.0, vol=0.01, seed=1, closed=True):
    rnd = random.Random(seed)
    out, step = [], TF_MS[tf]
    for i in range(n):
        o = px
        c = o * math.exp(drift + rnd.gauss(0, vol))
        h = max(o, c) * (1 + abs(rnd.gauss(0, vol / 3)))
        l = min(o, c) * (1 - abs(rnd.gauss(0, vol / 3)))
        out.append(Bar(symbol, tf, start + i * step, o, h, l, c, 1e6, closed=closed, source="test"))
        px = c
    return out


def cfg(**risk):
    c = EngineCfg()
    c.equity = 10_000.0
    c.telegram_token = c.telegram_chat = ""
    for k, v in risk.items():
        setattr(c.risk, k, v)
    return c


def inst(symbol="BTC", sector="crypto-major", lot=0.0001, min_notional=10.0):
    return Instrument(symbol=symbol, tick_size=0.01, lot_size=lot, min_notional=min_notional, sector=sector)


def book(symbol, t, mid, spread_bps=2.0, depth=1e9):
    mid = float(mid)
    h = mid * spread_bps / 2 / 1e4
    return Book(symbol, t, mid - h, mid + h, 1.0, 1.0, depth, depth)

"""Technical rating in the style of TradingView's "Technical Ratings".

Two groups vote, then their averages are averaged:
  * moving averages (SMA and EMA 10/20/30/50/100/200, VWMA 20, Hull 9): +1 when price is
    above the average, -1 when below
  * oscillators (RSI, Stochastic, CCI, ADX, Awesome, Momentum, MACD, Williams %R,
    Ultimate): +1 / -1 / 0 by their usual buy and sell rules
Result from -1 to +1:  > 0.5 strong buy · > 0.1 buy · neutral · < -0.1 sell · < -0.5 strong sell
"""
import math


def _sma(v, n):
    out, s = [None] * len(v), 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def _ema(v, n):
    out, k, e = [None] * len(v), 2 / (n + 1), None
    for i, x in enumerate(v):
        e = x if e is None else x * k + e * (1 - k)
        if i >= n - 1:
            out[i] = e
    return out


def _wma(v, n):
    out, w = [None] * len(v), n * (n + 1) / 2
    for i in range(n - 1, len(v)):
        out[i] = sum(v[i - n + 1 + j] * (j + 1) for j in range(n)) / w
    return out


def _hull(v, n=9):
    half, full = _wma(v, n // 2), _wma(v, n)
    diff = [2 * a - b if a is not None and b is not None else None for a, b in zip(half, full)]
    start = next((i for i, x in enumerate(diff) if x is not None), len(v))
    tail = _wma(diff[start:], int(math.sqrt(n)))
    return [None] * start + tail


def _vwma(c, vol, n=20):
    out = [None] * len(c)
    for i in range(n - 1, len(c)):
        vs = sum(vol[i - n + 1:i + 1])
        out[i] = sum(c[j] * vol[j] for j in range(i - n + 1, i + 1)) / vs if vs else None
    return out


def _rsi(c, n=14):
    out, gain, loss = [None] * len(c), 0.0, 0.0
    for i in range(1, len(c)):
        ch = c[i] - c[i - 1]
        g, l_ = max(ch, 0), max(-ch, 0)
        if i <= n:
            gain += g / n
            loss += l_ / n
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l_) / n
        if i >= n:
            out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def _stoch(h, l, c, k=14, sk=3, d=3):
    raw = [None] * len(c)
    for i in range(k - 1, len(c)):
        hh, ll = max(h[i - k + 1:i + 1]), min(l[i - k + 1:i + 1])
        raw[i] = 50.0 if hh == ll else 100 * (c[i] - ll) / (hh - ll)
    kk = _sma_opt(raw, sk)
    return kk, _sma_opt(kk, d)


def _sma_opt(v, n):
    out = [None] * len(v)
    for i in range(len(v)):
        w = v[max(0, i - n + 1):i + 1]
        if len(w) == n and all(x is not None for x in w):
            out[i] = sum(w) / n
    return out


def _cci(h, l, c, n=20):
    tp = [(a + b + x) / 3 for a, b, x in zip(h, l, c)]
    out = [None] * len(c)
    for i in range(n - 1, len(c)):
        w = tp[i - n + 1:i + 1]
        m = sum(w) / n
        md = sum(abs(x - m) for x in w) / n
        out[i] = 0.0 if md == 0 else (tp[i] - m) / (0.015 * md)
    return out


def _adx(h, l, c, n=14):
    size = len(c)
    adx, pdi, mdi = [None] * size, [None] * size, [None] * size
    tr_s = p_s = m_s = 0.0
    dx_hist, a = [], None
    for i in range(1, size):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm = up if up > dn and up > 0 else 0.0
        mdm = dn if dn > up and dn > 0 else 0.0
        tr = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        if i <= n:
            tr_s, p_s, m_s = tr_s + tr, p_s + pdm, m_s + mdm
        else:
            tr_s, p_s, m_s = tr_s - tr_s / n + tr, p_s - p_s / n + pdm, m_s - m_s / n + mdm
        if i >= n and tr_s:
            pdi[i], mdi[i] = 100 * p_s / tr_s, 100 * m_s / tr_s
            s = pdi[i] + mdi[i]
            dx = 0.0 if s == 0 else 100 * abs(pdi[i] - mdi[i]) / s
            if a is None:
                dx_hist.append(dx)
                if len(dx_hist) == n:
                    a = sum(dx_hist) / n
            else:
                a = (a * (n - 1) + dx) / n
            adx[i] = a
    return adx, pdi, mdi


def _uo(h, l, c):
    bp = [None] + [c[i] - min(l[i], c[i - 1]) for i in range(1, len(c))]
    tr = [None] + [max(h[i], c[i - 1]) - min(l[i], c[i - 1]) for i in range(1, len(c))]
    out = [None] * len(c)
    for i in range(28, len(c)):
        def avg(n):
            t = sum(tr[i - n + 1:i + 1])
            return sum(bp[i - n + 1:i + 1]) / t if t else 0.0
        out[i] = 100 * (4 * avg(7) + 2 * avg(14) + avg(28)) / 7
    return out


def _rising(s):
    return s[-1] is not None and s[-2] is not None and s[-1] > s[-2]


def _falling(s):
    return s[-1] is not None and s[-2] is not None and s[-1] < s[-2]


def label(x):
    if x is None:
        return "n/a"
    if x > 0.5:
        return "STRONG BUY"
    if x > 0.1:
        return "BUY"
    if x < -0.5:
        return "STRONG SELL"
    if x < -0.1:
        return "SELL"
    return "NEUTRAL"


def rating(candles):
    """candles: closed candles, oldest first (at least ~60; 200+ for every average)."""
    if len(candles) < 60:
        return {"value": None, "label": "n/a", "ma": None, "osc": None}
    o = [x.o for x in candles]
    h = [x.h for x in candles]
    l_ = [x.l for x in candles]
    c = [x.c for x in candles]
    v = [x.v for x in candles]
    price = c[-1]

    ma_votes = []
    for n in (10, 20, 30, 50, 100, 200):
        for series in (_sma(c, n), _ema(c, n)):
            if series[-1] is not None:
                ma_votes.append(1 if series[-1] < price else -1 if series[-1] > price else 0)
    for series in (_vwma(c, v, 20), _hull(c, 9)):
        if series and series[-1] is not None:
            ma_votes.append(1 if series[-1] < price else -1 if series[-1] > price else 0)

    osc = []
    r = _rsi(c)
    osc.append(1 if r[-1] is not None and r[-1] < 30 and _rising(r) else
               -1 if r[-1] is not None and r[-1] > 70 and _falling(r) else 0)
    k, d = _stoch(h, l_, c)
    osc.append(1 if k[-1] is not None and d[-1] is not None and k[-1] < 20 and k[-1] > d[-1] else
               -1 if k[-1] is not None and d[-1] is not None and k[-1] > 80 and k[-1] < d[-1] else 0)
    cc = _cci(h, l_, c)
    osc.append(1 if cc[-1] is not None and cc[-1] < -100 and _rising(cc) else
               -1 if cc[-1] is not None and cc[-1] > 100 and _falling(cc) else 0)
    a, pdi, mdi = _adx(h, l_, c)
    if a[-1] is not None and a[-1] > 20 and _rising(a):
        osc.append(1 if pdi[-1] > mdi[-1] else -1)
    else:
        osc.append(0)
    med = [(x + y) / 2 for x, y in zip(h, l_)]
    ao = [x - y if x is not None and y is not None else None for x, y in zip(_sma(med, 5), _sma(med, 34))]
    osc.append(1 if ao[-1] is not None and ao[-1] > 0 and _rising(ao) else
               -1 if ao[-1] is not None and ao[-1] < 0 and _falling(ao) else 0)
    mom = [None] * 10 + [c[i] - c[i - 10] for i in range(10, len(c))]
    osc.append(1 if _rising(mom) else -1 if _falling(mom) else 0)
    m12, m26 = _ema(c, 12), _ema(c, 26)
    macd = [x - y if x is not None and y is not None else None for x, y in zip(m12, m26)]
    start = next((i for i, x in enumerate(macd) if x is not None), len(c))
    sig = [None] * start + _ema(macd[start:], 9)
    osc.append(1 if macd[-1] is not None and sig[-1] is not None and macd[-1] > sig[-1] else
               -1 if macd[-1] is not None and sig[-1] is not None and macd[-1] < sig[-1] else 0)
    wr = [None] * len(c)
    for i in range(13, len(c)):
        hh, ll = max(h[i - 13:i + 1]), min(l_[i - 13:i + 1])
        wr[i] = -50.0 if hh == ll else -100 * (hh - c[i]) / (hh - ll)
    osc.append(1 if wr[-1] < -80 and _rising(wr) else -1 if wr[-1] > -20 and _falling(wr) else 0)
    uo = _uo(h, l_, c)
    osc.append(1 if uo[-1] is not None and uo[-1] > 70 else -1 if uo[-1] is not None and uo[-1] < 30 else 0)

    ma = sum(ma_votes) / len(ma_votes) if ma_votes else 0.0
    os_ = sum(osc) / len(osc) if osc else 0.0
    val = (ma + os_) / 2
    return {"value": round(val, 3), "label": label(val), "ma": round(ma, 3), "osc": round(os_, 3)}


def trend_ok(side, ratings, mode):
    """mode 'off' | 'buy' (both frames at least BUY / SELL) | 'strong' (both STRONG)."""
    if mode in (None, "", "off"):
        return True
    if not ratings:
        return False
    th = 0.5 if mode == "strong" else 0.1
    vals = [r.get("value") for r in ratings.values()]
    if any(v is None for v in vals):
        return False
    return all(v > th for v in vals) if side == "long" else all(v < -th for v in vals)

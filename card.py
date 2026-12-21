"""Phone-sized dark trading card, laid out like the screens in the video."""
import math

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Circle, FancyBboxPatch  # noqa: E402

W, H, DPI = 1080, 1620, 150
BG, CARD, EDGE = "#120c0a", "#1c1412", "#2e231f"
TXT, MUTED = "#f3ede8", "#8c817a"
CORAL, GREEN, RED, BLUE, AMBER, YEL = "#e0775a", "#4ade80", "#f05252", "#8fb8de", "#e9a23b", "#f2c14e"
MONO = "DejaVu Sans Mono"


def P(px):
    return px * 72 / DPI


def fmt_px(p):
    p = float(p)
    if p >= 1000:
        return f"${p:,.2f}"
    if p >= 10:
        return f"${p:.2f}"
    if p >= 1:
        return f"${p:.3f}"
    if p >= 0.01:
        return f"${p:.4f}"
    return f"${p:.6f}"


def fmt_usd(x):
    x = float(x or 0)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(x) >= div:
            return f"${x / div:.2f}{unit}" if abs(x) < 10 * div else f"${x / div:.0f}{unit}"
    return f"${x:.0f}"


def fmt_pnl(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def _box(ax, x, y, w, h, r=26, fc=CARD, ec=EDGE, lw=1.5):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle=f"round,pad=0,rounding_size={r}",
                                fc=fc, ec=ec, lw=lw, zorder=1))


def _pill(ax, x, y, text, color, fc, ec=None, size=24, ha="left", weight="normal", family=None):
    return ax.text(x, y, text, color=color, fontsize=P(size), ha=ha, va="center", weight=weight, family=family,
                   zorder=5, bbox=dict(boxstyle="round,pad=0.4,rounding_size=0.75", fc=fc, ec=ec or fc, lw=1.2))


def _seq(ax, x, y, parts, size, ha="left", weight="normal", family=None):
    """Draw coloured text pieces side by side. parts: [(text, colour, gap_px)]"""
    r = ax.figure.canvas.get_renderer()
    objs = []
    for txt, col, gap in parts:
        t = ax.text(0, y, txt, color=col, fontsize=P(size), va="center", weight=weight, family=family, zorder=5)
        objs.append((t, t.get_window_extent(renderer=r).width + gap))
    total = sum(wd for _, wd in objs)
    cx = x - total if ha == "right" else x
    for t, wd in objs:
        t.set_x(cx)
        cx += wd
    return cx


def _width(ax, text, size, weight="normal", family=None):
    r = ax.figure.canvas.get_renderer()
    t = ax.text(0, 0, text, fontsize=P(size), weight=weight, family=family)
    w = t.get_window_extent(renderer=r).width
    t.remove()
    return w


def _icon(ax, cx, cy, r):
    """Generic desk icon: a small candlestick glyph in a ring (no brand logos)."""
    ax.add_patch(Circle((cx, cy), r, fc="#2a1a15", ec=CORAL, lw=2.5, zorder=3))
    for dx, top, bot, body_t, body_b, col in ((-9, -16, 14, -8, 6, CORAL), (9, -12, 16, -4, 10, TXT)):
        ax.plot([cx + dx, cx + dx], [cy + top, cy + bot], color=col, lw=2, zorder=4)
        ax.add_patch(FancyBboxPatch((cx + dx - 4, cy + body_t), 8, body_b - body_t,
                                    boxstyle="round,pad=0,rounding_size=1.5", fc=col, ec=col, zorder=4))


def render(path, v):
    fig = plt.figure(figsize=(W / DPI, H / DPI), dpi=DPI, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis("off")
    fig.canvas.draw()

    # ---- header
    _icon(ax, 78, 78, 32)
    ax.text(128, 62, v["title"], color=TXT, fontsize=P(40), weight="bold", va="center")
    _pill(ax, 128, 108, v["subtitle"], CORAL, "#2a1712", CORAL, size=20)
    _pill(ax, 1035, 70, "● Live" if v.get("live", True) else "● Off session", GREEN if v.get("live", True) else MUTED,
          "#16241a" if v.get("live", True) else "#241b18", size=22, ha="right")

    # ---- ticker strip
    x = 40
    for name, lev, ch in v.get("tickers", []):
        label = f"{name} {lev}x {ch:+.1f}%"
        wd = _width(ax, label, 19) + 28
        if x + wd > W - 30:
            break
        _pill(ax, x + 10, 165, label, GREEN if ch >= 0 else RED, "#1a1311", EDGE, size=19)
        x += wd + 14

    # ---- account
    acc = v["account"]
    ax.add_patch(Circle((50, 225), 6, color=CORAL, zorder=4))
    ax.text(66, 225, f"account value · {v.get('n_markets', 11)} perps markets", color=MUTED,
            fontsize=P(23), family=MONO, va="center")
    dollars, cents = f"{acc['value']:,.2f}".split(".")
    _seq(ax, 52, 312, [(f"${dollars}", TXT, 0), (f".{cents}", "#6f6560", 0)], 112, weight="bold")
    in_txt = f"in ${acc['start']:,.0f} · {acc['trades']} trades"
    _pill(ax, 62, 405, in_txt, "#cfc6bf", "#241b18", EDGE, size=25, family=MONO)
    nx = 62 + _width(ax, in_txt, 25, family=MONO) + 0.4 * 25 * 2 + 16   # text + both paddings + gap
    _pill(ax, nx, 405, f"{acc['mult']:.2f}×", "#1a0f0c", "#d9765c", size=25, weight="bold", family=MONO)
    if acc.get("last_pnl") is not None:
        lp = acc["last_pnl"]
        _pill(ax, 1035, 405, fmt_pnl(lp), GREEN if lp >= 0 else RED, "#163322" if lp >= 0 else "#3a1616",
              size=27, ha="right", weight="bold")
    tot = acc["value"] - acc["start"]
    ax.text(52, 470, f"{fmt_pnl(tot)} · {acc['wins']}W {acc['losses']}L", color=GREEN if tot >= 0 else RED,
            fontsize=P(27), family=MONO, va="center")
    ax.text(1035, 470, acc["time"], color=MUTED, fontsize=P(27), family=MONO, va="center", ha="right")

    eq = acc.get("equity") or []
    if len(eq) >= 2:
        eax = fig.add_axes([60 / W, 1 - 600 / H, 900 / W, 95 / H])
        eax.axis("off")
        ys = [e[1] for e in eq]
        eax.plot(range(len(ys)), ys, color=CORAL, lw=2.6)
        eax.fill_between(range(len(ys)), ys, min(ys), color=CORAL, alpha=0.10)
        eax.scatter([len(ys) - 1], [ys[-1]], s=60, fc=BG, ec=TXT, lw=2, zorder=5)
        eax.set_xlim(-0.5, len(ys) - 0.5 + max(1, len(ys) * 0.12))
        pad = (max(ys) - min(ys)) * 0.15 or 1
        eax.set_ylim(min(ys) - pad, max(ys) + pad)
        eax.text(len(ys) - 1 + max(0.4, len(ys) * 0.03), ys[-1], f"${ys[-1]:,.0f}", color="#1a0f0c",
                 fontsize=P(19), va="center", weight="bold",
                 bbox=dict(boxstyle="round,pad=0.3,rounding_size=0.5", fc="#d9765c", ec="#d9765c"))
    else:
        ax.plot([60, 1020], [560, 560], color="#3a2b25", lw=1, ls=(0, (2, 4)))

    # ---- market card
    mk = v.get("market")
    _box(ax, 40, 630, 1000, 640)
    if mk:
        ax.add_patch(Circle((110, 692), 36, fc="#2a201c", ec=EDGE, lw=1.5, zorder=3))
        ax.text(110, 692, mk["name"][:4], color=TXT, fontsize=P(22 if len(mk["name"]) > 3 else 26),
                weight="bold", ha="center", va="center", zorder=4)
        end = _seq(ax, 165, 675, [(mk["display"], TXT, 14)], 40, weight="bold")
        _pill(ax, end, 675, f"{mk['lev']}x", MUTED, "#2a201c", size=20)
        ax.text(165, 718, mk["symbol"], color=MUTED, fontsize=P(23), va="center")
        ax.text(1010, 675, fmt_px(mk["price"]), color=TXT, fontsize=P(40), weight="bold", ha="right", va="center")
        ch = mk.get("change_pct", 0)
        _pill(ax, 1010, 722, f"{'↑' if ch >= 0 else '↓'} {abs(ch):.1f}%", GREEN if ch >= 0 else RED,
              "#163322" if ch >= 0 else "#3a1616", size=21, ha="right")
        _seq(ax, 75, 775, [("Funding", MUTED, 10), (f"{mk['funding_raw_pct']:.5f}%", GREEN, 30),
                           ("OI", MUTED, 10), (fmt_usd(mk["oi_usd"]), TXT, 30),
                           ("Mark", MUTED, 10), (fmt_px(mk["mark"]), TXT, 0)], 25)
        ax.add_patch(Circle((92, 828), 14, fc=CORAL, ec="#2a1712", lw=2, zorder=4))
        side = mk.get("side")
        who = v.get("who", "Bot")
        if side:
            _seq(ax, 118, 828, [(f"{who} is ", MUTED, 0),
                                (f"{side} {mk['lev']}×", GREEN if side == "long" else RED, 0)], 26)
        else:
            _seq(ax, 118, 828, [(mk.get("status", f"{who} is watching"), MUTED, 0)], 26)
        trend = mk.get("trend") or ""
        if trend:
            buy, sell = trend.count("BUY"), trend.count("SELL")
            col = GREEN if buy > sell else RED if sell > buy else MUTED
            ax.text(1010, 828, trend, color=col, fontsize=P(19), family=MONO, ha="right", va="center")
        else:
            ax.text(1010, 828, "scanning", color=CORAL, fontsize=P(21), family=MONO, ha="right", va="center")
        if mk.get("pnl") is not None:
            pnl = mk["pnl"]
            ax.text(270, 893, fmt_pnl(pnl), color=GREEN if pnl >= 0 else RED, fontsize=P(74),
                    weight="bold", ha="center", va="center", zorder=6)
        _chart(fig, ax, mk)
    else:
        ax.text(540, 950, "waiting for first scan…", color=MUTED, fontsize=P(30), ha="center", va="center")

    # ---- scan bar
    sc = v.get("scan") or {}
    _box(ax, 40, 1293, 1000, 172)
    ax.text(70, 1333, "SCAN · PERPS", color=CORAL, fontsize=P(23), family=MONO, va="center", weight="bold")
    ax.text(1010, 1333, f"{sc.get('signals_read', 0):,} signals read", color=MUTED, fontsize=P(22),
            family=MONO, va="center", ha="right")
    items = (sc.get("items") or [])[:7]
    if items:
        gap = 900 / max(1, len(items))
        for i, (name, score) in enumerate(items):
            cx = 90 + gap * (i + 0.5)
            sel = name == sc.get("selected")
            ax.add_patch(Circle((cx, 1393), 30, fc="#2a201c", ec=CORAL if sel else EDGE, lw=4 if sel else 1.5,
                                zorder=3))
            ax.text(cx, 1393, name[:4], color=TXT, fontsize=P(17 if len(name) > 3 else 20), weight="bold",
                    ha="center", va="center", zorder=4)
            ax.text(cx, 1443, f"{score}%", color=GREEN if sel else MUTED, fontsize=P(20), family=MONO,
                    ha="center", va="center", weight="bold" if sel else "normal")

    # ---- trade log
    _box(ax, 40, 1485, 1000, 120)
    for i, row in enumerate((v.get("log") or [])[:3]):
        y = 1517 + i * 35
        t, act, name, right, rcol = row
        if i == 0:
            _box(ax, 50, y - 16, 980, 32, r=8, fc="#1f2a20" if act == "CLOSE" else "#2a1d18", ec="none", lw=0)
        _seq(ax, 70, y, [(t, MUTED, 22), (act, GREEN if act == "CLOSE" else CORAL, 22), (name, TXT, 0)], 22,
             family=MONO, weight="bold")
        ax.text(1010, y, right, color=rcol, fontsize=P(22), family=MONO, ha="right", va="center")

    fig.savefig(path, dpi=DPI, facecolor=BG)
    plt.close(fig)
    return path


def _chart(fig, ax, mk):
    cs = mk.get("candles") or []
    if len(cs) < 5:
        return
    x0, y0, w, h = 70, 935, 770, 305
    cax = fig.add_axes([x0 / W, 1 - (y0 + h) / H, w / W, h / H])
    cax.set_facecolor("none")
    cax.axis("off")
    closes = [c.c for c in cs]
    xs = list(range(len(cs)))
    lo, hi = min(c.l for c in cs), max(c.h for c in cs)
    extra = [p for p in (mk.get("sl"), mk.get("tp"), mk.get("entry_px"), mk.get("exit_px")) if p]
    extra += [e[0] for e in mk.get("entry_clusters", [])] + [s[0] for s in mk.get("stop_clusters", [])]
    lo, hi = min([lo] + extra), max([hi] + extra)
    pad = (hi - lo) * 0.08 or hi * 0.001
    ymin, ymax = lo - pad, hi + pad
    cax.set_ylim(ymin, ymax)
    cax.set_xlim(-1, len(cs) + 4)
    placed = []
    slots = [0.5, len(cs) * 0.36, len(cs) * 0.62]

    def label(y, text, col):
        gap = (ymax - ymin) * 0.075
        for sx in slots:  # move sideways if another label sits at the same height
            if all(abs(y - py) > gap or sx != px_ for px_, py in placed):
                break
        placed.append((sx, y))
        cax.text(sx, y, text, color=col, fontsize=P(18), family=MONO, va="center", zorder=6,
                 bbox=dict(boxstyle="round,pad=0.28,rounding_size=0.6", fc=CARD, ec=col, lw=1))

    for px, usd in mk.get("entry_clusters", []):
        cax.axhline(px, color=BLUE, ls=(0, (1, 3)), lw=1.3, alpha=0.9, zorder=2)
        label(px, f"Entry · {fmt_usd(usd)}", BLUE)
    for px, usd, touches, kind in mk.get("stop_clusters", []):
        cax.axhline(px, color=AMBER, ls=(0, (1, 3)), lw=1.3, alpha=0.9, zorder=2)
        label(px, f"SL · {touches} swings · {fmt_usd(usd)}", AMBER)

    cax.plot(xs, closes, color=GREEN, lw=2.2, zorder=3)
    cax.fill_between(xs, closes, ymin, color=GREEN, alpha=0.06, zorder=1)

    for i, p, kind, touches in (mk.get("pivots") or [])[-9:]:
        if 0 <= i < len(cs):
            cax.scatter([i], [closes[i]], s=230, fc=CARD, ec=YEL, lw=1.6, zorder=4)
            cax.text(i, closes[i], str(touches), color=YEL, fontsize=P(15), ha="center", va="center",
                     zorder=5, weight="bold")

    side = mk.get("side") or mk.get("closed_side")
    if mk.get("entry_px"):
        col = GREEN if side == "long" else RED
        if mk.get("sl"):
            cax.axhline(mk["sl"], color=RED, ls="--", lw=1, alpha=0.55, zorder=2)
        if mk.get("tp"):
            cax.axhline(mk["tp"], color=GREEN, ls="--", lw=1, alpha=0.55, zorder=2)
        ei = mk.get("entry_index", len(cs) - 1)
        cax.scatter([ei], [mk["entry_px"]], s=480, color=col, ec="white", lw=2.2, zorder=7)
        dy = (ymax - ymin) * (0.09 if side == "long" else -0.09)
        cax.text(ei, mk["entry_px"] - dy, f"{(side or '').upper()} {mk['lev']}×", color="#0f0a09" if side == "long"
                 else "white", fontsize=P(18), ha="center", va="center", weight="bold", zorder=8,
                 bbox=dict(boxstyle="round,pad=0.3,rounding_size=0.6", fc=col, ec=col))
        if mk.get("exit_px"):
            xi = mk.get("exit_index", len(cs) - 1)
            cax.scatter([xi], [mk["exit_px"]], s=200, fc=BG, ec=GREEN if (mk.get("pnl") or 0) >= 0 else RED,
                        lw=2.5, zorder=7)
            tag = "TP ✓" if mk.get("exit_reason") == "take profit" else mk.get("exit_reason", "")
            cax.text(xi, mk["exit_px"] + (ymax - ymin) * 0.08, tag, color="#0f0a09", fontsize=P(16), ha="center",
                     va="center", weight="bold", zorder=8,
                     bbox=dict(boxstyle="round,pad=0.25,rounding_size=0.6",
                               fc=GREEN if (mk.get("pnl") or 0) >= 0 else RED, ec="none"))

    # right-hand price scale and live price tag, drawn on the page axes
    def ypix(p):
        return y0 + h * (1 - (p - ymin) / (ymax - ymin))

    for k in range(5):
        p = ymin + (ymax - ymin) * (k + 0.5) / 5
        ax.text(1015, ypix(p), fmt_px(p), color="#6f6560", fontsize=P(18), family=MONO, ha="right", va="center")
    last = mk.get("price", closes[-1])
    if ymin <= last <= ymax:
        _pill(ax, 1015, ypix(last), fmt_px(last), "white", "#d63b3b", size=19, ha="right", weight="bold",
              family=MONO)

"""Live trade feed to Telegram, in Arabic: every decision change and every execution, as it happens.

- A strategy changing its view on a market (buy / sell / out), only live ones (not the history replayed at start)
- Every finished order: side, size, price, money value, slippage against the price when we decided, fees, how much
  of it filled, and the position and equity right after
"""
from __future__ import annotations

from typing import Callable, Dict

from ..core.bus import EventBus
from ..core.events import Alert, ExecutionReport, Signal

SIDE = {"buy": "شراء", "sell": "بيع"}
VIEW = {"LONG": "📈 شراء", "SHORT": "📉 بيع", "FLAT": "⏸️ خارج السوق"}


def _px(x: float) -> str:
    return f"{x:,.2f}" if x >= 100 else f"{x:,.4f}" if x >= 1 else f"{x:.6g}"


class TradeNotifier:
    def __init__(self, bus: EventBus, now: Callable[[], int], equity: Callable[[], float],
                 position: Callable[[str], float]):
        self.bus, self.now, self.equity, self.position = bus, now, equity, position
        self.start = now()
        self.view: Dict[str, str] = {}
        bus.subscribe(Signal, self.on_signal)
        bus.subscribe(ExecutionReport, self.on_exec)

    def _send(self, text: str, key: str, t: int) -> None:
        self.bus.publish(Alert("info", text, t, key))

    def on_signal(self, s: Signal) -> None:
        if s.component:
            return
        prev = self.view.get(s.symbol)
        self.view[s.symbol] = s.direction.value
        if s.t < self.start or prev is None or prev == s.direction.value:
            return                                  # history at start-up, first look, or no change: stay quiet
        text = (f"قرار {s.symbol}: {VIEW[s.direction.value]}\n"
                f"حالة السوق: {s.regime} · الثقة {100 * s.confidence:.0f}% · "
                f"الربح المتوقع بعد الرسوم {s.expected_edge_bps:.0f} نقطة أساس\n"
                f"السبب: {s.reason}")
        self._send(text, f"view-{s.symbol}-{s.t}", s.t)

    def on_exec(self, r: ExecutionReport) -> None:
        side = SIDE.get(r.side, r.side)
        if r.filled <= 0:
            self._send(f"⏹️ ما تنفذ: {side} {r.symbol} ({r.why})", f"exec-{r.intent_id}", r.t)
            return
        px = float(r.avg_px)
        value = float(r.filled) * px
        pos = self.position(r.symbol)
        text = (f"✅ صفقة تجريبية: {side} {r.symbol}\n"
                f"الكمية {r.filled.normalize()} بسعر {_px(px)} (≈ ${value:,.2f})\n"
                f"الانزلاق {r.shortfall_bps:+.1f} نقطة أساس · الرسوم {r.fees_bps * value / 1e4:,.2f}$ · "
                f"تنفّذ {100 * r.fill_ratio:.0f}% · طريقة التنفيذ {r.algo}\n"
                f"المركز الآن: {pos:+g} {r.symbol} · رأس المال ${self.equity():,.2f}")
        self._send(text, f"exec-{r.intent_id}", r.t)

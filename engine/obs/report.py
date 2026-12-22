"""Daily report: PnL, Sharpe, Sortino, max drawdown, slippage and fill ratio, sent once per UTC day.

Built from what the engine already publishes: equity marks (every minute) and execution reports (one per intent).
The running numbers are saved to a small file so a restart in the middle of the day doesn't lose them.
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import List, Optional

from ..core.bus import EventBus
from ..core.events import Alert, EquityMark, ExecutionReport
from ..core.store import atomic_write_json

DAY = 86_400_000


def day_stats(equity: List[float], execs: List[dict]) -> dict:
    """equity: marks through the day (oldest first). execs: execution report dicts."""
    out = {"pnl": 0.0, "pnl_pct": 0.0, "sharpe": 0.0, "sortino": 0.0, "max_dd": 0.0, "intents": len(execs),
           "slippage_bps": 0.0, "fees_bps": 0.0, "fill_ratio": 0.0}
    if len(equity) >= 2 and equity[0] > 0:
        out["pnl"] = equity[-1] - equity[0]
        out["pnl_pct"] = equity[-1] / equity[0] - 1
        rets = [b / a - 1 for a, b in zip(equity, equity[1:]) if a > 0]
        if len(rets) >= 2:
            mu = sum(rets) / len(rets)
            sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
            dn = math.sqrt(sum(min(0.0, r) ** 2 for r in rets) / len(rets))
            per_year = 365 * len(rets)                   # marks per day x days per year (crypto trades every day)
            out["sharpe"] = mu / sd * math.sqrt(per_year) if sd > 0 else 0.0
            out["sortino"] = mu / dn * math.sqrt(per_year) if dn > 0 else 0.0
        peak, mdd = equity[0], 0.0
        for e in equity:
            peak = max(peak, e)
            mdd = max(mdd, 1 - e / peak if peak > 0 else 0.0)
        out["max_dd"] = mdd
    filled = [x for x in execs if x["filled_notional"] > 0]
    if filled:
        tot = sum(x["filled_notional"] for x in filled)
        out["slippage_bps"] = sum(x["shortfall_bps"] * x["filled_notional"] for x in filled) / tot
        out["fees_bps"] = sum(x["fees_bps"] * x["filled_notional"] for x in filled) / tot
    if execs:
        out["fill_ratio"] = sum(x["fill_ratio"] for x in execs) / len(execs)
    return out


def text(day: str, s: dict) -> str:
    return (f"daily report {day}\n"
            f"PnL {s['pnl']:+,.2f}$ ({100 * s['pnl_pct']:+.2f}%) · max DD {100 * s['max_dd']:.2f}%\n"
            f"Sharpe {s['sharpe']:.2f} · Sortino {s['sortino']:.2f} (annualized from today's minutes)\n"
            f"{s['intents']} trades · slippage {s['slippage_bps']:+.1f}bps · fees {s['fees_bps']:.1f}bps · "
            f"fill ratio {100 * s['fill_ratio']:.0f}%")


class DailyReport:
    def __init__(self, bus: EventBus, path: Optional[str], equity0: float):
        self.bus, self.path = bus, path
        self.st = {"day": None, "equity": [], "execs": []}
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    self.st.update(json.load(f))
            except (OSError, ValueError):
                pass
        bus.subscribe(EquityMark, self.on_equity)
        bus.subscribe(ExecutionReport, self.on_exec)

    def _save(self) -> None:
        if self.path:
            atomic_write_json(self.path, self.st)

    def on_exec(self, r: ExecutionReport) -> None:
        self.st["execs"].append({"shortfall_bps": r.shortfall_bps, "fees_bps": r.fees_bps, "fill_ratio": r.fill_ratio,
                                 "filled_notional": float(r.filled * r.avg_px)})
        self._save()

    def on_equity(self, m: EquityMark) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(m.t / 1000))
        if self.st["day"] is None:
            self.st["day"] = day
        if day != self.st["day"]:
            eq = self.st["equity"] + [m.equity]          # the day closes at the first mark of the next day
            s = day_stats(eq, self.st["execs"])
            self.bus.publish(Alert("info", text(self.st["day"], s), m.t, f"report-{self.st['day']}"))
            self.st = {"day": day, "equity": [], "execs": [], "last": s}
        self.st["equity"].append(m.equity)
        self._save()

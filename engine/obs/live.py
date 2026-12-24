"""What the dashboard shows, written by the engine to small files. The dashboard only ever reads these files:
it has no way to send an order, change a setting or touch the engine.

live.json      every 2 s: equity, positions, working orders, each market's price and current view, safety state
equity.jsonl   one line a minute: (time, equity), for the chart
"""
from __future__ import annotations

import json
import os
from typing import Optional

from ..core.events import TF_MS
from ..core.store import atomic_write_json


def snapshot(system, cfg, now: int, connected: bool, halt: Optional[dict]) -> dict:
    pf = system.pf
    positions = []
    for s, p in sorted(pf.positions.items()):
        if p.qty == 0:
            continue
        mark = pf.marks.get(s, float(p.avg_px))
        positions.append({"symbol": s, "qty": float(p.qty), "avg": float(p.avg_px), "mark": mark,
                          "upnl": p.unrealized(mark), "notional": float(p.qty) * mark})
    orders = [{"id": o.client_id, "symbol": o.symbol, "side": o.side.value, "qty": float(o.qty),
               "filled": float(o.filled_qty), "px": float(o.limit_px) if o.limit_px is not None else None,
               "type": o.order_type.value, "status": o.status.value}
              for o in system.oms.orders.values() if not o.status.terminal]
    markets = []
    for s in system.symbols:
        b = system.risk.books.get(s)
        sig = system.signals.latest.get(s)
        markets.append({"symbol": s, "mid": b.mid if b else pf.marks.get(s), "spread_bps": b.spread_bps if b else None,
                        "view": sig.direction.value if sig else None, "regime": sig.regime if sig else None,
                        "confidence": sig.confidence if sig else None,
                        "edge_bps": sig.expected_edge_bps if sig else None, "reason": sig.reason if sig else "",
                        "signal_t": sig.t if sig else None,
                        "budget": system.portfolio.budget(s) if cfg.risk.sizing == "fixed_usd" else None})
    step = TF_MS[cfg.strategy.tf]
    return {"t": now, "mode": cfg.mode, "start_equity": cfg.equity, "equity": pf.equity(), "cash": float(pf.cash),
            "fees": float(pf.fees_total), "funding": float(pf.funding_total),
            "gross": pf.gross_exposure(), "net": pf.net_exposure(), "positions": positions, "orders": orders,
            "markets": markets, "connected": connected, "kill": system.risk.state.get("kill"),
            "safe_mode": system.oms.safe_mode, "halt": (halt or {}).get("reason"),
            "tf": cfg.strategy.tf, "next_decision_t": now - now % step + step,
            "daily_limit": cfg.risk.daily_dd_kill}


class LiveWriter:
    def __init__(self, data_dir: str, every_ms: int = 2000):
        self.dir, self.every = data_dir, every_ms
        self.last = 0

    def maybe_write(self, system, cfg, now: int, connected: bool, halt: Optional[dict]) -> bool:
        if now - self.last < self.every:
            return False
        self.last = now
        atomic_write_json(os.path.join(self.dir, "live.json"), snapshot(system, cfg, now, connected, halt))
        return True

    def equity(self, t: int, eq: float) -> None:
        with open(os.path.join(self.dir, "equity.jsonl"), "a") as f:
            f.write(json.dumps([t, round(eq, 4)]) + "\n")

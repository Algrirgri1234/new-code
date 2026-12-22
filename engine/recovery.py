"""Rebuild the engine's state after a crash or power cut: last snapshot + every journal record after it."""
from __future__ import annotations



from .core.events import Fill, OrderStatus, Side
from .core.num import D
from .core.portfolio import Portfolio

_TERMINAL = {st.value for st in OrderStatus if st.terminal}


def empty_state(equity: float) -> dict:
    return {"portfolio": Portfolio(cash=equity).to_dict(), "orders": {}, "algos": {}, "fills": [],
            "risk": {"day": None, "day_start_equity": None, "peak": None, "kill": None, "kill_until": 0},
            "last_bar_t": 0, "safe_mode": ""}


def apply_record(state: dict, rec: dict) -> None:
    kind, d = rec["kind"], rec["data"]
    if kind == "fill":
        if d["fill_id"] in set(state["fills"]):
            return
        pf = Portfolio.from_dict(state["portfolio"])
        pf.apply_fill(Fill(d["client_id"], d["symbol"], Side(d["side"]), d["qty"], d["px"], d["fee"], d["liq"], d["t"],
                           d["fill_id"]))
        state["portfolio"] = pf.to_dict()
        state["fills"].append(d["fill_id"])
        a = state["algos"].get(state["orders"].get(d["client_id"], {}).get("intent_id", ""))
        if a:
            a["done"] = str(D(a.get("done", 0)) + D(d["qty"]))
            a["notional"] = str(D(a.get("notional", 0)) + D(d["qty"]) * D(d["px"]))
            a["fees"] = str(D(a.get("fees", 0)) + D(d["fee"]))
    elif kind in ("order_new", "order_update"):
        state["orders"][d["client_id"]] = d
    elif kind == "order_sent":
        o = state["orders"].get(d["client_id"])
        if o and o.get("status") == OrderStatus.VALIDATED.value:
            o["status"] = OrderStatus.SENT.value
    elif kind == "safe_mode":
        state["safe_mode"] = d.get("reason", "") if d.get("on") else ""
    elif kind == "algo":
        state["algos"][d["intent_id"]] = d
    elif kind == "algo_done":
        a = state["algos"].get(d["intent_id"])
        if a:
            a["active"] = False
            a["child"] = None
    elif kind == "risk_state":
        state["risk"] = d
    elif kind == "funding":
        pf = Portfolio.from_dict(state["portfolio"])
        pf.apply_funding(d["symbol"], d["rate"], d["mark"])
        state["portfolio"] = pf.to_dict()
    elif kind == "position_fix":
        pf = Portfolio.from_dict(state["portfolio"])
        p = pf.pos(d["symbol"])
        p.qty = d["qty"]
        if d.get("avg_px"):
            p.avg_px = d["avg_px"]
        state["portfolio"] = pf.to_dict()
    elif kind == "bar":
        state["last_bar_t"] = max(state.get("last_bar_t", 0), d["t"])


def trim(state: dict, keep_fills: int = 20000) -> dict:
    """Keep snapshots small: drop finished orders/algos and old fill ids."""
    state["orders"] = {c: o for c, o in state["orders"].items() if o.get("status") not in _TERMINAL}
    state["algos"] = {i: a for i, a in state["algos"].items() if a.get("active")}
    state["fills"] = state["fills"][-keep_fills:]
    return state

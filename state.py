"""Bankroll, open position and trade history, saved to state.json after every change."""
import json
import os


class State:
    def __init__(self, path, start_balance):
        self.path = path
        self.s = {
            "start_balance": start_balance,
            "bankroll": start_balance,
            "trades": 0, "wins": 0, "losses": 0,
            "fees_paid": 0.0,
            "position": None,
            "last_trade": None,
            "events": [],
            "equity": [],
            "halted": False,
            "signals_read": 0,
            "session": None,     # {"start_ts", "start_bankroll", "trades", "wins", "losses"}
        }
        if os.path.exists(path):
            try:
                with open(path) as f:
                    self.s.update(json.load(f))
            except Exception:
                pass

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.s, f, indent=1)
        os.replace(tmp, self.path)

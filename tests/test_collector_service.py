"""The collector service end to end with the exchange replaced by fakes (no network)."""
import os

import engine.collector as svc
from engine.config import EngineCfg
from engine.data.replay import quality

NOW = [1_766_447_000_000]                 # 2025-12-22 23:43 UTC


class FakeREST:
    def __init__(self, coins, *a, **k):
        self.coins = coins

    def meta(self):
        return {c: {} for c in self.coins.values() if c != "xyz:CL"}      # CL "not listed"

    def _post(self, body):
        start, end = body["req"]["startTime"], body["req"]["endTime"]
        t0 = start - start % 60_000
        return [{"t": t, "o": "1", "h": "1", "l": "1", "c": "1", "v": "1"} for t in range(t0, end, 60_000)]


class FakeWS:
    def __init__(self, coins, tf, out, *a, **k):
        self.out = out

    def start(self):
        pass

    def stop(self):
        pass


def test_service_records_reports_and_rolls_over(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "HyperliquidREST", FakeREST)
    monkeypatch.setattr(svc, "HyperliquidWS", FakeWS)
    monkeypatch.setattr(svc, "_now", lambda: NOW[0])
    sent = []
    cfg = EngineCfg()
    cfg.data_dir, cfg.markets, cfg.telegram_token = str(tmp_path), ["BTC", "CL"], ""
    s = svc.Service(cfg)
    s.alerts._send = sent.append
    assert list(s.coins) == ["BTC"]                          # unlisted market skipped
    for i in range(30):
        NOW[0] += 2000
        b = {"coin": "BTC", "time": NOW[0] - 20, "levels": [[{"px": "100", "sz": "1", "n": 1}],
                                                            [{"px": "100.1", "sz": "1", "n": 1}]]}
        s.q.put(("raw", "l2Book", b, NOW[0]))
        s.q.put(("raw", "trades", [{"coin": "BTC", "side": "B", "px": "100", "sz": "1", "time": NOW[0], "tid": i}], NOW[0]))
        s.tick()
    NOW[0] += 86_400_000                                      # next day -> yesterday's report
    s.tick()
    root = os.path.join(str(tmp_path), "md")
    q = quality(root, "2025-12-22")["BTC"]
    assert q["book5"] == 30 and q["trades"] == 30
    d = os.path.join(root, "2025-12-22")
    assert os.path.exists(os.path.join(d, "BTC.candles.jsonl")) or os.path.exists(os.path.join(d, "BTC.candles.jsonl.gz"))
    assert any("data report 2025-12-22" in t for t in sent)

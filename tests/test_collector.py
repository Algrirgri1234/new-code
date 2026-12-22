import gzip
import os

import pytest

from engine.data.collector import Collector
from engine.data.replay import events, quality, replay
from engine.data.store import DayFiles, read_lines

DAY0 = 1_766_361_600_000          # 2025-12-22 00:00 UTC
NAMES = {"BTC": "BTC", "xyz:NVDA": "NVDA"}


def book_msg(coin, t, bid=100.0, ask=100.1, levels=25):
    return {"coin": coin, "time": t,
            "levels": [[{"px": str(bid - i * 0.1), "sz": "1.5", "n": 2} for i in range(levels)],
                       [{"px": str(ask + i * 0.1), "sz": "2.0", "n": 3} for i in range(levels)]]}


def trade(coin, t, tid, px=100.05, side="B"):
    return {"coin": coin, "side": side, "px": str(px), "sz": "0.3", "time": t, "tid": tid, "hash": "0x", "users": ["a", "b"]}


@pytest.fixture
def col(tmp_path):
    files = DayFiles(str(tmp_path / "md"))
    alerts = []
    c = Collector(files, NAMES, book_levels=20, book_every_ms=1000, silence_ms=60_000,
                  alert=lambda lvl, text, key: alerts.append((lvl, text)))
    c.alerts = alerts
    return c


def test_books_are_throttled_trimmed_and_timestamped(col, tmp_path):
    for i in range(10):                                   # 10 updates in 0.9s -> one snapshot
        col.on_message("l2Book", book_msg("BTC", DAY0 + i * 100 - 40), DAY0 + i * 100)
    col.on_message("l2Book", book_msg("BTC", DAY0 + 1000), DAY0 + 1050)
    col.files.flush()
    rows = list(read_lines(str(tmp_path / "md" / "2025-12-22" / "BTC.book.jsonl")))
    assert len(rows) == 2
    assert len(rows[0]["b"]) == 20 and len(rows[0]["a"]) == 20      # top 20 levels kept
    assert rows[0]["rt"] - rows[0]["t"] == 40                     # receive delay kept for research


def test_trades_dedup_and_no_user_addresses(col, tmp_path):
    msgs = [trade("BTC", DAY0 + 5, 1), trade("BTC", DAY0 + 6, 2, side="A")]
    col.on_message("trades", msgs, DAY0 + 10)
    col.on_message("trades", msgs, DAY0 + 5000)                   # re-sent after a reconnect
    col.files.flush()
    rows = list(read_lines(str(tmp_path / "md" / "2025-12-22" / "BTC.trades.jsonl")))
    assert [r["tid"] for r in rows] == [1, 2]
    assert rows[1]["side"] == "sell" and "users" not in rows[0]


def test_bad_and_crossed_books_are_not_recorded(col, tmp_path):
    col.on_message("l2Book", {"coin": "BTC", "time": DAY0, "levels": [[], []]}, DAY0)
    col.on_message("l2Book", book_msg("BTC", DAY0 + 2000, bid=101, ask=100.5), DAY0 + 2000)
    col.files.flush()
    assert not os.path.exists(tmp_path / "md" / "2025-12-22" / "BTC.book.jsonl")
    kinds = [e["type"] for e in events(str(tmp_path / "md"), "2025-12-22")]
    assert "bad_book" in kinds and "crossed_book" in kinds


def test_disconnect_and_silence_become_gaps(col, tmp_path):
    col.on_message("l2Book", book_msg("BTC", DAY0), DAY0)
    col.on_status("disconnected", DAY0 + 1000)
    col.check(DAY0 + 200_000, ["BTC"])                            # down > 2 min -> alert
    col.on_status("connected", DAY0 + 301_000)
    col.on_message("l2Book", book_msg("NVDA" and "xyz:NVDA", DAY0 + 301_500), DAY0 + 301_500)
    col.check(DAY0 + 400_000, ["BTC", "NVDA"])                    # BTC silent since DAY0
    col.on_message("l2Book", book_msg("BTC", DAY0 + 410_000), DAY0 + 410_000)
    gaps = [e for e in events(str(tmp_path / "md"), "2025-12-22") if e["type"] == "gap"]
    assert any(g["kind"] == "ws_down" and g["seconds"] == 300.0 for g in gaps)
    assert any(g["kind"] == "silent" and g["market"] == "BTC" for g in gaps)
    assert any(lvl == "error" for lvl, _ in col.alerts)


def test_day_rollover_and_replay_order(col, tmp_path):
    col.on_message("l2Book", book_msg("BTC", DAY0 + 86_399_000), DAY0 + 86_399_500)
    col.on_message("trades", [trade("xyz:NVDA", DAY0 + 86_399_700, 7)], DAY0 + 86_399_800)
    col.on_message("l2Book", book_msg("BTC", DAY0 + 86_400_500), DAY0 + 86_400_600)   # next day
    col.files.flush()
    root = str(tmp_path / "md")
    assert sorted(os.listdir(root)) == ["2025-12-22", "2025-12-23"]
    seq = [(rt, m, k) for rt, m, k, _ in replay(root, "2025-12-22")]
    assert seq == [(DAY0 + 86_399_500, "BTC", "book"), (DAY0 + 86_399_800, "NVDA", "trades")]


def test_crash_mid_line_then_restart_keeps_everything(col, tmp_path):
    for i in range(5):
        col.on_message("l2Book", book_msg("BTC", DAY0 + i * 2000), DAY0 + i * 2000)
    col.files.close()
    p = tmp_path / "md" / "2025-12-22" / "BTC.book.jsonl"
    p.write_bytes(p.read_bytes()[:-7])                          # power cut in the middle of a line
    files2 = DayFiles(str(tmp_path / "md"))                     # restart, same day
    c2 = Collector(files2, NAMES, book_every_ms=1000)
    for i in range(5, 7):
        c2.on_message("l2Book", book_msg("BTC", DAY0 + i * 2000), DAY0 + i * 2000)
    files2.flush()
    rows = list(read_lines(str(p)))
    assert [r["rt"] for r in rows] == [DAY0 + i * 2000 for i in (0, 1, 2, 3, 5, 6)]   # only the torn one lost


def test_finished_days_are_compressed_and_still_readable(col, tmp_path):
    for i in range(0, 120, 2):
        col.on_message("l2Book", book_msg("BTC", DAY0 + i * 1000), DAY0 + i * 1000)
    col.files.close()
    root = str(tmp_path / "md")
    before = quality(root, "2025-12-22")["BTC"]
    col.files.compress_old("2025-12-23", wait=True)
    names = os.listdir(os.path.join(root, "2025-12-22"))
    assert "BTC.book.parquet" in names and "BTC.book.jsonl" not in names      # columnar
    assert "events.jsonl.gz" in names or "events.jsonl" not in names
    assert quality(root, "2025-12-22")["BTC"] == before                      # same numbers from Parquet
    assert len(list(replay(root, "2025-12-22"))) == 60


def test_gzip_when_pyarrow_is_missing(col, tmp_path, monkeypatch):
    from engine.data import columnar
    monkeypatch.setattr(columnar, "available", lambda: False)
    for i in range(0, 20, 2):
        col.on_message("l2Book", book_msg("BTC", DAY0 + i * 1000), DAY0 + i * 1000)
    col.files.close()
    root = str(tmp_path / "md")
    col.files.compress_old("2025-12-23", wait=True)
    assert "BTC.book.jsonl.gz" in os.listdir(os.path.join(root, "2025-12-22"))
    assert len(list(replay(root, "2025-12-22"))) == 10


def test_parquet_conversion_keeps_json_on_failure(tmp_path, monkeypatch):
    from engine.data import columnar
    p = tmp_path / "X.trades.jsonl"
    p.write_text('{"t":1,"rt":2,"px":1.5,"sz":2.0,"side":"buy","tid":7}\n{"t":2,"rt":3,"px":1.6')   # torn tail
    assert columnar.convert(str(p)) == 1 and not p.exists()
    assert list(columnar.read(str(tmp_path / "X.trades.parquet")))[0]["tid"] == 7
    q = tmp_path / "Y.trades.jsonl"
    q.write_text('{"t":1,"rt":2,"px":1.5}\n')
    import pyarrow.parquet as pq
    monkeypatch.setattr(pq.ParquetFile, "metadata", property(lambda self: type("M", (), {"num_rows": 99})()))
    with pytest.raises(RuntimeError):
        columnar.convert(str(q))
    assert q.exists() and not (tmp_path / "Y.trades.parquet").exists()     # nothing lost, nothing half-written


def test_candles_written_once(col, tmp_path):
    have = set()
    rows = [{"t": DAY0 + i * 60_000, "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "10"} for i in range(5)]
    assert col.record_candles("BTC", rows, DAY0 + 400_000, have) == 5
    assert col.record_candles("BTC", rows, DAY0 + 500_000, have) == 0


def test_prune_keeps_today_and_drops_oldest(tmp_path):
    files = DayFiles(str(tmp_path / "md"))
    for d in ("2025-12-18", "2025-12-19", "2025-12-20", "2025-12-21", "2025-12-22"):
        os.makedirs(tmp_path / "md" / d)
    removed = files.prune(keep_days=3, min_free_bytes=0, today="2025-12-22")
    assert removed == ["2025-12-18", "2025-12-19"]
    removed = files.prune(keep_days=99, min_free_bytes=10**18, today="2025-12-22")   # "disk full"
    assert removed == ["2025-12-20", "2025-12-21"] and files.days() == ["2025-12-22"]


def test_quality_report(col, tmp_path):
    for i in range(0, 600, 2):                                    # 10 minutes, a book every 2 s
        col.on_message("l2Book", book_msg("BTC", DAY0 + i * 1000), DAY0 + i * 1000 + 30)
    col.files.flush()
    q = quality(str(tmp_path / "md"), "2025-12-22")["BTC"]
    assert q["books"] == 300 and q["coverage"] == 1.0
    assert q["spread_bps_median"] == pytest.approx(10.0, rel=0.01) and q["max_delay_ms"] == 30


def test_fast_book_deep_book_and_bbo_are_separate_streams(tmp_path):
    files = DayFiles(str(tmp_path / "md"))
    c = Collector(files, NAMES)                                   # default: keep every snapshot
    for i in range(4):
        c.on_message("l2Book", book_msg("BTC", DAY0 + i * 500, levels=5), DAY0 + i * 500 + 20)
    c.on_message("l2Book", book_msg("BTC", DAY0 + 2000, levels=20), DAY0 + 2050)
    c.on_message("bbo", {"coin": "BTC", "time": DAY0 + 10, "bbo": [{"px": "100", "sz": "2", "n": 1},
                                                                  {"px": "100.2", "sz": "1", "n": 1}]}, DAY0 + 30)
    c.on_message("bbo", {"coin": "BTC", "time": DAY0 + 11, "bbo": [None, {"px": "100.2", "sz": "1", "n": 1}]}, DAY0 + 31)
    files.flush()
    q = quality(str(tmp_path / "md"), "2025-12-22")["BTC"]
    assert (q["book5"], q["books"], q["bbo"]) == (4, 1, 1)
    assert q["spread_bps_median"] == pytest.approx(20.0, rel=0.01)   # from the bbo feed


# ---------------------------------------------------------------- Phase 2: integrity checks
from engine.data.bookcheck import BookChecker, FrozenDetector, OrderGuard


def bbo_msg(coin, t, bid, ask):
    return {"coin": coin, "time": t, "bbo": [{"px": str(bid), "sz": "1", "n": 1}, {"px": str(ask), "sz": "1", "n": 1}]}


def test_out_of_order_messages_are_dropped(col, tmp_path):
    col.on_message("bbo", bbo_msg("BTC", DAY0 + 2000, 100, 101), DAY0 + 2010)
    col.on_message("bbo", bbo_msg("BTC", DAY0 + 1000, 99, 100), DAY0 + 2020)      # older than the last one
    col.files.flush()
    q = quality(str(tmp_path / "md"), "2025-12-22")["BTC"]
    assert q["bbo"] == 1
    assert any(e["type"] == "out_of_order" for e in events(str(tmp_path / "md"), "2025-12-22"))


def test_rest_snapshot_is_compared_at_the_same_exchange_time():
    seen = []
    ck = BookChecker(lambda m, r, i: seen.append(r))
    ck.on_ws("BTC", 1000, 100.0, 101.0)
    ck.on_ws("BTC", 2000, 100.5, 101.5)
    assert ck.on_rest("BTC", 2500, 100.5, 101.5) == []          # websocket not past 2500 yet: pending
    assert ck.on_ws("BTC", 3000, 102.0, 103.0) == ["match"]     # state at 2500 was (100.5, 101.5)
    assert ck.on_rest("BTC", 1500, 100.0, 101.0) == ["match"]   # state at 1500 was the first quote
    assert ck.on_rest("BTC", 2999, 100.4, 101.5) == ["mismatch"]
    assert ck.on_rest("BTC", 500, 1.0, 2.0) == ["skipped"]      # before our history: can't judge, no false alarm
    for _ in range(2):
        ck.on_rest("BTC", 2999, 1.0, 2.0)
    assert ck.needs_resync("BTC")
    ck.resynced("BTC")
    assert not ck.needs_resync("BTC")


def test_stale_and_frozen_feeds_are_flagged(col, tmp_path):
    alerts = []
    col.alert = lambda level, text, key: alerts.append(key)
    t = DAY0
    for i in range(10):
        col.on_message("l2Book", book_msg("BTC", t + i * 500, levels=5), t + i * 500)
    col.check(t + 4_500 + 5_000, ["BTC"])
    assert "stale" not in alerts
    col.check(t + 4_500 + 11_000, ["BTC"])                      # 11 s without the 5-level book
    assert "stale" in alerts
    # the same book for 2 minutes while trades print
    for i in range(300):
        col.on_message("l2Book", book_msg("BTC", t + 20_000 + i * 500, levels=5), t + 20_000 + i * 500)
        if i % 50 == 0:
            col.on_message("trades", [{"coin": "BTC", "time": t + 20_000 + i * 500, "px": "100", "sz": "1",
                                       "side": "B", "tid": 9000 + i}], t + 20_000 + i * 500)
    col.check(t + 20_000 + 150_000, ["BTC"])
    assert "frozen" in alerts
    assert any(e["type"] == "frozen_book" for e in events(str(tmp_path / "md"), "2025-12-22"))

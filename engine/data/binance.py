"""Binance USDT-M history for research: candles going back years, funding rates, contract specs.
Downloads are paged and cached on disk, so a second run is instant and offline."""
from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Dict, List, Optional, Tuple

import requests

from ..core.events import TF_MS, Bar
from ..core.instruments import Instrument

log = logging.getLogger("engine.data.binance")
BASE = "https://fapi.binance.com"


class BinanceHistory:
    def __init__(self, cache_dir: str, base: str = BASE, timeout: float = 15.0):
        self.cache_dir, self.base, self.timeout = cache_dir, base, timeout
        os.makedirs(cache_dir, exist_ok=True)
        self.s = requests.Session()
        self._info = None

    def _get(self, path: str, params: dict):
        for attempt in range(5):
            try:
                r = self.s.get(self.base + path, params=params, timeout=self.timeout)
                if r.status_code in (418, 429):
                    raise requests.HTTPError(f"rate limited ({r.status_code})")
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError) as e:
                if attempt == 4:
                    raise
                wait = 1.0 * 2 ** attempt + random.random()
                log.warning("binance %s failed (%s), retry in %.1fs", path, e, wait)
                time.sleep(wait)

    def exchange_info(self) -> Dict[str, dict]:
        if self._info is None:
            path = os.path.join(self.cache_dir, "exchange_info.json")
            if os.path.exists(path) and time.time() - os.path.getmtime(path) < 86400:
                with open(path) as f:
                    self._info = json.load(f)
            else:
                d = self._get("/fapi/v1/exchangeInfo", {})
                self._info = {s["symbol"]: s for s in d.get("symbols", [])}
                with open(path, "w") as f:
                    json.dump(self._info, f)
        return self._info

    def instrument(self, name: str, symbol: str, sector: str) -> Optional[Instrument]:
        s = self.exchange_info().get(symbol)
        if not s:
            return None
        f = {x["filterType"]: x for x in s.get("filters", [])}
        return Instrument(symbol=name, tick_size=float(f.get("PRICE_FILTER", {}).get("tickSize", 0) or 0),
                          lot_size=float(f.get("LOT_SIZE", {}).get("stepSize", 0.001) or 0.001),
                          min_qty=float(f.get("LOT_SIZE", {}).get("minQty", 0) or 0),
                          min_notional=float(f.get("MIN_NOTIONAL", {}).get("notional", 5) or 5),
                          max_leverage=20, sector=sector)

    def _cache(self, symbol: str, kind: str) -> str:
        return os.path.join(self.cache_dir, f"{symbol}_{kind}.json")

    def candles(self, name: str, symbol: str, tf: str, start: int, end: int) -> List[Bar]:
        step = TF_MS[tf]
        path = self._cache(symbol, tf)
        have: Dict[int, list] = {}
        if os.path.exists(path):
            with open(path) as f:
                have = {r[0]: r for r in json.load(f)}
        first_listed = None
        if not have or min(have) > start or max(have) < end - 2 * step:
            since = start if not have or min(have) > start else max(have) + step
            while since < end:
                rows = self._get("/fapi/v1/klines", {"symbol": symbol, "interval": tf, "startTime": since,
                                                     "endTime": end - 1, "limit": 1500})
                if not rows:
                    break
                for r in rows:
                    have[int(r[0])] = [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])]
                first_listed = first_listed or int(rows[0][0])
                nxt = int(rows[-1][0]) + step
                if nxt <= since:
                    break
                since = nxt
            with open(path, "w") as f:
                json.dump([have[t] for t in sorted(have)], f)
        now = int(time.time() * 1000)
        return [Bar(name, tf, t, r[1], r[2], r[3], r[4], r[5], closed=t + step <= now, source="binance")
                for t, r in sorted(have.items()) if start <= t < end]

    def funding(self, symbol: str, start: int, end: int) -> List[Tuple[int, float]]:
        """(time, rate per funding period) — longs pay a positive rate."""
        path = self._cache(symbol, "funding")
        have: Dict[int, float] = {}
        if os.path.exists(path):
            with open(path) as f:
                have = {int(k): v for k, v in json.load(f).items()}
        if not have or min(have) > start + 86_400_000 or max(have) < end - 86_400_000:
            since = start
            while since < end:
                rows = self._get("/fapi/v1/fundingRate", {"symbol": symbol, "startTime": since, "endTime": end, "limit": 1000})
                if not rows:
                    break
                for r in rows:
                    have[int(r["fundingTime"])] = float(r["fundingRate"])
                nxt = int(rows[-1]["fundingTime"]) + 1
                if nxt <= since or len(rows) < 1000:
                    break
                since = nxt
            with open(path, "w") as f:
                json.dump({str(k): v for k, v in have.items()}, f)
        return sorted((t, r) for t, r in have.items() if start <= t < end)

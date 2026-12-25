"""Throttled, cached client for Kalshi's *public* market-data endpoints.

No API key is needed for anything in this module: events, markets, series and
candlesticks are all public. Order placement lives elsewhere and is gated.

Kalshi's current API returns prices as decimal-dollar strings
(``yes_bid_dollars: "0.4300"``) and sizes as fixed-point strings
(``volume_fp: "1234.00"``). The helpers ``dollars`` and ``fp`` parse both, and
fall back to the legacy integer-cents fields if those ever reappear.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Iterator, Optional

import requests

log = logging.getLogger("statarb.api")

BASE = "https://api.elections.kalshi.com/trade-api/v2"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache" / "statarb"


def dollars(m: dict, key: str) -> Optional[float]:
    """Read a price in dollars. ``key`` is the bare name, e.g. 'yes_bid'."""
    v = m.get(f"{key}_dollars")
    if v not in (None, ""):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    v = m.get(key)  # legacy: integer cents
    if isinstance(v, (int, float)):
        return v / 100.0
    return None


def fp(m: dict, key: str) -> float:
    """Read a fixed-point quantity (volume, open interest, size)."""
    v = m.get(f"{key}_fp", m.get(key))
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


class PublicClient:
    """Rate-limited GET client with an optional on-disk response cache.

    ``min_interval`` is the minimum spacing between requests in seconds.
    Kalshi's basic tier allows ~20 reads/s, but shared egress IPs hit 429s far
    sooner, so the default is conservative and 429s back off exponentially.
    """

    def __init__(self, min_interval: float = 0.35, cache_ttl: float = 0.0,
                 max_retries: int = 16, base: str = BASE):
        self.base = base
        self.base_interval = min_interval
        self.min_interval = min_interval
        self.max_interval = 5.0
        self.cache_ttl = cache_ttl
        self.max_retries = max_retries
        self._last = 0.0
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json",
                                     "User-Agent": "kalshi-statarb-scanner/0.1"})
        self.n_requests = 0

    # -- cache -------------------------------------------------------------
    def _cache_path(self, path: str, params: dict | None) -> Path:
        key = path + "?" + json.dumps(params or {}, sort_keys=True)
        h = hashlib.sha1(key.encode()).hexdigest()[:20]
        return CACHE_DIR / f"{h}.json"

    def get(self, path: str, params: dict | None = None,
            cache_ttl: Optional[float] = None) -> Any:
        ttl = self.cache_ttl if cache_ttl is None else cache_ttl
        cp = self._cache_path(path, params)
        if ttl > 0 and cp.exists() and time.time() - cp.stat().st_mtime < ttl:
            return json.loads(cp.read_text())

        url = self.base + path
        delay = 2.0
        for attempt in range(self.max_retries):
            wait = self._last + self.min_interval - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            self.n_requests += 1
            try:
                r = self.session.get(url, params=params, timeout=30)
            except requests.RequestException as e:
                log.warning("network error on %s: %s (retry in %.0fs)", path, e, delay)
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if r.status_code == 429:
                    # Adaptive pacing: slow down for every later request too.
                    self.min_interval = min(self.min_interval * 1.5, self.max_interval)
                sleep_for = delay + random.uniform(0, delay / 2)
                log.info("%d on %s; backing off %.1fs (pace now %.2fs)",
                         r.status_code, path, sleep_for, self.min_interval)
                time.sleep(sleep_for)
                delay = min(delay * 2, 60)
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Kalshi {r.status_code} on {path}: {r.text[:300]}")
            data = r.json()
            # ...and speed back up slowly while requests succeed.
            self.min_interval = max(self.base_interval, self.min_interval * 0.97)
            if ttl > 0:
                cp.parent.mkdir(parents=True, exist_ok=True)
                cp.write_text(json.dumps(data))
            return data
        raise RuntimeError(f"Kalshi: gave up on {path} after {self.max_retries} tries")

    def paginate(self, path: str, item_key: str, params: dict | None = None,
                 max_pages: int = 10_000, cache_ttl: Optional[float] = None
                 ) -> Iterator[dict]:
        params = dict(params or {})
        for _ in range(max_pages):
            data = self.get(path, params, cache_ttl=cache_ttl)
            yield from data.get(item_key, []) or []
            cursor = data.get("cursor")
            if not cursor:
                return
            params["cursor"] = cursor

    # -- endpoints ---------------------------------------------------------
    def series(self, cache_ttl: float = 86_400) -> list[dict]:
        return list(self.paginate("/series", "series", {"limit": 1000},
                                  cache_ttl=cache_ttl))

    def open_events(self, cache_ttl: Optional[float] = None) -> Iterator[dict]:
        """All open events, each with its markets nested under 'markets'."""
        yield from self.paginate("/events", "events",
                                 {"limit": 200, "status": "open",
                                  "with_nested_markets": "true"},
                                 cache_ttl=cache_ttl)

    def candlesticks(self, tickers: list[str], start_ts: int, end_ts: int,
                     period_minutes: int = 60, cache_ttl: Optional[float] = None
                     ) -> dict[str, list[dict]]:
        """Batch candlesticks: {ticker: [candle, ...]}.

        period_minutes must be 1, 60 or 1440.
        """
        out: dict[str, list[dict]] = {}
        if not tickers:
            return out
        data = self.get("/markets/candlesticks",
                        {"market_tickers": ",".join(tickers),
                         "start_ts": int(start_ts), "end_ts": int(end_ts),
                         "period_interval": period_minutes},
                        cache_ttl=cache_ttl)
        for m in data.get("markets", []) or []:
            t = m.get("market_ticker") or m.get("ticker")
            if t:
                out[t] = m.get("candlesticks", []) or []
        # Some responses may omit the ticker field; fall back to positional order
        if not out and data.get("markets"):
            for t, m in zip(tickers, data["markets"]):
                out[t] = m.get("candlesticks", []) or []
        return out

    def market_candlesticks(self, series_ticker: str, ticker: str, start_ts: int,
                            end_ts: int, period_minutes: int = 60,
                            cache_ttl: Optional[float] = None) -> list[dict]:
        data = self.get(f"/series/{series_ticker}/markets/{ticker}/candlesticks",
                        {"start_ts": int(start_ts), "end_ts": int(end_ts),
                         "period_interval": period_minutes}, cache_ttl=cache_ttl)
        return data.get("candlesticks", []) or []

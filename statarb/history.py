"""Price history: batch candlesticks -> aligned hourly (or minute) mid panels."""
from __future__ import annotations

import logging
from typing import Iterable, Optional

import numpy as np
import pandas as pd

from .api import PublicClient, dollars

log = logging.getLogger("statarb.history")

MAX_TICKERS = 100        # Kalshi: max markets per /markets/candlesticks call
MAX_CANDLES = 10_000     # Kalshi: max (markets x periods) *requested* per call


def batch_size(start_ts: int, end_ts: int, period_minutes: int) -> int:
    periods = max(1, (int(end_ts) - int(start_ts)) // (period_minutes * 60) + 1)
    return max(1, min(MAX_TICKERS, MAX_CANDLES // periods))


def candle_mid(c: dict) -> Optional[float]:
    """Mid of the closing quote; falls back to the last trade price.

    Returns None for an empty book (no bid and no ask below $1).
    """
    bid = dollars(c.get("yes_bid") or {}, "close")
    ask = dollars(c.get("yes_ask") or {}, "close")
    if bid is not None and ask is not None and 0 < bid <= ask < 1:
        return (bid + ask) / 2
    return dollars(c.get("price") or {}, "close")


def fetch_candles(client: PublicClient, tickers: Iterable[str], start_ts: int,
                  end_ts: int, period_minutes: int = 60,
                  cache_ttl: Optional[float] = None) -> dict[str, list[dict]]:
    tickers = list(dict.fromkeys(tickers))
    out: dict[str, list[dict]] = {}
    n = batch_size(start_ts, end_ts, period_minutes)
    for i in range(0, len(tickers), n):
        chunk = tickers[i:i + n]
        try:
            out.update(client.candlesticks(chunk, start_ts, end_ts, period_minutes,
                                           cache_ttl=cache_ttl))
        except RuntimeError as e:
            log.warning("candles batch %d failed (%s); falling back per market", i, e)
            for t in chunk:
                try:
                    out.update(client.candlesticks([t], start_ts, end_ts, period_minutes,
                                                   cache_ttl=cache_ttl))
                except RuntimeError as e2:  # noqa: PERF203
                    log.warning("  %s: %s", t, e2)
        if (i // n) % 20 == 19:
            log.info("candles: %d/%d markets", min(i + n, len(tickers)), len(tickers))
    return out


def mid_panel(candles: dict[str, list[dict]], start_ts: int, end_ts: int,
              period_minutes: int = 60) -> pd.DataFrame:
    """DataFrame indexed by period end (UTC), one column of mids per ticker.

    Kalshi omits periods with no change, so values are forward-filled; cells
    before a market's first candle stay NaN.
    """
    step = period_minutes * 60
    first = (int(start_ts) // step + 1) * step
    idx = pd.to_datetime(np.arange(first, int(end_ts) + 1, step), unit="s", utc=True)
    cols = {}
    for t, cs in candles.items():
        pts = {}
        for c in cs:
            mid = candle_mid(c)
            ts = c.get("end_period_ts")
            if mid is not None and ts is not None:
                pts[pd.Timestamp(int(ts), unit="s", tz="UTC")] = mid
        if pts:
            s = pd.Series(pts).sort_index()
            cols[t] = s.reindex(s.index.union(idx)).ffill().reindex(idx)
    return pd.DataFrame(cols, index=idx)


def quote_panels(candles: dict[str, list[dict]], start_ts: int, end_ts: int,
                 period_minutes: int = 60) -> dict[str, pd.DataFrame]:
    """{'bid', 'ask', 'mid'} panels of closing quotes, forward-filled.

    An empty side is recorded as bid 0 / ask 1, which is what you would
    actually trade against: no exit through a missing bid.
    """
    step = period_minutes * 60
    first = (int(start_ts) // step + 1) * step
    idx = pd.to_datetime(np.arange(first, int(end_ts) + 1, step), unit="s", utc=True)
    out = {"bid": {}, "ask": {}, "mid": {}}
    for t, cs in candles.items():
        b, a, m = {}, {}, {}
        for c in cs:
            ts = c.get("end_period_ts")
            if ts is None:
                continue
            k = pd.Timestamp(int(ts), unit="s", tz="UTC")
            bid = dollars(c.get("yes_bid") or {}, "close")
            ask = dollars(c.get("yes_ask") or {}, "close")
            if bid is not None:
                b[k] = bid
            if ask is not None:
                a[k] = ask if ask > 0 else 1.0
            mid = candle_mid(c)
            if mid is not None:
                m[k] = mid
        for name, pts in (("bid", b), ("ask", a), ("mid", m)):
            if pts:
                ser = pd.Series(pts).sort_index()
                out[name][t] = ser.reindex(ser.index.union(idx)).ffill().reindex(idx)
    return {k: pd.DataFrame(v, index=idx) for k, v in out.items()}


def logit(p, eps: float = 0.01):
    p = np.clip(np.asarray(p, dtype=float), eps, 1 - eps)
    return np.log(p / (1 - p))


def sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.asarray(x, dtype=float)))


def value_at(panel: pd.DataFrame, ticker: str, ts: pd.Timestamp) -> Optional[float]:
    """Last known mid at or before ts."""
    if ticker not in panel.columns:
        return None
    s = panel[ticker].loc[:ts].dropna()
    return float(s.iloc[-1]) if len(s) else None

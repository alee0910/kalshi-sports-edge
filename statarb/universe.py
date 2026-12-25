"""Build the tradable universe: every open Kalshi market outside excluded
categories (default: Companies), flattened to one row per market.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, asdict
from typing import Iterable, Optional

from .api import PublicClient, dollars, fp

log = logging.getLogger("statarb.universe")

DEFAULT_EXCLUDE = ("Companies",)


@dataclass
class Market:
    ticker: str
    event_ticker: str
    series_ticker: str
    category: str
    event_title: str
    event_sub_title: str
    title: str
    yes_sub_title: str
    mutually_exclusive: bool
    yes_bid: Optional[float]
    yes_ask: Optional[float]
    last_price: Optional[float]
    volume: float
    volume_24h: float
    open_interest: float
    close_time: str
    strike_type: str = ""
    floor_strike: Optional[float] = None
    cap_strike: Optional[float] = None
    tags: tuple = field(default_factory=tuple)
    yes_bid_size: float = 0.0
    yes_ask_size: float = 0.0

    @property
    def mid(self) -> Optional[float]:
        if self.yes_bid is not None and self.yes_ask is not None and self.yes_ask > 0:
            return (self.yes_bid + self.yes_ask) / 2
        return self.last_price

    @property
    def spread(self) -> Optional[float]:
        if self.yes_bid is None or self.yes_ask is None or self.yes_ask <= 0:
            return None
        return self.yes_ask - self.yes_bid

    @property
    def label(self) -> str:
        """Human label, e.g. 'World Series :: Los Angeles D'."""
        sub = self.yes_sub_title or self.title
        return f"{self.event_title} :: {sub}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["mid"] = self.mid
        d["spread"] = self.spread
        return d


def _num(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def market_from_json(m: dict, ev: dict, tags: Iterable[str] = ()) -> Market:
    return Market(
        ticker=m.get("ticker", ""),
        event_ticker=ev.get("event_ticker", m.get("event_ticker", "")),
        series_ticker=ev.get("series_ticker", ""),
        category=ev.get("category", "") or "",
        event_title=ev.get("title", "") or "",
        event_sub_title=ev.get("sub_title", "") or "",
        title=m.get("title", "") or "",
        yes_sub_title=m.get("yes_sub_title", "") or "",
        mutually_exclusive=bool(ev.get("mutually_exclusive", False)),
        yes_bid=dollars(m, "yes_bid"),
        yes_ask=dollars(m, "yes_ask"),
        last_price=dollars(m, "last_price"),
        volume=fp(m, "volume"),
        volume_24h=fp(m, "volume_24h"),
        open_interest=fp(m, "open_interest"),
        close_time=m.get("close_time", "") or "",
        strike_type=m.get("strike_type", "") or "",
        floor_strike=_num(m.get("floor_strike")),
        cap_strike=_num(m.get("cap_strike")),
        tags=tuple(tags or ()),
        yes_bid_size=fp(m, "yes_bid_size"),
        yes_ask_size=fp(m, "yes_ask_size"),
    )


def load_universe(client: PublicClient,
                  exclude_categories: Iterable[str] = DEFAULT_EXCLUDE,
                  include_categories: Optional[Iterable[str]] = None,
                  cache_ttl: float = 900) -> list[Market]:
    """Fetch every open market, minus excluded categories.

    A market is excluded if the category appears as its event's category OR
    in its series' category list or tags. Kalshi files many company markets
    (CEO succession, M&A, earnings-call mentions) under Financials or
    Mentions while also tagging the series "Companies"; matching only the
    event category would leak ~9k of them.

    ``cache_ttl`` caches raw pages on disk so re-runs within 15 min are free.
    """
    excl = {c.lower() for c in exclude_categories}
    incl = {c.lower() for c in include_categories} if include_categories else None
    series_tags: dict[str, tuple] = {}
    series_labels: dict[str, set] = {}
    try:
        for s in client.series():
            series_tags[s["ticker"]] = tuple(s.get("tags") or ())
            series_labels[s["ticker"]] = {x.lower() for x in
                                          (s.get("categories") or []) + (s.get("tags") or [])
                                          + [s.get("category") or ""] if x}
    except Exception as e:  # noqa: BLE001
        if excl:
            # Without series metadata we would silently leak excluded markets.
            raise RuntimeError(f"could not load series metadata for exclusions: {e}") from e
        log.warning("could not load series tags: %s", e)

    out: list[Market] = []
    n_events = 0
    for ev in client.open_events(cache_ttl=cache_ttl):
        n_events += 1
        cat = (ev.get("category") or "").lower()
        labels = series_labels.get(ev.get("series_ticker", ""), set()) | {cat}
        if labels & excl or (incl is not None and cat not in incl):
            continue
        tags = series_tags.get(ev.get("series_ticker", ""), ())
        for m in ev.get("markets", []) or []:
            if m.get("status") not in (None, "active", "open"):
                continue
            if m.get("market_type", "binary") != "binary":
                continue
            out.append(market_from_json(m, ev, tags))
    log.info("universe: %d events scanned, %d markets kept", n_events, len(out))
    return out


def liquid(markets: Iterable[Market], min_volume_24h: float = 0,
           min_open_interest: float = 100, max_spread: float = 0.10,
           min_price: float = 0.02, max_price: float = 0.98) -> list[Market]:
    """Markets with a real two-sided quote worth trading against."""
    keep = []
    for m in markets:
        if m.yes_bid is None or m.yes_ask is None or m.yes_bid <= 0 or m.yes_ask >= 1:
            continue
        if m.spread is None or m.spread > max_spread:
            continue
        mid = m.mid or 0
        if not (min_price <= mid <= max_price):
            continue
        if m.open_interest < min_open_interest or m.volume_24h < min_volume_24h:
            continue
        keep.append(m)
    return keep

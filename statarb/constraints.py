"""Logical (model-free) relationships between markets, checked on live quotes.

These are the hard constraints every set of prices must satisfy. A crossed
constraint is a locked-in profit (minus fees, and minus the cost of capital
until settlement). A constraint that holds on the bid/ask but is crossed at
the mid is a "soft" mispricing: not riskless, but a strong prior for which leg
is stale.

Checks
------
1. ``mutually_exclusive``: one event, outcomes that can't both happen.
   Sum of YES bids > 1 -> buy NO on every outcome (riskless).
   Sum of YES asks < 1 -> buy YES on every outcome (riskless *only* if the
   outcomes are exhaustive; flagged).
2. ``ladder``: "at least k" strikes within one event must be non-increasing
   in k (and "at most k" non-decreasing). bid(harder) > ask(easier) is riskless.
3. ``implication``: same team, same season, A implies B
   (win title => win conference => make playoffs). bid(A) > ask(B) is riskless:
   buy B YES + buy A NO pays at least $1 in every state.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, asdict
from typing import Iterable, Optional

from research.kalshi.fees import fee_cents

from .entities import EntityIndex
from .universe import Market


def quoted(m: Market, max_spread: float = 0.15) -> bool:
    """Real two-sided market: a bid, an ask below $1, and a sane spread."""
    return (m.yes_bid is not None and m.yes_ask is not None and m.yes_bid > 0
            and 0 < m.yes_ask < 1 and (m.yes_ask - m.yes_bid) <= max_spread)


def taker_fee(price: float, contracts: int = 100) -> float:
    """Per-contract taker fee in dollars at `price`, using round-lot sizing."""
    if price <= 0 or price >= 1:
        return 0.0
    return fee_cents(contracts, price, "taker") / 100.0 / contracts


@dataclass
class Violation:
    kind: str                 # mutually_exclusive | ladder | implication
    riskless: bool            # crossed on executable prices
    edge: float               # $ per contract set, before fees (executable)
    net_edge: float           # after taker fees on every leg
    mid_gap: float            # violation size measured at the mid
    capacity: float           # contracts available at top of book (min over legs)
    legs: str                 # human-readable trade
    tickers: str
    note: str = ""
    close_time: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 1. mutually exclusive events
# ---------------------------------------------------------------------------
def check_mutually_exclusive(markets: Iterable[Market], min_legs: int = 2,
                             min_exhaustive: float = 0.85) -> list[Violation]:
    by_ev: dict[str, list[Market]] = defaultdict(list)
    for m in markets:
        if m.mutually_exclusive:
            by_ev[m.event_ticker].append(m)
    out = []
    for ev, ms in by_ev.items():
        ms = [m for m in ms if m.yes_bid is not None and m.yes_ask is not None]
        if len(ms) < min_legs:
            continue
        bids = [m.yes_bid for m in ms]
        asks = [m.yes_ask if m.yes_ask > 0 else 1.0 for m in ms]
        mids = [m.mid or 0 for m in ms]
        sum_bid, sum_ask, sum_mid = sum(bids), sum(asks), sum(mids)
        close = max(m.close_time for m in ms)
        # Buy NO everywhere: cost sum(1-bid), worst payoff n-1.
        if sum_bid > 1.0:
            fees = sum(taker_fee(1 - b) for b in bids)
            liquid = [m for m in ms if m.yes_bid > 0]
            cap = min((m.yes_bid_size for m in liquid), default=0)
            out.append(Violation(
                "mutually_exclusive", True, sum_bid - 1, sum_bid - 1 - fees,
                sum_mid - 1, cap,
                f"BUY NO on all {len(ms)} outcomes of '{ms[0].event_title}' "
                f"(sum of YES bids = {sum_bid:.2f})",
                ",".join(m.ticker for m in ms), close_time=close))
        # Buy YES everywhere: only riskless if exhaustive. Skip events the market
        # itself prices as non-exhaustive (bids summing far below $1 means an
        # unlisted outcome is likely, e.g. "who acquires X" with 6 names).
        if sum_ask < 1.0 and sum_bid >= min_exhaustive and all(m.yes_ask > 0 for m in ms):
            fees = sum(taker_fee(a) for a in asks)
            cap = min(m.yes_ask_size for m in ms)
            out.append(Violation(
                "mutually_exclusive", False, 1 - sum_ask, 1 - sum_ask - fees,
                1 - sum_mid, cap,
                f"BUY YES on all {len(ms)} outcomes of '{ms[0].event_title}' "
                f"(sum of YES asks = {sum_ask:.2f})",
                ",".join(m.ticker for m in ms),
                note="riskless only if the listed outcomes are exhaustive "
                     "(check rules for an unlisted/'none' outcome)",
                close_time=close))
    return out


# ---------------------------------------------------------------------------
# 2. strike ladders
# ---------------------------------------------------------------------------
_UP = {"greater", "greater_or_equal"}
_DOWN = {"less", "less_or_equal"}


def check_ladders(markets: Iterable[Market]) -> list[Violation]:
    by_ev: dict[tuple[str, str], list[Market]] = defaultdict(list)
    for m in markets:
        # A ladder rung has exactly ONE bound. Kalshi tags "exactly N" buckets
        # as strike_type 'less' with floor == cap, so strike_type alone lies.
        if m.strike_type in _UP and m.floor_strike is not None and m.cap_strike is None:
            by_ev[(m.event_ticker, "up")].append(m)
        elif m.strike_type in _DOWN and m.cap_strike is not None and m.floor_strike is None:
            by_ev[(m.event_ticker, "down")].append(m)
    out = []
    for (ev, direction), ms in by_ev.items():
        # A ladder is the same question at different strikes: the titles must
        # match once numbers are masked ("Will it rain in Austin" vs "...in
        # Miami" share an event and a strike field but are NOT a ladder).
        groups: dict[str, list[Market]] = defaultdict(list)
        for m in ms:
            groups[_template(m.title)].append(m)
        for ms in groups.values():
            # ...and the strike must be IN the title: identical titles with
            # different strike fields are different questions (USCLIMATE-2025
            # vs -2030 share a title but the strike is an emissions level).
            if len({m.title for m in ms}) != len(ms):
                continue
            out.extend(_ladder_pairs(ms, direction))
    return out


def _template(title: str) -> str:
    return re.sub(r"\d[\d,]*(\.\d+)?", "#", title.strip().lower())


def _ladder_pairs(ms: list[Market], direction: str) -> list[Violation]:
    out: list[Violation] = []
    if len(ms) < 2:
        return out
    # Order from easiest (highest prob) to hardest.
    if direction == "up":
        ms.sort(key=lambda m: m.floor_strike)
    else:
        ms.sort(key=lambda m: -m.cap_strike)
    # Compare every easier/harder pair, not just neighbours.
    for i, easy in enumerate(ms):
        for hard in ms[i + 1:]:
            if (hard.floor_strike, hard.cap_strike) == (easy.floor_strike, easy.cap_strike):
                continue
            v = _implication_violation(hard, easy, "ladder",
                                       f"strike ladder in '{easy.event_title}'")
            if v:
                out.append(v)
    return out


# ---------------------------------------------------------------------------
# 3. cross-event implications (title => conference => playoffs)
# ---------------------------------------------------------------------------
# Explicit, verified chains. Each chain lists series-ticker regexes from the
# hardest outcome to the easiest; every earlier level implies every later one
# for the same team and season. Keyword inference is deliberately NOT used:
# in college sports and soccer "champion" does not imply "conference
# champion", and a wrong implication would print a fake riskless arb.
# Extend this list as Kalshi adds series (e.g. MLB pennant markets in season).
IMPLICATION_CHAINS: list[tuple[str, list[str]]] = [
    ("NBA", [r"^KXNBA$", r"^KXNBA(EAST|WEST)$", r"^KXNBA(ECF|WCF)QUAL$", r"^KXNBAPLAYOFF$"]),
    ("NFL", [r"^KXSB$", r"^KXNFL(AFC|NFC)CHAMP$", r"^KXNFLPLAYOFF$"]),
    ("NFL", [r"^KXNFL(AFC|NFC)(EAST|WEST|NORTH|SOUTH)$", r"^KXNFLPLAYOFF$"]),
    ("NHL", [r"^KXNHL$", r"^KXNHL(EAST|WEST)$", r"^KXNHLPLAYOFF$"]),
    ("NHL", [r"^KXNHL(ATLANTIC|METRO|METROPOLITAN|CENTRAL|PACIFIC)$", r"^KXNHLPLAYOFF$"]),
    ("MLB", [r"^KXMLB$", r"^KXMLB(AL|NL|ALCS|NLCS|PENNANT)$", r"^KXMLBPLAYOFF(S)?$"]),
    ("WNBA", [r"^KXWNBA$", r"^KXWNBAFINAL$", r"^KXWNBASEMIFINAL$", r"^KXWNBAPLAYOFF$"]),
]
_CHAINS = [(lg, [re.compile(p) for p in levels]) for lg, levels in IMPLICATION_CHAINS]


def chain_levels(m: Market) -> list[tuple[int, int]]:
    """[(chain_index, level)] for every chain this market's series sits in."""
    out = []
    for ci, (_, levels) in enumerate(_CHAINS):
        for li, rx in enumerate(levels):
            if rx.match(m.series_ticker):
                out.append((ci, li))
    return out


def _season(m: Market) -> str:
    parts = m.ticker.split("-")
    return parts[1] if len(parts) > 2 else m.event_sub_title


def _implication_violation(a: Market, b: Market, kind: str, ctx: str) -> Optional[Violation]:
    """A => B, so P(A) <= P(B). Report if A trades rich to B."""
    if None in (a.yes_bid, a.yes_ask, b.yes_bid, b.yes_ask):
        return None
    if b.yes_ask <= 0:
        return None
    mid_gap = (a.mid or 0) - (b.mid or 0)
    edge = a.yes_bid - b.yes_ask          # sell A (buy A-NO @ 1-bid), buy B @ ask
    if edge <= 0:
        # Soft (mid-only) signals are meaningless on empty books: bid 0 / ask 1
        # has a "mid" of 0.50 that nobody will trade at.
        if mid_gap <= 0 or not (quoted(a) and quoted(b)):
            return None
    fees = taker_fee(1 - a.yes_bid) + taker_fee(b.yes_ask)
    return Violation(
        kind, edge > 0, edge, edge - fees, mid_gap,
        min(a.yes_bid_size, b.yes_ask_size),
        f"BUY NO '{a.label}' @ {1 - a.yes_bid:.2f} + BUY YES '{b.label}' @ {b.yes_ask:.2f}",
        f"{a.ticker},{b.ticker}",
        note=f"{ctx}: P({a.yes_sub_title or a.ticker}) must be <= "
             f"P({b.yes_sub_title or b.ticker})" + ("" if edge > 0 else
             " (crossed at mid only: soft signal, not riskless)"),
        close_time=max(a.close_time, b.close_time))


def check_implications(markets: Iterable[Market], ix: EntityIndex) -> list[Violation]:
    buckets: dict[tuple, dict[int, list[Market]]] = defaultdict(lambda: defaultdict(list))
    for m in markets:
        levels = chain_levels(m)
        if not levels:
            continue
        e = ix.entity_of(m)
        if e is None:
            continue
        for ci, li in levels:
            buckets[(ci, e, _season(m))][li].append(m)
    out = []
    for (ci, ent, season), lv in buckets.items():
        for hi in sorted(lv):
            for lo in sorted(lv):
                if lo <= hi:
                    continue
                for a in lv[hi]:
                    for b in lv[lo]:
                        v = _implication_violation(
                            a, b, "implication",
                            f"{ent[0]} {ix.name(ent)} {season}: {a.series_ticker} implies {b.series_ticker}")
                        if v:
                            out.append(v)
    return out


def scan_constraints(markets: list[Market], ix: EntityIndex) -> list[Violation]:
    vs = (check_mutually_exclusive(markets) + check_ladders(markets)
          + check_implications(markets, ix))
    vs.sort(key=lambda v: (not v.riskless, -v.net_edge if v.riskless else -v.mid_gap))
    return vs

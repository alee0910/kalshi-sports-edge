"""Entity linking: which markets are about the same team / person / thing?

Kalshi names teams inconsistently across series ("Boston" in NBA futures,
"Boston Bruins" in NHL futures, "BOS" in tickers), and a bare city name is
ambiguous across leagues. So an entity key is ``(league, code)``:

* ``league`` comes from the series-ticker prefix for leagues that name teams by
  city (NBA, NFL, NHL, MLB, ...). Elsewhere it falls back to the series' sport
  tag (so "Barcelona" links across La Liga and Champions League) or, outside
  Sports, to the category.
* ``code`` is learned per league: wherever a market's last ticker segment is
  a short alphabetic code and its yes_sub_title is a plain name (e.g.
  ``KXNBA-27-BOS`` / "Boston"), we record ``BOS <-> boston``. Every market in
  that league is then matched by ticker segment (digits stripped, so
  ``27WAS`` and ``CIN28`` work) or by its yes_sub_title.
* Outside sports, the key is the normalized yes_sub_title when it looks like a
  proper name (a person, a party, a country), never a strike like "Above 3%".
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable, Optional

from .universe import Market

# Longest prefix wins. These leagues use city names that collide across leagues.
LEAGUE_PREFIXES = {
    "KXWNBA": "WNBA", "KXNBA": "NBA", "KXNFL": "NFL", "KXSB": "NFL",
    "KXNHL": "NHL", "KXMLB": "MLB", "KXNCAAF": "NCAAF", "KXCFB": "NCAAF",
    "KXNCAAMB": "NCAAMB", "KXNCAAB": "NCAAMB", "KXMARMAD": "NCAAMB",
    "KXNCAAWB": "NCAAWB", "KXWMARMAD": "NCAAWB", "KXMLS": "MLS",
    "KXATP": "TENNIS", "KXWTA": "TENNIS", "KXUFC": "MMA", "KXPGA": "GOLF",
    "KXF1": "F1", "KXNASCAR": "NASCAR",
}
_PREFIXES_SORTED = sorted(LEAGUE_PREFIXES, key=len, reverse=True)

_GENERIC = re.compile(
    r"^(yes|no|tie|draw|other|none|field|any|over|under|above|below|between|"
    r"more|less|at least|exactly|before|after|by|regular season|wildcard)\b|"
    r"\d|%|\$|[<>≥≤+]",
    re.I,
)
_CODE = re.compile(r"^[A-Z]{2,5}$")
_BAD_CODES = {"YES", "NO", "TIE", "DRAW", "OTHER", "FIELD", "REG", "WC", "OT"}
# Names shared by thousands of unrelated markets (every race has a Democrat).
_GENERIC_NAMES = {"democratic party", "republican party", "democrat", "republican",
                  "democrats", "republicans", "independent", "other", "nobody"}
# Series whose team mentions are about *players* or venues, not team strength.
NOISY_SERIES = ("NEXTTEAM", "DRAFT", "MERCH", "TRANSFER", "JOINCLUB", "HOST",
                "COACHOUT", "TEAMSALE", "GAMELOCATION", "CONFLEAVE")


def league_of(m: Market) -> str:
    for p in _PREFIXES_SORTED:
        if m.series_ticker.startswith(p):
            return LEAGUE_PREFIXES[p]
    if m.category == "Sports":
        return "SPORT:" + (m.tags[0] if m.tags else m.series_ticker)
    return "CAT:" + (m.category or "?")


def is_noisy(m: Market) -> bool:
    return any(k in m.series_ticker for k in NOISY_SERIES)


def norm_name(s: str) -> str:
    s = s.lower().replace("&", "and")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(the|fc|cf|sc|afc)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def is_proper_name(s: str) -> bool:
    s = (s or "").strip()
    return 3 <= len(s) <= 40 and not _GENERIC.search(s) and any(c.isalpha() for c in s)


def _segments(ticker: str) -> list[str]:
    """Ticker segments after the series, digits stripped from both ends."""
    parts = ticker.split("-")[1:]
    out = []
    for p in parts:
        core = re.sub(r"^\d+|\d+$", "", p)
        if core:
            out.append(core)
    return out


class EntityIndex:
    """Learns per-league code<->name vocab, then assigns entity keys."""

    def __init__(self, markets: Iterable[Market]):
        self.markets = list(markets)
        self.code_to_name: dict[str, dict[str, str]] = defaultdict(dict)
        self.name_to_code: dict[str, dict[str, str]] = defaultdict(dict)
        self._learn()

    def _learn(self) -> None:
        votes: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for m in self.markets:
            lg = league_of(m)
            if lg.startswith("CAT:"):
                continue
            if is_noisy(m):
                continue
            last = m.ticker.rsplit("-", 1)[-1]
            if _CODE.match(last) and last not in _BAD_CODES and is_proper_name(m.yes_sub_title):
                votes[(lg, last)][norm_name(m.yes_sub_title)] += 1
        for (lg, code), names in votes.items():
            name = max(names.items(), key=lambda kv: kv[1])[0]
            self.code_to_name[lg][code] = name
            # Map every observed spelling to the code (e.g. "boston" & "boston bruins")
            for n in names:
                self.name_to_code[lg].setdefault(n, code)

    def entity_of(self, m: Market) -> Optional[tuple[str, str]]:
        if is_noisy(m):
            return None
        lg = league_of(m)
        if lg.startswith("CAT:"):
            n = norm_name(m.yes_sub_title)
            ok = is_proper_name(m.yes_sub_title) and n not in _GENERIC_NAMES
            return (lg, n) if ok else None
        codes = self.code_to_name.get(lg, {})
        last = m.ticker.rsplit("-", 1)[-1]
        if last in codes:
            return (lg, last)
        n = norm_name(m.yes_sub_title)
        if n and n in self.name_to_code.get(lg, {}):
            return (lg, self.name_to_code[lg][n])
        # Embedded code: "27WAS" in KXNFLWINS-27WAS-7, "CIN28" in a spread ticker.
        # Search right-to-left so the most specific segment wins; skip the
        # event segment of game tickers ("26DEC29MIADAL" -> "DECMIADAL"), which
        # is never an exact code.
        for seg in reversed(_segments(m.ticker)):
            if seg in codes:
                return (lg, seg)
        if is_proper_name(m.yes_sub_title) and n not in _GENERIC_NAMES:
            return (lg, n)
        return None

    def name(self, ent: tuple[str, str]) -> str:
        lg, code = ent
        return self.code_to_name.get(lg, {}).get(code, code)

    def groups(self, markets: Optional[Iterable[Market]] = None,
               min_events: int = 2) -> dict[tuple[str, str], list[Market]]:
        """entity -> markets, keeping only entities spanning >= min_events events."""
        g: dict[tuple[str, str], list[Market]] = defaultdict(list)
        for m in (self.markets if markets is None else markets):
            e = self.entity_of(m)
            if e:
                g[e].append(m)
        return {e: ms for e, ms in g.items()
                if len({m.event_ticker for m in ms}) >= min_events}

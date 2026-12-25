"""Shock-response study: do linked markets under-react to a resolved event?

This is the direct test of "team X wins a game, its title / playoff odds
should move, but the futures market lags."

For every *leader* market that settled recently (by default, every game-winner
market in the leagues found in the open universe):

    shock  = result (1 or 0)  -  leader mid `pre_hours` before close
             (i.e. how surprising the outcome was)

For every open *follower* market about the same team (different event, still
open at least a day after the game), in logit units:

    r0     = logit(p at close) - logit(p pre-game)        immediate response
    r_h    = logit(p at close + h) - logit(p at close)    post-event drift

Pooled by family (leader series -> follower series) we regress r on shock:

    beta0  = how much the follower moves per unit of surprise, by settlement
    beta_h = how much it KEEPS moving afterwards

beta_h with the same sign as beta0 and a solid t-stat = under-reaction, the
lag you want to trade: when a game settles, buy the follower in the
direction of the shock and hold for h. Opposite sign = over-reaction (fade).

Live signals apply each significant family's total beta to games that
settled in the last few hours, and compare the implied fair price with the
current quote.
"""
from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, asdict
from typing import Iterable, Optional

import numpy as np
import pandas as pd

from .api import PublicClient
from .constraints import quoted, taker_fee
from .entities import EntityIndex
from .history import fetch_candles, logit, mid_panel, sigmoid, value_at
from .universe import Market, market_from_json

log = logging.getLogger("statarb.shocks")

DEFAULT_HORIZONS = (1, 3, 6, 12, 24)


def default_leader_series(universe: Iterable[Market], ix: EntityIndex,
                          min_followers: int = 5, min_days_out: float = 3) -> list[str]:
    """Game-winner series ('...GAME') whose teams have linked longer-dated
    markets (futures, seeds, win totals). Leagues with nothing to lag behind
    are skipped, which also keeps the API bill down."""
    universe = list(universe)
    cutoff = pd.Timestamp.now(tz="UTC") + pd.Timedelta(days=min_days_out)
    game_ents: dict[str, set] = defaultdict(set)
    for m in universe:
        if m.series_ticker.endswith("GAME") and m.category == "Sports":
            e = ix.entity_of(m)
            if e:
                game_ents[m.series_ticker].add(e)
    long_dated: dict[tuple, int] = defaultdict(int)
    for m in universe:
        if m.series_ticker.endswith("GAME") or not m.close_time:
            continue
        if _ts(m.close_time) > cutoff and quoted(m, max_spread=0.20):
            e = ix.entity_of(m)
            if e:
                long_dated[e] += 1
    keep = [s for s, ents in game_ents.items()
            if sum(long_dated.get(e, 0) for e in ents) >= min_followers]
    return sorted(keep)


def fetch_settled(client: PublicClient, series: Iterable[str], since_ts: int,
                  cache_ttl: float = 1800) -> list[dict]:
    series = list(series)
    out = []
    for i, s in enumerate(series):
        if i % 20 == 19:
            log.info("settled: %d/%d series", i + 1, len(series))
        try:
            for m in client.paginate("/markets", "markets",
                                     {"limit": 1000, "status": "settled",
                                      "series_ticker": s, "min_close_ts": int(since_ts)},
                                     cache_ttl=cache_ttl):
                if m.get("result") in ("yes", "no"):
                    m["_series"] = s
                    out.append(m)
        except RuntimeError as e:
            log.warning("skipping %s: %s", s, e)
    log.info("settled leader markets: %d across %d series", len(out), len(series))
    return out


@dataclass
class Obs:
    leader: str
    leader_series: str
    follower: str
    follower_series: str
    follower_label: str
    entity: str
    t_close: str
    outcome: int
    pre_mid: float
    shock: float
    f_pre: float
    f_close: float
    r0: float
    drift: dict          # horizon_h -> logit drift since close (None if not yet)
    f_now: Optional[float]


def _ts(iso: str) -> pd.Timestamp:
    t = pd.Timestamp(iso)
    return t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")


def build_observations(client: PublicClient, universe: list[Market], ix: EntityIndex,
                       lookback_days: float = 10, pre_hours: float = 6,
                       horizons=DEFAULT_HORIZONS, leader_series: Optional[list[str]] = None,
                       max_followers_per_entity: int = 40,
                       cache_ttl: float = 1800) -> list[Obs]:
    now = int(time.time())
    since = now - int(lookback_days * 86400)
    leader_series = leader_series or default_leader_series(universe, ix)
    log.info("leader series: %d (%s ...)", len(leader_series), ", ".join(leader_series[:8]))
    settled = fetch_settled(client, leader_series, since, cache_ttl=cache_ttl)

    # followers: open, quoted, linked, not themselves game-level markets
    by_ent: dict[tuple, list[Market]] = defaultdict(list)
    for m in universe:
        if not quoted(m, max_spread=0.20):
            continue
        e = ix.entity_of(m)
        if e:
            by_ent[e].append(m)

    leaders = []
    for raw in settled:
        ev = {"event_ticker": raw.get("event_ticker", ""), "series_ticker": raw["_series"],
              "category": "Sports", "title": raw.get("title", "")}
        lm = market_from_json(raw, ev)
        e = ix.entity_of(lm)
        if not e or not raw.get("close_time"):
            continue
        t_close = _ts(raw["close_time"])
        fol = [f for f in by_ent.get(e, [])
               if f.event_ticker != lm.event_ticker
               and f.close_time and _ts(f.close_time) > t_close + pd.Timedelta(days=1)]
        # prefer the most liquid followers
        fol.sort(key=lambda f: -(f.volume_24h + f.open_interest / 10))
        if fol:
            leaders.append((lm, raw, e, t_close, fol[:max_followers_per_entity]))
    if not leaders:
        return []

    start = int(min(t for _, _, _, t, _ in leaders).timestamp() - pre_hours * 3600 - 7200)
    tickers = {lm.ticker for lm, *_ in leaders}
    for *_, fol in leaders:
        tickers.update(f.ticker for f in fol)
    log.info("fetching hourly candles for %d markets", len(tickers))
    panel = mid_panel(fetch_candles(client, sorted(tickers), start, now, 60, cache_ttl=cache_ttl),
                      start, now, 60)
    now_ts = pd.Timestamp(now, unit="s", tz="UTC")

    obs: list[Obs] = []
    for lm, raw, e, t_close, fol in leaders:
        t_pre = t_close - pd.Timedelta(hours=pre_hours)
        pre = value_at(panel, lm.ticker, t_pre)
        if pre is None or not (0.02 < pre < 0.98):
            continue
        outcome = 1 if raw["result"] == "yes" else 0
        shock = outcome - pre
        for f in fol:
            p0 = value_at(panel, f.ticker, t_pre)
            p1 = value_at(panel, f.ticker, t_close)
            if p0 is None or p1 is None:
                continue
            drift = {}
            for h in horizons:
                th = t_close + pd.Timedelta(hours=h)
                ph = value_at(panel, f.ticker, th) if th <= now_ts else None
                drift[h] = None if ph is None else float(logit(ph) - logit(p1))
            obs.append(Obs(lm.ticker, lm.series_ticker, f.ticker, f.series_ticker, f.label,
                           f"{e[0]}:{ix.name(e)}", t_close.isoformat(), outcome, pre, shock,
                           p0, p1, float(logit(p1) - logit(p0)), drift, f.mid))
    log.info("observations: %d (leader, follower) pairs", len(obs))
    return obs


def _beta(x: np.ndarray, y: np.ndarray) -> tuple[float, float, int]:
    """No-intercept OLS y = b x; returns (b, t, n). Clustered SEs would be
    more honest (followers of one game share the shock); we report the
    number of distinct games alongside so you can discount accordingly."""
    m = ~(np.isnan(x) | np.isnan(y))
    x, y = x[m], y[m]
    n = len(x)
    sxx = float(x @ x)
    if n < 3 or sxx <= 1e-12:
        return float("nan"), float("nan"), n
    b = float(x @ y) / sxx
    resid = y - b * x
    s2 = float(resid @ resid) / max(1, n - 1)
    se = math.sqrt(s2 / sxx) if s2 > 0 else float("nan")
    return b, (b / se if se and se == se else float("nan")), n


def family_table(obs: list[Obs], horizons=DEFAULT_HORIZONS, min_obs: int = 8) -> pd.DataFrame:
    fam: dict[tuple, list[Obs]] = defaultdict(list)
    for o in obs:
        fam[(o.leader_series, o.follower_series)].append(o)
    rows = []
    for (ls, fs), os_ in fam.items():
        if len(os_) < min_obs:
            continue
        x = np.array([o.shock for o in os_])
        b0, t0, n0 = _beta(x, np.array([o.r0 for o in os_]))
        row = {"leader_series": ls, "follower_series": fs, "n_obs": n0,
               "n_games": len({o.leader.rsplit("-", 1)[0] for o in os_}),
               "beta0": b0, "t0": t0}
        for h in horizons:
            y = np.array([np.nan if o.drift.get(h) is None else o.drift[h] for o in os_])
            b, t, n = _beta(x, y)
            row[f"beta_{h}h"], row[f"t_{h}h"], row[f"n_{h}h"] = b, t, n
        # lag share at the longest horizon with data
        for h in sorted(horizons, reverse=True):
            bh = row[f"beta_{h}h"]
            if bh == bh and row[f"n_{h}h"] >= min_obs:
                tot = b0 + bh
                row["lag_horizon_h"] = h
                row["t_drift"] = row[f"t_{h}h"]
                row["lag_share"] = bh / tot if abs(tot) > 1e-9 else float("nan")
                row["verdict"] = _verdict(b0, t0, bh, row[f"t_{h}h"])
                break
        else:
            row["lag_horizon_h"], row["t_drift"] = float("nan"), float("nan")
            row["lag_share"], row["verdict"] = float("nan"), "no post-event data yet"
        rows.append(row)
    df = pd.DataFrame(rows)
    if len(df):
        df = df.sort_values("t_drift", key=lambda c: c.abs().fillna(0), ascending=False)
    return df


def _verdict(b0, t0, bh, th, t_min: float = 2.5) -> str:
    if not (th == th) or abs(th) < t_min:
        return "efficient (no significant drift)"
    if b0 == b0 and abs(t0) >= 2 and np.sign(bh) != np.sign(b0):
        return "OVER-reacts then reverts (fade)"
    return "UNDER-reacts / lags (momentum)"


@dataclass
class LiveSignal:
    follower: str
    follower_label: str
    entity: str
    leader: str
    t_close: str
    hours_since: float
    shock: float
    f_pre: float
    f_now: float
    fair: float
    side: str
    entry: float
    edge: float
    net_edge: float
    family_verdict: str
    family_t: float

    def to_dict(self) -> dict:
        return asdict(self)


def live_signals(obs: list[Obs], fam: pd.DataFrame, universe: list[Market],
                 live_hours: float = 12, t_min: float = 2.5) -> list[LiveSignal]:
    """For games that settled within `live_hours`, price the follower at the
    family's *total* expected response and compare to the current quote."""
    if fam is None or not len(fam):
        return []
    q = {m.ticker: m for m in universe}
    now = pd.Timestamp.now(tz="UTC")
    fam_idx = {(r.leader_series, r.follower_series): r for r in fam.itertuples()}
    out = []
    for o in obs:
        hrs = (now - pd.Timestamp(o.t_close)).total_seconds() / 3600
        if hrs > live_hours:
            continue
        r = fam_idx.get((o.leader_series, o.follower_series))
        if r is None or r.lag_horizon_h != r.lag_horizon_h:  # NaN check
            continue
        h = int(r.lag_horizon_h)
        th = getattr(r, f"t_{h}h")
        if not (th == th) or abs(th) < t_min:
            continue
        beta_tot = r.beta0 + getattr(r, f"beta_{h}h")
        fair = float(sigmoid(logit(o.f_pre) + beta_tot * o.shock))
        m = q.get(o.follower)
        if m is None or not quoted(m):
            continue
        if fair > m.yes_ask:
            side, entry, edge = "BUY YES", m.yes_ask, fair - m.yes_ask
        elif fair < m.yes_bid:
            side, entry, edge = "BUY NO", 1 - m.yes_bid, m.yes_bid - fair
        else:
            continue
        out.append(LiveSignal(o.follower, o.follower_label, o.entity, o.leader, o.t_close,
                              round(hrs, 1), o.shock, o.f_pre, m.mid, fair, side, entry,
                              edge, edge - taker_fee(entry), r.verdict, th))
    out.sort(key=lambda s: -s.net_edge)
    return out


def obs_frame(obs: list[Obs]) -> pd.DataFrame:
    rows = []
    for o in obs:
        d = asdict(o)
        for h, v in (d.pop("drift") or {}).items():
            d[f"drift_{h}h"] = v
        rows.append(d)
    return pd.DataFrame(rows)

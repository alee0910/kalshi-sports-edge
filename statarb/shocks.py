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
from .history import fetch_candles, logit, quote_panels, sigmoid, value_at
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
    drift: dict          # horizon_h -> logit drift since t_after (None if not yet)
    f_now: Optional[float]
    t_after: str = ""    # first hourly mark at/after settlement: the entry time
    entry_bid: Optional[float] = None
    entry_ask: Optional[float] = None
    exits: dict = None   # horizon_h -> (bid, ask) at t_after + h


def _ts(iso: str) -> pd.Timestamp:
    t = pd.Timestamp(iso)
    return t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")


def build_observations(client: PublicClient, universe: list[Market], ix: EntityIndex,
                       lookback_days: float = 10, pre_hours: float = 6,
                       horizons=DEFAULT_HORIZONS, leader_series: Optional[list[str]] = None,
                       max_followers_per_entity: int = 40,
                       cache_ttl: float = 1800, asof: Optional[int] = None) -> list[Obs]:
    # Hour-aligned so the on-disk cache hits on re-runs; `asof` pins the
    # window explicitly (e.g. to resume an interrupted run from cache).
    now = int(asof or time.time()) // 3600 * 3600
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
    start = start // 3600 * 3600
    tickers = {lm.ticker for lm, *_ in leaders}
    for *_, fol in leaders:
        tickers.update(f.ticker for f in fol)
    log.info("fetching hourly candles for %d markets", len(tickers))
    q = quote_panels(fetch_candles(client, sorted(tickers), start, now, 60, cache_ttl=cache_ttl),
                     start, now, 60)
    panel, bids, asks = q["mid"], q["bid"], q["ask"]
    now_ts = pd.Timestamp(now, unit="s", tz="UTC")

    obs: list[Obs] = []
    for lm, raw, e, t_close, fol in leaders:
        t_pre = t_close - pd.Timedelta(hours=pre_hours)
        pre = value_at(panel, lm.ticker, t_pre)
        if pre is None or not (0.02 < pre < 0.98):
            continue
        outcome = 1 if raw["result"] == "yes" else 0
        shock = outcome - pre
        # Hourly candles are stamped at the period END, so the last mark at or
        # before t_close can be ~an hour into the game. Measure "after" from the
        # first mark at/after settlement instead; anything the follower does
        # later than that is genuine post-result drift (and tradable).
        t_after = t_close.ceil("h")
        if t_after > now_ts:
            continue
        for f in fol:
            p0 = value_at(panel, f.ticker, t_pre)
            p1 = value_at(panel, f.ticker, t_after)
            if p0 is None or p1 is None:
                continue
            drift, exits = {}, {}
            for h in horizons:
                th = t_after + pd.Timedelta(hours=h)
                ok = th <= now_ts
                ph = value_at(panel, f.ticker, th) if ok else None
                drift[h] = None if ph is None else float(logit(ph) - logit(p1))
                exits[h] = ((value_at(bids, f.ticker, th), value_at(asks, f.ticker, th))
                            if ok else (None, None))
            obs.append(Obs(lm.ticker, lm.series_ticker, f.ticker, f.series_ticker, f.label,
                           f"{e[0]}:{ix.name(e)}", t_close.isoformat(), outcome, pre, shock,
                           p0, p1, float(logit(p1) - logit(p0)), drift, f.mid,
                           t_after.isoformat(), value_at(bids, f.ticker, t_after),
                           value_at(asks, f.ticker, t_after), exits))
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


def family_table(obs: list[Obs], horizons=DEFAULT_HORIZONS, min_obs: int = 8,
                 min_games: int = 5) -> pd.DataFrame:
    fam: dict[tuple, list[Obs]] = defaultdict(list)
    for o in obs:
        fam[(o.leader_series, o.follower_series)].append(o)
    rows = []
    for (ls, fs), os_ in fam.items():
        if len(os_) < min_obs or len({o.leader.rsplit("-", 1)[0] for o in os_}) < min_games:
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
        for h, (b, a) in (d.pop("exits") or {}).items():
            d[f"exit_bid_{h}h"], d[f"exit_ask_{h}h"] = b, a
        rows.append(d)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Tradability: does the drift survive the spread and fees?
# ---------------------------------------------------------------------------
def _trade_pnl(o: Obs, direction: int, h: int) -> Optional[float]:
    """$ per contract: enter at t_after (cross the spread), exit h hours later
    (cross it again), taker fees both ways. direction +1 = buy YES."""
    b0, a0 = o.entry_bid, o.entry_ask
    b1, a1 = (o.exits or {}).get(h, (None, None))
    if None in (b0, a0, b1, a1) or not (0 < b0 <= a0 < 1):
        return None
    if direction > 0:                      # buy YES @ ask, sell @ bid
        entry, exit_ = a0, b1
    else:                                  # buy NO @ 1-bid, sell NO @ 1-ask
        entry, exit_ = 1 - b0, 1 - a1
    return exit_ - entry - taker_fee(entry) - (taker_fee(exit_) if 0 < exit_ < 1 else 0)


def _family_sign(os_: list[Obs], h: int) -> int:
    """Which way does this follower family move with the shock, in total?"""
    x = np.array([o.shock for o in os_])
    y = np.array([o.r0 + (o.drift.get(h) or 0.0) for o in os_])
    v = float(np.nansum(x * y))
    return 1 if v > 0 else -1 if v < 0 else 0


def _game_clustered(pnls: list[tuple[str, float]]) -> tuple[float, float, int]:
    """Mean P&L and t-stat with one observation per game (followers of one
    game are not independent bets)."""
    by_game: dict[str, list[float]] = defaultdict(list)
    for g, p in pnls:
        by_game[g].append(p)
    g = np.array([np.mean(v) for v in by_game.values()])
    if len(g) < 2:
        return (float(g.mean()) if len(g) else float("nan")), float("nan"), len(g)
    se = g.std(ddof=1) / math.sqrt(len(g))
    return float(g.mean()), (float(g.mean() / se) if se > 0 else float("nan")), len(g)


def trade_table(obs: list[Obs], horizons=DEFAULT_HORIZONS, min_games: int = 6) -> pd.DataFrame:
    """Per family and holding period: net P&L of trading the shock at t_after.

    `pnl_*` uses the family's direction estimated on all games (in-sample
    sign); `oos_*` estimates the direction on the earlier half of games and
    scores only the later half, which is the number to trust.
    Only trades where the shock is meaningful (|shock| >= 0.15) are taken.
    """
    fam: dict[tuple, list[Obs]] = defaultdict(list)
    for o in obs:
        if abs(o.shock) >= 0.15:
            fam[(o.leader_series, o.follower_series)].append(o)
    rows = []
    for (ls, fs), os_ in fam.items():
        games = sorted({o.leader.rsplit("-", 1)[0]: o.t_close for o in os_}.items(),
                       key=lambda kv: kv[1])
        if len(games) < min_games:
            continue
        early = {g for g, _ in games[: len(games) // 2]}
        for h in horizons:
            ok = [o for o in os_ if (o.exits or {}).get(h, (None, None))[0] is not None]
            if len({o.leader.rsplit("-", 1)[0] for o in ok}) < min_games:
                continue
            s_all = _family_sign(ok, h)
            s_early = _family_sign([o for o in ok if o.leader.rsplit("-", 1)[0] in early], h)
            ins, oos = [], []
            for o in ok:
                g = o.leader.rsplit("-", 1)[0]
                d = int(np.sign(o.shock))
                p = _trade_pnl(o, d * s_all, h) if s_all else None
                if p is not None:
                    ins.append((g, p))
                if g not in early and s_early:
                    p2 = _trade_pnl(o, d * s_early, h)
                    if p2 is not None:
                        oos.append((g, p2))
            m, t, ng = _game_clustered(ins)
            mo, to, ngo = _game_clustered(oos)
            rows.append({"leader_series": ls, "follower_series": fs, "hold_h": h,
                         "n_trades": len(ins), "n_games": ng,
                         "pnl_cents": 100 * m, "t_games": t,
                         "oos_games": ngo, "oos_pnl_cents": 100 * mo, "oos_t": to,
                         "direction": "with shock" if s_all > 0 else "against shock"})
    df = pd.DataFrame(rows)
    if len(df):
        df = df.sort_values("oos_t", key=lambda c: c.fillna(-99), ascending=False)
    return df


# ---------------------------------------------------------------------------
# Speed of adjustment on minute bars: how fast do linked markets reprice?
# ---------------------------------------------------------------------------
SPEED_MARKS = (0, 1, 5, 15, 30, 60, 180)   # minutes after settlement


def speed_of_adjustment(client: PublicClient, obs: list[Obs],
                        families: Optional[list[tuple[str, str]]] = None,
                        min_abs_shock: float = 0.3, max_games: int = 60,
                        before_min: int = 30, after_min: int = 180,
                        cache_ttl: float = 6 * 3600) -> pd.DataFrame:
    """Minute-bar path of each follower around its game's settlement.

    For each (game, follower) returns the follower's mid (in cents) relative
    to its pre-game hourly mid, signed so that positive = the direction the
    shock implies (sign(shock) * family sign), at each mark in SPEED_MARKS,
    plus the quoted spread at settlement and 5 minutes later.
    """
    by_fam: dict[tuple, list[Obs]] = defaultdict(list)
    for o in obs:
        if abs(o.shock) >= min_abs_shock:
            by_fam[(o.leader_series, o.follower_series)].append(o)
    fam_sign = {k: _family_sign(v, max(DEFAULT_HORIZONS)) for k, v in by_fam.items()}
    pick = [o for k, v in by_fam.items() if families is None or k in families for o in v]
    games: dict[str, list[Obs]] = defaultdict(list)
    for o in pick:
        games[o.leader.rsplit("-", 1)[0]].append(o)
    recent = sorted(games, key=lambda g: games[g][0].t_close, reverse=True)[:max_games]
    rows = []
    for g in recent:
        os_ = games[g]
        t = _ts(os_[0].t_close)
        start = int(t.timestamp()) - before_min * 60
        end = int(t.timestamp()) + after_min * 60
        tick = sorted({o.follower for o in os_})
        q = quote_panels(fetch_candles(client, tick, start, end, 1, cache_ttl=cache_ttl),
                         start, end, 1)
        for o in os_:
            s = int(np.sign(o.shock)) * fam_sign.get((o.leader_series, o.follower_series), 0)
            if not s:
                continue
            row = {"game": g, "leader_series": o.leader_series,
                   "follower_series": o.follower_series, "follower": o.follower,
                   "shock": o.shock, "f_pre_c": 100 * o.f_pre}
            for mk in SPEED_MARKS:
                v = value_at(q["mid"], o.follower, t + pd.Timedelta(minutes=mk))
                row[f"move_{mk}m_c"] = None if v is None else s * 100 * (v - o.f_pre)
            for mk in (0, 5):
                tt = t + pd.Timedelta(minutes=mk)
                b, a = value_at(q["bid"], o.follower, tt), value_at(q["ask"], o.follower, tt)
                row[f"spread_{mk}m_c"] = None if None in (b, a) else 100 * (a - b)
            rows.append(row)
    return pd.DataFrame(rows)


def speed_summary(df: pd.DataFrame, max_spread_c: float = 20) -> pd.DataFrame:
    """Per family: average signed move (cents) at each mark, and the share of
    the 3-hour move already done at settlement / +5m / +30m. Rows without a
    real two-sided quote at settlement (spread > max_spread_c) are dropped:
    their "mids" are meaningless."""
    if not len(df):
        return df
    df = df[df["spread_0m_c"].notna() & (df["spread_0m_c"] <= max_spread_c)]
    if not len(df):
        return df
    cols = [f"move_{m}m_c" for m in SPEED_MARKS]
    g = df.groupby(["leader_series", "follower_series"])
    out = g[cols + ["spread_0m_c", "spread_5m_c"]].mean()
    out.insert(0, "n_games", g["game"].nunique())
    out.insert(1, "n", g.size())
    fin = out[f"move_{SPEED_MARKS[-1]}m_c"].where(out[f"move_{SPEED_MARKS[-1]}m_c"].abs() > 1e-9)
    for m in (0, 5, 30):
        out[f"done_by_{m}m"] = out[f"move_{m}m_c"] / fin
    return out.reset_index().sort_values("n", ascending=False)


# ---------------------------------------------------------------------------
# In-game lead-lag on minute bars: does the futures market trail the live
# game-winner market *while the game is being played*?
# ---------------------------------------------------------------------------
def ingame_lag(client: PublicClient, obs: list[Obs],
               families: Optional[list[tuple[str, str]]] = None,
               window_h: float = 3.5, max_lag_min: int = 10, max_games: int = 60,
               cache_ttl: float = 6 * 3600) -> pd.DataFrame:
    """Pooled distributed-lag regression per family on 1-minute logit changes:

        dF(t) = sum_{k=0..K} b_k * dL(t-k) + e

    over the `window_h` hours before each game settles. `lag_share` =
    sum_{k>=1} b_k / sum_k b_k is the fraction of the follower's response to
    the live game market that arrives a minute or more late; `half_life_min`
    is the lag by which half the cumulative response is in.
    """
    games: dict[str, list[Obs]] = defaultdict(list)
    for o in obs:
        if families is None or (o.leader_series, o.follower_series) in families:
            games[o.leader].append(o)
    recent = sorted(games, key=lambda g: games[g][0].t_close, reverse=True)[:max_games]
    K = max_lag_min
    stacks: dict[tuple, tuple[list, list, set]] = defaultdict(lambda: ([], [], set()))
    for leader in recent:
        os_ = games[leader]
        t = _ts(os_[0].t_close)
        end = int(t.timestamp()) // 60 * 60
        start = end - int(window_h * 3600)
        tick = [leader] + sorted({o.follower for o in os_})
        q = quote_panels(fetch_candles(client, tick, start, end, 1, cache_ttl=cache_ttl),
                         start, end, 1)["mid"].ffill()
        if leader not in q:
            continue
        dl = np.diff(logit(q[leader].values))
        for o in os_:
            if o.follower not in q:
                continue
            df_ = np.diff(logit(q[o.follower].values))
            ok = ~(np.isnan(dl) | np.isnan(df_))
            if ok.sum() < 4 * K:
                continue
            Xl = np.column_stack([np.r_[np.full(k, np.nan), dl[:len(dl) - k]] for k in range(K + 1)])
            rows = ~np.isnan(Xl).any(axis=1) & ~np.isnan(df_)
            key = (o.leader_series, o.follower_series)
            stacks[key][0].append(Xl[rows])
            stacks[key][1].append(df_[rows])
            stacks[key][2].add(leader)
    out = []
    for (ls, fs), (Xs, ys, gset) in stacks.items():
        X, y = np.vstack(Xs), np.concatenate(ys)
        if len(y) < 200 or np.count_nonzero(y) < 20:
            continue
        b, *_ = np.linalg.lstsq(X, y, rcond=None)
        resid = y - X @ b
        s2 = float(resid @ resid) / max(1, len(y) - len(b))
        try:
            se = np.sqrt(np.diag(s2 * np.linalg.inv(X.T @ X)))
        except np.linalg.LinAlgError:
            se = np.full(len(b), np.nan)
        tot = float(b.sum())
        cum = np.cumsum(b) / tot if abs(tot) > 1e-12 else np.full(len(b), np.nan)
        half = int(np.argmax(cum >= 0.5)) if np.isfinite(cum).all() and (cum >= 0.5).any() else None
        late = float(b[1:].sum())
        # t-stat of the summed late coefficients
        try:
            V = s2 * np.linalg.inv(X.T @ X)
            se_late = math.sqrt(float(V[1:, 1:].sum()))
        except np.linalg.LinAlgError:
            se_late = float("nan")
        out.append({"leader_series": ls, "follower_series": fs, "n_games": len(gset),
                    "n_minutes": len(y), "follower_moves": int(np.count_nonzero(y)),
                    "b0": float(b[0]), "t_b0": float(b[0] / se[0]) if se[0] else float("nan"),
                    "b_late": late, "t_late": late / se_late if se_late else float("nan"),
                    "lag_share": late / tot if abs(tot) > 1e-12 else float("nan"),
                    "half_life_min": half})
    df = pd.DataFrame(out)
    return df.sort_values("t_late", key=lambda c: c.abs(), ascending=False) if len(df) else df

"""Kalshi stat-arb scanner CLI.

    python -m statarb.scan all                 # everything, writes a report
    python -m statarb.scan arb                 # logical arbitrage on live quotes
    python -m statarb.scan shocks --days 10    # game result -> futures lag study
    python -m statarb.scan shocks --minute     # ...plus minute-bar speed / in-game lag
    python -m statarb.scan screen --days 14    # statistical lead-lag, all markets
    python -m statarb.scan pair KXNBAGAME-... KXNBA-27-BOS --period 1 --days 2

Scans every open market except the Companies category (override with
--exclude / --include). Read-only: nothing here places orders.
Outputs go to data/statarb/<UTC timestamp>/ and data/statarb/latest/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from .api import PublicClient
from .constraints import scan_constraints
from .entities import EntityIndex
from .history import fetch_candles, logit, mid_panel
from .screen import screen
from .shocks import (build_observations, family_table, ingame_lag, live_signals, obs_frame,
                     speed_of_adjustment, speed_summary, trade_table)
from .universe import DEFAULT_EXCLUDE, liquid, load_universe

log = logging.getLogger("statarb")
OUT_ROOT = Path(__file__).resolve().parent.parent / "data" / "statarb"


def _outdir() -> Path:
    d = OUT_ROOT / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save(df: pd.DataFrame, path: Path) -> None:
    df.to_csv(path, index=False)
    log.info("wrote %s (%d rows)", path.relative_to(OUT_ROOT.parent.parent), len(df))


def _fmt(df: pd.DataFrame, cols: list[str], n: int) -> str:
    if df is None or not len(df):
        return "_none_\n"
    cols = [c for c in cols if c in df.columns]
    d = df[cols].head(n).copy()
    for c in d.columns:
        if d[c].dtype.kind == "f":
            d[c] = d[c].map(lambda v: "" if v != v else f"{v:.3f}")
        else:
            d[c] = d[c].astype(str).str.slice(0, 70)
    head = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    return head + "".join("| " + " | ".join(r) + " |\n" for r in d.values.tolist())


# ---------------------------------------------------------------------------
def run_arb(universe, ix, out: Path) -> tuple[pd.DataFrame, str]:
    vs = scan_constraints(universe, ix)
    df = pd.DataFrame([v.to_dict() for v in vs])
    _save(df, out / "arb_constraints.csv")
    if not len(df):
        return df, "## Logical arbitrage\n\n_none found_\n"
    rl = df[df.riskless & (df.net_edge > 0)].sort_values("net_edge", ascending=False)
    soft = df[~df.riskless].sort_values("mid_gap", ascending=False)
    md = ["## 1. Logical arbitrage (live quotes)\n",
          f"{len(df)} constraint violations; **{len(rl)} riskless after taker fees**, "
          f"{len(soft)} crossed at the mid only.\n",
          "Riskless means guaranteed payout >= cost in every outcome. Capital is "
          "locked until the later leg settles: check `close_time` and annualize.\n",
          "### Riskless (net of fees)\n",
          _fmt(rl, ["kind", "net_edge", "capacity", "close_time", "legs"], 25),
          "\n### Soft: crossed at mid (the stale leg is a candidate, not riskless)\n",
          _fmt(soft, ["kind", "mid_gap", "legs", "note"], 25)]
    return df, "\n".join(md)


def run_shocks(client, universe, ix, out: Path, days: float, pre_hours: float,
               live_hours: float, minute: bool = False,
               minute_families: int = 9) -> tuple[pd.DataFrame, str]:
    obs = build_observations(client, universe, ix, lookback_days=days, pre_hours=pre_hours)
    odf = obs_frame(obs)
    _save(odf, out / "shock_observations.csv")
    fam = family_table(obs)
    _save(fam, out / "shock_families.csv")
    trades = trade_table(obs)
    _save(trades, out / "shock_trades.csv")
    sig = live_signals(obs, fam, universe, live_hours=live_hours)
    sdf = pd.DataFrame([s.to_dict() for s in sig])
    _save(sdf, out / "shock_live_signals.csv")
    lagging = fam[fam.verdict.str.startswith("UNDER")] if len(fam) else fam
    md = ["## 2. Shock response: do futures lag game results?\n",
          f"{len(odf)} (game, linked market) observations over the last {days:g} days, "
          f"{len(fam)} families with enough data. `beta0` = logit move per unit of "
          "surprise by the time the game settled; `beta_Nh` = further drift N hours "
          "later. Same-sign drift with |t| >= 2.5 means the follower lags.\n",
          f"**{len(lagging)} families show significant under-reaction.**\n",
          _fmt(fam, ["leader_series", "follower_series", "n_games", "n_obs", "beta0", "t0",
                     "beta_1h", "t_1h", "beta_6h", "t_6h", "beta_24h", "t_24h",
                     "lag_share", "verdict"], 30),
          "\nt-stats treat every (game, follower) pair as independent; followers of one "
          "game share its shock, so discount by `n_games`.\n",
          "\n### Is it tradable? Enter at the first hourly mark after the game, exit N hours later\n",
          "Crosses the spread both ways and pays taker fees. `pnl_cents` signs the trade with "
          "the family direction fit on all games (optimistic); `oos_*` fits the direction on the "
          "earlier half of games and scores only the later half. t-stats are clustered by game. "
          "**Trust `oos_pnl_cents` / `oos_t`.**\n",
          _fmt(trades, ["leader_series", "follower_series", "hold_h", "n_games", "n_trades",
                        "pnl_cents", "t_games", "oos_games", "oos_pnl_cents", "oos_t",
                        "direction"], 30),
          f"\n### Live: games settled in the last {live_hours:g}h, priced off lagging families\n",
          _fmt(sdf, ["side", "follower_label", "entity", "hours_since", "shock", "f_pre",
                     "f_now", "fair", "entry", "net_edge", "family_t"], 25)]
    if minute and len(fam):
        # Minute bars for the best-populated families: how fast is the repricing?
        top = fam.sort_values("n_games", ascending=False).head(minute_families)
        fams = list(zip(top.leader_series, top.follower_series))
        spd = speed_summary(speed_of_adjustment(client, obs, fams))
        _save(spd, out / "shock_speed_minutes.csv")
        ing = ingame_lag(client, obs, fams)
        _save(ing, out / "shock_ingame_lag.csv")
        md += ["\n### Speed of adjustment (1-minute bars)\n",
               "Average follower move in cents, signed toward the shock, relative to the pre-game "
               "price, at N minutes after settlement. `done_by_5m` = share of the 3-hour move "
               "already done 5 minutes after the game ends.\n",
               _fmt(spd, ["leader_series", "follower_series", "n_games", "move_0m_c", "move_5m_c",
                          "move_30m_c", "move_180m_c", "spread_0m_c", "done_by_0m", "done_by_5m"], 20),
               "\n### In-game lead-lag (1-minute bars, distributed-lag regression)\n",
               "Follower change on the live game market's change at lags 0..10 min. A large, "
               "significant `b_late` / `lag_share` would mean the futures trail the game in real "
               "time.\n",
               _fmt(ing, ["leader_series", "follower_series", "n_games", "follower_moves", "b0",
                          "t_b0", "b_late", "t_late", "lag_share", "half_life_min"], 20)]
    return fam, "\n".join(md)


def run_screen(client, universe, ix, out: Path, days: float, n_markets: int,
               max_lag: int, include_same_event: bool) -> tuple[pd.DataFrame, str]:
    L = sorted(liquid(universe), key=lambda m: -(m.volume_24h + m.open_interest / 20))[:n_markets]
    now = int(time.time()) // 3600 * 3600     # hour-aligned for cache hits
    start = now - int(days * 86400)
    panel = mid_panel(fetch_candles(client, [m.ticker for m in L], start, now, 60,
                                    cache_ttl=1800), start, now, 60)
    res = screen(panel, {m.ticker: m for m in L}, ix, max_lag=max_lag,
                 include_same_event=include_same_event)
    df = pd.DataFrame([r.to_dict() for r in res])
    _save(df, out / "leadlag_pairs.csv")
    md = ["## 3. Statistical lead-lag screen (all categories)\n",
          f"{len(L)} most active markets, hourly bars over {days:g} days. A pair qualifies "
          "when the leader's moves predict the follower's moves `lag_h` hours later, "
          "beat a multiple-testing threshold, hold in both halves of the sample, and are "
          "stronger than the reverse direction.\n",
          f"**{len(df)} stable lead-lag pairs.**\n",
          _fmt(df, ["leader_label", "follower_label", "lag_h", "corr_lag", "z_lag", "corr_0",
                    "first_half", "second_half", "linked_entity"], 30)]
    return df, "\n".join(md)


def run_pair(client, a: str, b: str, days: float, period: int, max_lag: int) -> None:
    now = int(time.time())
    start = now - int(days * 86400)
    p = mid_panel(fetch_candles(client, [a, b], start, now, period), start, now, period).ffill()
    if a not in p or b not in p:
        print("missing history for", [t for t in (a, b) if t not in p])
        return
    d = pd.DataFrame(np.diff(logit(p[[a, b]].values), axis=0), columns=[a, b]).dropna()
    print(f"{len(d)} bars of {period}m; moves: {a}={int((d[a] != 0).sum())} "
          f"{b}={int((d[b] != 0).sum())}")
    print(f"{'lag':>5} {'corr(dA_t, dB_t+lag)':>22}   (+lag: A leads B)")
    for k in range(-max_lag, max_lag + 1):
        x, y = (d[a].values[:-k or None], d[b].values[k:]) if k >= 0 else \
               (d[a].values[-k:], d[b].values[:k])
        if len(x) > 3 and x.std() > 0 and y.std() > 0:
            print(f"{k:>5} {np.corrcoef(x, y)[0, 1]:>22.3f}")


# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="statarb.scan", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["all", "arb", "shocks", "screen", "pair"])
    ap.add_argument("tickers", nargs="*", help="two tickers for `pair`")
    ap.add_argument("--exclude", nargs="*", default=list(DEFAULT_EXCLUDE),
                    help="categories to skip (default: Companies)")
    ap.add_argument("--include", nargs="*", help="only these categories")
    ap.add_argument("--days", type=float, help="history window (shocks 10, screen 14, pair 2)")
    ap.add_argument("--pre-hours", type=float, default=6, help="pre-game reference point")
    ap.add_argument("--live-hours", type=float, default=12)
    ap.add_argument("--markets", type=int, default=1500, help="screen: markets to include")
    ap.add_argument("--max-lag", type=int, default=6)
    ap.add_argument("--period", type=int, default=60, choices=[1, 60, 1440])
    ap.add_argument("--include-same-event", action="store_true")
    ap.add_argument("--minute", action="store_true",
                    help="shocks: add minute-bar speed and in-game lag studies (more API calls)")
    ap.add_argument("--rate", type=float, default=0.35, help="seconds between API calls")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(message)s", datefmt="%H:%M:%S")
    if not a.verbose:
        logging.getLogger("statarb.api").setLevel(logging.WARNING)
    client = PublicClient(min_interval=a.rate)

    if a.cmd == "pair":
        if len(a.tickers) != 2:
            ap.error("pair needs two tickers")
        run_pair(client, a.tickers[0], a.tickers[1], a.days or 2, a.period, a.max_lag)
        return 0

    universe = load_universe(client, a.exclude, a.include)
    ix = EntityIndex(universe)
    out = _outdir()
    sections = [f"# Kalshi stat-arb scan, {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC\n",
                f"{len(universe):,} open markets scanned (excluded: {', '.join(a.exclude) or 'none'}). "
                "Research output, not advice; nothing here places orders.\n"]
    if a.cmd in ("all", "arb"):
        sections.append(run_arb(universe, ix, out)[1])
    if a.cmd in ("all", "shocks"):
        sections.append(run_shocks(client, universe, ix, out, a.days or 10, a.pre_hours,
                                   a.live_hours, minute=a.minute)[1])
    if a.cmd in ("all", "screen"):
        sections.append(run_screen(client, universe, ix, out, a.days or 14, a.markets,
                                   a.max_lag, a.include_same_event)[1])
    report = "\n\n".join(sections)
    (out / "report.md").write_text(report)
    latest = OUT_ROOT / "latest"
    if latest.exists():
        shutil.rmtree(latest)
    shutil.copytree(out, latest)
    print(report)
    print(f"\n[{client.n_requests} API requests; outputs in {out}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())

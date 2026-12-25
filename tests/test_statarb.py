"""Offline tests for the stat-arb scanner (no network)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from statarb.api import dollars, fp
from statarb.constraints import (check_implications, check_ladders,
                                 check_mutually_exclusive, taker_fee)
from statarb.entities import EntityIndex
from statarb.history import candle_mid, mid_panel
from statarb.screen import screen
from statarb.shocks import _beta
from statarb.universe import Market


def mk(ticker, series, event, sub, bid, ask, *, title=None, me=False, strike=None,
       floor=None, cap=None, cat="Sports", ev_title="", size=100.0, close="2027-06-30T00:00:00Z"):
    return Market(ticker=ticker, event_ticker=event, series_ticker=series, category=cat,
                  event_title=ev_title or event, event_sub_title="2026-27",
                  title=title or f"Will {sub} win?", yes_sub_title=sub, mutually_exclusive=me,
                  yes_bid=bid, yes_ask=ask, last_price=None, volume=1000, volume_24h=100,
                  open_interest=1000, close_time=close, strike_type=strike or "",
                  floor_strike=floor, cap_strike=cap, yes_bid_size=size, yes_ask_size=size)


def test_parsers_handle_dollar_strings_and_legacy_cents():
    assert dollars({"yes_bid_dollars": "0.4300"}, "yes_bid") == 0.43
    assert dollars({"yes_bid": 43}, "yes_bid") == 0.43
    assert dollars({}, "yes_bid") is None
    assert fp({"volume_fp": "12.50"}, "volume") == 12.5


def test_entity_links_game_to_futures_but_not_across_leagues():
    ms = [
        mk("KXNBA-27-BOS", "KXNBA", "KXNBA-27", "Boston", .12, .13),
        mk("KXNBAGAME-26DEC29BOSMIA-BOS", "KXNBAGAME", "KXNBAGAME-26DEC29BOSMIA", "Boston", .5, .52),
        mk("KXNBAWINS-27BOS-50", "KXNBAWINS", "KXNBAWINS-27BOS", "50+ wins", .4, .45),
        mk("KXNHL-27-BOS", "KXNHL", "KXNHL-27", "Boston Bruins", .02, .03),
    ]
    ix = EntityIndex(ms)
    assert ix.entity_of(ms[0]) == ("NBA", "BOS")
    assert ix.entity_of(ms[1]) == ("NBA", "BOS")
    assert ix.entity_of(ms[2]) == ("NBA", "BOS")      # code embedded as "27BOS"
    assert ix.entity_of(ms[3]) == ("NHL", "BOS")      # same city, different team


def test_mutually_exclusive_overround_is_riskless_no_basket():
    ms = [mk(f"E-{c}", "S", "E", c, b, b + .01, me=True) for c, b in
          [("A", .40), ("B", .35), ("C", .30)]]       # bids sum to 1.05
    vs = check_mutually_exclusive(ms)
    no = [v for v in vs if v.riskless]
    assert len(no) == 1 and abs(no[0].edge - .05) < 1e-9
    assert no[0].net_edge < no[0].edge                # fees charged


def test_ladder_violation_and_bucket_false_positive():
    ok = [mk(f"W-{k}", "KXNFLWINS", "W", f"{k}+ wins", b, b + .02,
             title=f"Will WAS win at least {k} games?", strike="greater_or_equal", floor=k)
          for k, b in [(7, .60), (8, .45), (9, .30)]]
    assert not [v for v in check_ladders(ok) if v.riskless]
    bad = ok[:2] + [mk("W-9", "KXNFLWINS", "W", "9+ wins", .70, .72,
                       title="Will WAS win at least 9 games?", strike="greater_or_equal", floor=9)]
    rl = [v for v in check_ladders(bad) if v.riskless]
    assert rl and rl[0].tickers.startswith("W-9")
    # "exactly N" buckets carry floor == cap and must not be treated as a ladder
    buckets = [mk(f"B-{k}", "S", "B", str(k), b, b + .01, title=f"Exactly {k} launches?",
                  strike="less", floor=k, cap=k) for k, b in [(4, .0), (5, .98)]]
    assert check_ladders(buckets) == []
    # identical titles with different strikes are different questions
    same = [mk(f"C-{k}", "S", "C", f"By {k}", b, b + .02, title="Meet goals?",
               strike="less_or_equal", cap=c) for k, b, c in [(2025, .3, 4900), (2030, .1, 3300)]]
    assert check_ladders(same) == []


def test_implication_chain_title_implies_playoffs():
    ms = [
        mk("KXNBA-27-BOS", "KXNBA", "KXNBA-27", "Boston", .40, .41),          # title
        mk("KXNBAEAST-27-BOS", "KXNBAEAST", "KXNBAEAST-27", "Boston", .30, .35),  # conf (cheaper!)
        mk("KXNBAPLAYOFF-27-BOS", "KXNBAPLAYOFF", "KXNBAPLAYOFF-27", "Boston", .95, .96),
    ]
    vs = check_implications(ms, EntityIndex(ms))
    rl = [v for v in vs if v.riskless]
    assert len(rl) == 1
    assert rl[0].tickers == "KXNBA-27-BOS,KXNBAEAST-27-BOS"
    assert abs(rl[0].edge - (0.40 - 0.35)) < 1e-9


def test_fee_is_largest_at_fifty_cents():
    assert taker_fee(.5) > taker_fee(.1) > 0
    assert taker_fee(0) == 0


def test_candle_mid_and_panel_forward_fill():
    c = {"end_period_ts": 7200, "yes_bid": {"close_dollars": "0.40"},
         "yes_ask": {"close_dollars": "0.44"}, "price": {}}
    assert abs(candle_mid(c) - 0.42) < 1e-9
    empty = {"yes_bid": {"close_dollars": "0"}, "yes_ask": {"close_dollars": "1"}, "price": {}}
    assert candle_mid(empty) is None
    p = mid_panel({"A": [c]}, 0, 4 * 3600, 60)
    assert p["A"].isna().iloc[0] and abs(p["A"].iloc[-1] - 0.42) < 1e-9


def test_beta_recovers_slope():
    rng = np.random.default_rng(0)
    x = rng.normal(size=500)
    b, t, n = _beta(x, 0.7 * x + rng.normal(scale=.1, size=500))
    assert abs(b - .7) < .02 and t > 50 and n == 500


def test_screen_finds_planted_two_hour_lag():
    rng = np.random.default_rng(1)
    T = 400
    lead = np.cumsum(rng.normal(scale=.15, size=T))
    follow = np.r_[np.zeros(2), lead[:-2]] + np.cumsum(rng.normal(scale=.03, size=T))
    noise = np.cumsum(rng.normal(scale=.15, size=(T, 5)), axis=0)
    sig = lambda v: 1 / (1 + np.exp(-v))  # noqa: E731
    idx = pd.date_range("2026-12-01", periods=T, freq="h", tz="UTC")
    panel = pd.DataFrame({"LEAD": sig(lead), "FOLLOW": sig(follow),
                          **{f"N{i}": sig(noise[:, i]) for i in range(5)}}, index=idx)
    markets = {t: mk(t, "S" + t, "E" + t, t, .4, .45) for t in panel.columns}
    res = screen(panel, markets, max_lag=4)
    top = res[0]
    assert (top.leader, top.follower, top.lag_h) == ("LEAD", "FOLLOW", 2)
    assert not any(r.leader.startswith("N") and r.follower.startswith("N") for r in res)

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


# ---------------------------------------------------------------------------
# shock-study helpers
# ---------------------------------------------------------------------------
from statarb.shocks import Obs, _trade_pnl, ingame_lag  # noqa: E402


def _obs(**kw):
    base = dict(leader="KXNBAGAME-26DEC01AAABBB-AAA", leader_series="KXNBAGAME",
                follower="KXNBAWINS-27AAA-40", follower_series="KXNBAWINS",
                follower_label="x", entity="NBA:aaa", t_close="2026-12-01T05:00:00+00:00",
                outcome=1, pre_mid=.5, shock=.5, f_pre=.40, f_close=.45, r0=.2,
                drift={6: .1}, f_now=.47, t_after="2026-12-01T05:00:00+00:00",
                entry_bid=.44, entry_ask=.46, exits={6: (.49, .51)})
    base.update(kw)
    return Obs(**base)


def test_trade_pnl_crosses_spread_and_pays_fees():
    o = _obs()
    long_ = _trade_pnl(o, +1, 6)          # buy @ .46, sell @ .49
    # a 3c gross gain is eaten by ~3.5c of round-trip taker fees near 50c
    assert abs(long_ - (0.49 - 0.46 - taker_fee(.46) - taker_fee(.49))) < 1e-12
    assert long_ < 0
    short = _trade_pnl(o, -1, 6)          # buy NO @ .56, sell NO @ .49
    assert short < -0.07
    assert _trade_pnl(_obs(entry_bid=0.0), +1, 6) is None   # no two-sided entry quote


class _FakeClient:
    """Serves 1-minute candles: follower copies the leader 3 minutes late."""

    def __init__(self, end_ts):
        rng = np.random.default_rng(3)
        n = 400
        self.ts = np.arange(end_ts - (n - 1) * 60, end_ts + 1, 60)
        lead = np.cumsum(rng.normal(scale=.08, size=n))
        fol = 0.5 * np.r_[np.zeros(3), lead[:-3]]
        sig = lambda v: 1 / (1 + np.exp(-v))  # noqa: E731
        self.paths = {"LEAD": sig(lead), "FOL": sig(fol)}

    def candlesticks(self, tickers, start_ts, end_ts, period_minutes, cache_ttl=None):
        out = {}
        for t in tickers:
            p = self.paths["LEAD" if t.startswith("KXNBAGAME") else "FOL"]
            out[t] = [{"end_period_ts": int(ts),
                       "yes_bid": {"close_dollars": f"{v - .005:.4f}"},
                       "yes_ask": {"close_dollars": f"{v + .005:.4f}"}}
                      for ts, v in zip(self.ts, p) if start_ts <= ts <= end_ts]
        return out


def test_ingame_lag_recovers_planted_three_minute_delay():
    end = 1_796_000_000 // 60 * 60
    o = _obs(t_close=pd.Timestamp(end, unit="s", tz="UTC").isoformat())
    df = ingame_lag(_FakeClient(end), [o], window_h=6, max_lag_min=6)
    r = df.iloc[0]
    assert r.half_life_min == 3
    assert r.lag_share > 0.9 and abs(r.b0) < 0.05


def test_company_markets_excluded_via_series_tags():
    from statarb.universe import load_universe

    class C:
        def series(self, cache_ttl=None):
            return [{"ticker": "KXACQ", "category": "Financials",
                     "categories": ["Financials", "Companies"], "tags": ["M&A"]},
                    {"ticker": "KXNBA", "category": "Sports", "categories": ["Sports"], "tags": []}]

        def open_events(self, cache_ttl=None):
            mk_ = lambda t: {"ticker": t, "status": "active", "market_type": "binary"}  # noqa: E731
            yield {"event_ticker": "KXACQ-1", "series_ticker": "KXACQ", "category": "Financials",
                   "markets": [mk_("KXACQ-1-A")]}
            yield {"event_ticker": "KXNBA-27", "series_ticker": "KXNBA", "category": "Sports",
                   "markets": [mk_("KXNBA-27-BOS")]}

    assert [m.ticker for m in load_universe(C())] == ["KXNBA-27-BOS"]
    assert len(load_universe(C(), exclude_categories=())) == 2


def test_buy_all_yes_skipped_when_market_prices_unlisted_outcome():
    ms = [mk(f"E-{c}", "S", "E", c, .02, .03, me=True) for c in "ABCDEF"]  # asks sum .18
    assert not [v for v in check_mutually_exclusive(ms) if "BUY YES" in v.legs]

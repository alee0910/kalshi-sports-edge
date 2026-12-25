# statarb: cross-market lag scanner for Kalshi

**Start with [FINDINGS.md](FINDINGS.md)**: results of the first live run,
and what they imply for a strategy.

Searches **every open Kalshi market except company markets** for
related markets that are mispriced against each other, as groundwork for a stat-arb
strategy. Read-only: it uses only public market-data endpoints and never
places orders. No API key needed.

```bash
pip install -r requirements-scanner.txt   # requests, numpy, pandas
python -m statarb.scan all                 # full scan, ~10-20 min (rate limits)
python -m statarb.scan arb                 # just the logical-arb check (~1 min)
python -m statarb.scan shocks --days 10    # game result -> futures lag study
python -m statarb.scan shocks --minute     # + minute-bar speed & in-game lag
python -m statarb.scan screen --days 14 --markets 1500
python -m statarb.scan pair KXNBAGAME-26DEC29MIADAL-MIA KXNBA-27-MIA --period 1 --days 2
```

"Company markets" means the event's category **or** its series' category
list or tags include `Companies`. Kalshi files CEO-succession, M&A and
earnings-call markets under Financials and Mentions, so filtering on the
event category alone would leak about 9,500 of them.

Outputs land in `data/statarb/<timestamp>/` (copied to `data/statarb/latest/`):
`report.md` plus one CSV per engine. Raw API pages are cached in
`data/cache/statarb/` so re-runs within 15-30 min are cheap.

## Three engines, from "free money" to "statistical edge"

### 1. Logical arbitrage (`constraints.py`): live quotes, no model
Prices that violate a hard rule:

| check | rule | trade when crossed |
|---|---|---|
| mutually exclusive | YES prices across one event's outcomes sum to <= $1 | sum of bids > 1: buy NO on every outcome |
| strike ladder | P(>= 9 wins) <= P(>= 8 wins) | buy the easier YES, buy the harder NO |
| implication chain | P(title) <= P(conference) <= P(playoffs), same team & season | buy NO on the richer, YES on the cheaper |

Implication chains are an explicit whitelist (`IMPLICATION_CHAINS`) of
pro-league series (NBA, NFL, NHL, MLB, WNBA). Keyword inference was tried and
removed: in college sports and soccer "champion" does **not** imply
"conference champion", and a wrong implication would print a fake riskless
arb. Kalshi's `strike_type` metadata is also unreliable ("exactly N" buckets
are tagged `less`), so a ladder requires exactly one strike bound per rung and
titles that differ only in the number.

"Riskless" output is net of taker fees but **not** of capital lock-up: a
2-cent edge held until a June settlement is a poor annualized return.

### 2. Shock response (`shocks.py`): your hypothesis, measured
*"A team wins, so its title odds should rise, but the futures market lags."*

For every game-winner market that settled in the window, it computes:
- `shock = result - pre-game price`: how surprising the result was.
- For every open market about the same team (title, conference, playoffs,
  seed, win totals, ...): the logit move **up to** settlement (`r0`) and the
  **further** drift 1/3/6/12/24h after settlement (`r_h`).

It then pools by family (e.g. `KXNBAGAME -> KXNBA`) and regresses on the shock:

- `beta0`: how far the futures move per unit of surprise, by settlement.
- `beta_h`: how far they **keep** moving afterward. If this has the same
  sign as `beta0` with |t| >= 2.5, the futures under-react, which is the lag
  to trade. If it has the opposite sign, they over-react (fade).
- `lag_share = beta_h / (beta0 + beta_h)`: the fraction of the full repricing
  that happens late.

**Tradability:** `shock_trades.csv` buys at the ask on the first hourly mark
after the game and sells at the bid N hours later, with taker fees both
ways. The direction is fit on the earlier half of games and scored on the
later half; t-stats are clustered by game.

**`--minute`:** minute bars around each game's end give the speed of
adjustment (the share of the move done at the whistle and 5 minutes later),
plus an in-game distributed-lag regression of the futures on the live game
market.

**Live signals:** for games settled in the last `--live-hours`, it prices each
linked market at its family's total expected response and compares that fair
price with the current bid and ask, net of fees.

### 3. Statistical lead-lag screen (`screen.py`): no name matching
For the N most active markets in all categories, it computes the
cross-correlation of hourly logit changes at lags 1..K with one matrix product
per lag. A pair is kept only if it:
- clears a threshold that grows with the number of tests (~5-6 sigma at
  N=1500),
- has the same sign in **both halves** of the sample,
- keeps at least half its size after its 5 largest joint moves are dropped,
- is stronger in the leader-to-follower direction than in reverse.

Without the leave-top-5-out test, the first run printed 484 "significant"
pairs that were coincident jumps: sparse markets, and NFL markets that all
reprice at Sunday kickoff times.

This catches links entity matching can't see, such as macro releases vs Fed
markets, or BTC range markets vs BTC above/below markets.

Hourly bars can't see sub-hour lags. Use the screen to pick pairs, then
measure the real lag with `pair --period 1`.

## Entity linking (`entities.py`)
Kalshi names teams inconsistently ("Boston", "Boston Bruins", `BOS`, `27BOS`),
and a city alone is ambiguous across leagues. Keys are `(league, team code)`:
- The league comes from the series prefix.
- Codes are learned from markets whose ticker ends in a code and whose
  subtitle is a plain name (`KXNBA-27-BOS` / "Boston").
- Codes are then found in any ticker segment with the digits stripped.

Player-centric series (next team, draft, transfers, merch) are excluded as
noise.

## Known limitations / next steps toward a strategy
- **Hourly resolution.** The shock study measures drift on hourly candles.
  Lags under an hour need minute candles or the WebSocket feed. The next step
  is a live recorder for the families that show lag.
- **t-stats** treat each (game, follower) pair as independent, but followers
  of one game share its shock. Discount by `n_games` and confirm over a
  longer window before sizing.
- **Execution.** Futures books are thin away from the favorites. Check
  `capacity` and the spread before believing an edge, and backtest with
  taker fees on **both** entry and exit (`research/kalshi/fees.py`).
- Settled-market history only goes back as far as `--days`. Run the scan
  daily and keep the CSVs to build a proper sample.

# Findings: first live run (2026-12-25)

Data: all 142,415 open Kalshi markets outside the Companies category (21,368
with a real two-sided quote), plus 2,706 game-winner markets that settled
Dec 15-25 across 29 leagues. Hourly candles for 6,439 linked markets, and
minute candles around ~60 recent NBA/NFL/NHL games. Taker fees from
`research/kalshi/fees.py`.

**Bottom line:** the lag you described is real and statistically
significant, but it is mostly over within ~5 minutes of the final whistle,
and what remains after that is smaller than the spread. At the speed a
REST-polling taker can trade, there is no money in it. The edge, if any, is
in (a) being the fast **maker** in the linked futures right after a game, or
(b) sub-minute execution on the end-of-game burst. Both need the WebSocket
feed. Details below.

## 1. Logical arbitrage: essentially none
After fixing three false-positive traps (below), there were **3 riskless
violations net of taker fees, each with a capacity of 1 contract and an edge
under 1 cent**. Mutually exclusive events whose YES bids sum above $1
exist (31), but fees always eat them. Snapshot scans can't see transient
crosses; a WebSocket monitor could.

False-positive traps the scanner now guards against:
- Kalshi tags "exactly N" buckets as `strike_type: less` with floor == cap,
  so they looked like ladders. A ladder rung must have exactly one bound.
- Some events have identical titles across markets, with different strikes
  measuring different things (US climate goals: the strike is an emissions
  level, not the year). The strike number must appear in the title.
- Keyword-inferred hierarchies are wrong outside pro leagues ("Danish
  Superliga champion" does not imply "UEFA Conference League champion"; a
  college national title does not imply a conference-tournament title).
  Implications now come only from an explicit whitelist.

## 2. Game result -> linked futures (your hypothesis)
Reaction betas, in logit units per unit of surprise, measured from the first
hourly mark after settlement:

| family | games | beta0 (by settlement) | further drift by 24h | t (24h) |
|---|---|---|---|---|
| NBA game -> NBA win totals | 72 | 0.106 | 0.139 | 6.3 |
| NFL game -> NFL win totals | 16 | 1.493 | 0.420 | 4.5 |
| NBA game -> NBA playoffs | 72 | 0.051 | 0.136 | 4.4 |
| NHL game -> NHL playoffs | 65 | 0.091 | 0.084 | 2.8 |
| NBA game -> NBA title | 59 | 0.066 | 0.091 | 3.3 |

Statistically, linked futures keep drifting in the direction of the result
for hours. Economically, the drift is small:

| family | mid drift after the game, toward the result (6h / 24h) | typical spread |
|---|---|---|
| NFL game -> NFL win totals | +1.5c / +2.2c | 7c |
| NBA game -> NBA win totals | +0.5c / +1.0c | 4c |
| NHL game -> NHL playoffs | +0.6c / +0.8c | 3c |
| NBA game -> NBA title | +0.04c / +0.14c | 1c |

**Tradability test:** buy at the ask on the first hourly mark after the game,
sell at the bid N hours later, taker fees both ways. Across 505
family x horizon cells with out-of-sample data, **none was profitable**
(direction fit on the earlier half of games, P&L scored on the later half,
t-stats clustered by game). The median net result was about -7c per contract.

## 3. How fast is the repricing? (1-minute bars)
Share of the 3-hour move already done when the game settles, and 5 minutes
later (real two-sided quotes only):

| family | games | done at settlement | done +5 min | move left after +5 min | spread |
|---|---|---|---|---|---|
| NHL game -> NHL season points | 23 | 84% | 90% | +0.2c | 7.4c |
| NBA game -> NBA win totals | 25 | 52% | 58% | +0.8c | 7.9c |
| NHL game -> NHL playoffs | 21 | 49% | 70% | +0.6c | 3.7c |
| NFL game -> NFL win totals | 11 | 67% | 77% | +3.3c | 12.9c |
| NBA game -> NBA playoffs | 19 | 49% | 53% | +0.4c | 3.1c |
| NFL game -> NFL playoffs | 7 | 90% | 97% | +0.4c | 2.2c |

In-game, the futures do **not** track the live game market minute by minute.
A distributed-lag regression found no significant late response in any
family (all |t| < 1.6), and the futures barely move during play (title
futures: 33 price changes in 3,747 game-minutes). Repricing happens in a
burst around the final whistle.

## 4. All-market statistical screen: nothing robust
Screening 1,230 markets x 14 days of hourly bars (9.1M pair-lag tests) gave
484 pairs above a 5.7-sigma threshold that held in both halves of the
sample. **None survived dropping each pair's 3 largest joint moves.** They
were coincident jumps: sparse markets, and NFL markets that all reprice on
Sunday afternoons. Examples: "Offensive Rookie of the Year: Carnell Tate"
supposedly "leading" Washington's playoff odds by 2h, or Minnesota's
division odds "leading" a 2028 Republican nomination market. The screen now
applies this robustness test by default.

## What this implies for a strategy
1. **Don't taker-chase post-game drift on REST polling.** The numbers above
   show it loses.
2. **The most promising direction is maker-side.** Post-game spreads in win
   totals, playoff and seed markets are 3-13c, and the residual drift of
   0.4-3c is predictable in sign from the game result. A bot that re-quotes
   these markets first after a game ends, skewed toward the result-implied
   fair price, earns the spread instead of paying it, at 1/4 the fee
   (maker 0.0175 vs taker 0.07). Risk: adverse selection from faster or
   better-informed traders.
3. **NFL is the outlier.** It has larger residual drift (+3.3c in win
   totals) and wider books, but only 11-16 games in this window. Collect more
   weeks before deciding.
4. **To measure the sub-minute burst,** record the WebSocket order book for
   the game market plus its linked futures through the last 10 minutes of
   games. The REST candles here can't resolve it.
5. **Run the scanner daily** to build the sample. Ten days is short for NFL
   and college sports.

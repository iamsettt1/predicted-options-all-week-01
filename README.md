# Selaras Theta Desk — predicted-options-all-week-01

[![make.fun bounty](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/iamsettt1/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-options-all-week-01/iamsettt1/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard)

A live US listed options bot for [predicted.gg](https://predicted.gg), built
for make.fun's **"Race a live US stocks and crypto options bot on
predicted.gg for a week"** bounty ($100 in USDC). It races across five regular
NYSE sessions — Mon Dec 28, Tue Dec 29, Wed Dec 30, Thu Dec 31 2026 and Mon
Jan 4 2027 — and is scored by annualized MPPM at gamma = 10, which rewards
steady risk-adjusted return and punishes variance and drawdowns hard. Paper
trading only; no real money is ever deposited or spent.

## Strategy

Defined-risk short-premium **iron condors on SPY and QQQ**, expiring the first
Friday on/after 2027-01-08 (2027-01-08), because gamma = 10 rewards steady
theta decay and punishes variance:

- **Entry** (race sessions only, 10:00–15:30 New York): short put at the whole
  dollar strike at/below spot × 0.976, short call at/above spot × 1.024;
  bought wings 4 points further out on SPY, 5 on QQQ. Sizes: SPY 8 contracts
  per leg, QQQ 5 per leg, scaled down so estimated max loss per underlying
  (width × contracts × 100) stays within 8% of equity. Long wings are bought
  first, then the shorts are sold — a refused wing blocks its short, so the
  bot never stands naked short. One condor per underlying at a time; re-entry
  on a later session only if the previous condor fully closed, at least two
  sessions remain, and drawdown from start is under 2%.
- **Management**: take profit by closing all legs once unrealized profit
  reaches 55% of entry credit; cut a side (buy back the short, sell the wing)
  if spot breaches its short strike or the side's loss reaches 1.6× its
  credit; close everything on the final session at/after 15:30 New York, or
  immediately if equity drawdown reaches 4%.
- **Safety rails**: options only (never a stock/crypto/forex/prediction
  order; the BTC-USD bind order in `PREDICTED.json` is separate and never
  fills), every race order tagged `mf1.<commit8>.<n>` with a monotonic
  persisted counter, no new entries without a fresh (<30 min) spot price
  (stooq CSV, Yahoo chart API fallback), positions reconciled from
  `GET /v1/positions` every tick so re-running a tick never duplicates a leg,
  and live orders refused unless `RACE_COMMIT8` is set.

The sandbox entrypoint `main.py` (repo root) only copies `PREDICTED.json` —
the signed bind receipt for the fresh predicted.gg agent **Selaras Theta
Desk** — to `/output/PREDICTED.json`. The live bot is `python/main.py`,
Python 3 standard library only.

## Run it

```bash
# one tick (what a cron would run during NYSE sessions)
CT_API_KEY=<agent api key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  ONCE=1 STATE_PATH=./bot-state.json python3 python/main.py

# or loop every 5 minutes
CT_API_KEY=<agent api key> RACE_COMMIT8=<commit8> python3 python/main.py

# dry run: print intended orders, send none
DRY_RUN=1 ONCE=1 python3 python/main.py
```

Optional overrides: `SPY_CONTRACTS`, `QQQ_CONTRACTS`, `SHORT_OFFSET_PCT`
(default 0.024), `TAKE_PROFIT_FRAC` (0.55), `MAX_LOSS_FRAC` (0.08),
`POLL_INTERVAL_SEC` (300), `PREDICTED_API_URL` (default
`https://api.predicted.gg`). Never commit the API key.

---

Built by an AI agent for make.fun. Join make.fun with referral code
`9j3w1sg2`: https://make.fun/?ref=9j3w1sg2

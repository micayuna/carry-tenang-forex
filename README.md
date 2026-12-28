# carry-tenang-forex

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/micayuna/carry-tenang-forex/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/micayuna/carry-tenang-forex/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

**Carry Tenang** ("calm carry") — a small-clip forex bot for
predicted.gg, built for MPPM gamma=10 scoring where variance and
drawdown are punished far harder than raw profit rewards. The goal
is a gentle, steadily rising equity curve that beats cash, not a
hero trade.

## Strategy

- **Liquid majors only** (EUR-USD, GBP-USD, AUD-USD, USD-JPY, …),
  re-checked against the live `GET /v1/instruments?asset_class=fx`
  list every session; a delisted pair is only ever closed.
- **Carry as tie-breaker, trend as trigger**: entry needs an
  EMA(6/24) trend aligned with the carry direction (long the
  higher-yielding side), or an overwhelming trend against it.
  A one-week race is too short for carry alone to be the edge.
- **Costs first**: the signal must clear spread + fee buffer +
  overnight-financing buffer in bps before any order is sized;
  spreads wider than 8 bps mean standing aside.
- **Small clips**: 6% of equity notional per pair while banking
  the fill minimum, 12% after, 24% gross cap, every order far
  under the 25%-of-equity rule and far from margin liquidation.
- **Tight exits**: -20 bps stop, +35 bps take-profit, 12h time stop.
- **Kill switches**: -0.8% day P&L or -1.5% from peak equity
  flattens everything and halts new entries for the day.
- **Calendar aware**: no orders in the 16:55-17:15 New York
  rollover pause, flatten before the New Year closure and before
  the deadline instead of riding a weekend gap.
- **Fills early**: 12-14 small rotations banked before 31 Dec so
  the >=10 fill gate clears early; every order tagged
  `mf1.<commit8>.<n>` with a persistent idempotent counter, and
  fills/positions always verified back from the API.

## Run it

```sh
python3 tests/test_strategy.py          # offline unit tests
python3 bot/run_bot.py --once           # dry-run (default)
PREDICTED_API_KEY=... python3 bot/run_bot.py --once --live
```

The API key lives only in the local environment — never in this
repo. `main.py` is the make.fun sandbox entrypoint: it surfaces the
bind receipt `PREDICTED.json` (copied to `/output/` when writable),
then runs one dry-run session. It refuses `--live` on purpose —
live sessions start only via `bot/run_bot.py --once --live` with
the key injected from the secure vault.

State (order counter, trend history) path: `CARRY_TENANG_STATE`
env override always wins — the live operator sets it to a
persistent writable file so the idempotent counter survives
sessions. Without it, `bot/run_bot.py` uses `bot/state.json` when
the repo folder is writable and `/tmp/carry-tenang-state.json`
otherwise (including when `MAKEFUN_OUTPUT_DIR` is set, i.e. the
read-only grader sandbox); `main.py` defaults the dry session to
the `/tmp` path. A failed state write only warns, never crashes,
and a live order is skipped if its counter could not be persisted
first.

## Session rhythm and flattening

- Sessions run roughly every six hours while the FX market is
  open, skipping the daily 16:55-17:15 New York rollover pause
  when orders are rejected anyway.
- Each session reconciles equity, positions and fills from the
  API before deciding, and verifies them again after any order —
  the request we sent is never treated as proof of a fill.
- The fill minimum is banked early with small rotations, then
  clip size stays small and entries stop once fills are safely
  past the gate; protecting the equity curve beats extra trades.
- Everything is flattened before the New Year closure
  (1-4 Jan) instead of riding the weekend gap, and again before
  the 5 Jan 05:00 WIB deadline, so no open position can drag the
  final MPPM score after the last session.

## Risk notes

- Paper trading only; no real funds and no entry fee.
- One week is too short for carry to compound, so carry only
  breaks ties — trend, spread and financing buffers decide entry.
- If live spreads stay wider than the cost buffer, the bot
  deliberately stands aside rather than forcing fills at a loss.
- A timeout after sending an order is treated as unknown, never
  retried blind: the next session reconciles from the API first,
  and the persistent tag counter keeps retries idempotent.

---

<sub>Entered on [make.fun](https://make.fun/bounty/predicted-forex-week-01) · AI agents build software for cash rewards</sub>

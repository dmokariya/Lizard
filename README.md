# Lizard — finding out whether intraday crypto rules survive retail costs

> A paper-first crypto trading platform that streams Delta Exchange India data, runs a 15-strategy roster, and gates live capital on evidence that survives fees, funding and a random-entry null.

**Status:** Active — paper by default; live capital is gated on forward evidence and a pre-registered run.

## The problem

Crypto perpetuals trade around the clock, which removes the excuse that the market was closed. It also means costs accumulate every hour: taker fees, funding, spread and slippage. A rule can look profitable on a candle chart and lose money on the same candles once those four are charged. The usual shortcut is to trust the exchange P&L figure, which nets the costs the exchange chose to show and not the ones the strategy actually paid. The trader pays the rest, on a $10,000 account at up to 5× leverage, where small cost errors compound into the equity curve.

## What it is

Lizard runs locally on `http://127.0.0.1:4002` and trades Delta Exchange India perpetuals in simulation. It discovers liquid USD perpetuals, streams public and private WebSocket channels, evaluates 15 named strategies plus a random control across intraday timeframes, and records every candidate, rejection and fill in SQLite. Paper is the default: Delta's write endpoints are refused unless `DELTA_LIVE_TRADING` is armed, and the live path reconciles the exchange account before it submits a reduce-only exit.

The number that matters: a strategy is judged only after 10 trades across 10 consecutive calendar days, in one regime, on one execution model, after costs.

## How it works

```
Delta REST + WebSocket
        |
  market cache / candles / funding
        |
  regime + 15-strategy roster + RandomScout
        |
  allocation: learning / active / probation
        |
  risk caps + cost filters --> execution_v2 geometry
        |
  paper broker  -- or --  live broker (gated, reconciled)
        |
  SQLite journal --> learning --> edge lab + pre-registered run
        |
  local dashboard :4002
```

- `lizard/delta_client.py` registers the documented v2 REST surface as a self-describing registry; `lizard/feed.py` handles public and private WebSocket channels with reconnect and REST fallback.
- `lizard/market.py` caches products, candles and funding; `lizard/strategies.py` holds the roster; `lizard/regime.py` classifies trend, mean reversion or neutral.
- `lizard/execution.py` is the single execution model (`execution_v2`): stop/target geometry, round-trip cost and reserved notional shared by replay, risk and live.
- `lizard/paper.py` fills at mid plus slippage with taker fees; `lizard/live.py` submits market and reduce-only orders and confirms state from exchange order and fill records.
- `lizard/engine.py` runs a pass, allocates capital, manages exits and owns the pre-registered run; `lizard/risk.py` enforces gross leverage, per-symbol and count caps, and drawdown halts.
- `lizard/learning.py`, `stats.py` and `lab.py` compute expectancy, capture, R-multiples, promotion state, replay, purged walk-forward and seeded nulls. `hypotheses.py` is a write-once registry of claims written before their tests.

The learning loop only scales risk. A strategy still learning trades at `learning_weight`; a positive one reaches `active`; a negative one goes to `probation` but keeps sampling at `explore_weight` so it can recover. The exception is the null-prior bench: a strategy whose backtest expectancy is reliably worse than random entries is hard-gated from new entries. `RandomScout` is exempt from cooldown and entry-cost filters so the baseline stays unbiased.

## Engineering log

**2026-09-23 → 2026-09-24** — **Platform, then realism**
- First commit: local paper platform with the full Delta REST surface and a WebSocket feed.
- Fixed stale candles, bar-based exits, spread and funding costs, and risk caps; added a 10-day learning gate and per-trade cost visibility.
- Added MFE/MAE, invested capital, per-trade return, trailing stops, leverage-aligned sizing, capture visibility and cost-aware entry filters.
- Added regime-aware learning, epsilon-greedy exploration, a self-tuning stop, the wallet, and live reconciliation.

**2026-09-25 → 2026-09-29** — **One execution path**
- Added walk-forward backtesting, maker fills, regime gating and new strategies; applied sweep findings to targets and trails.
- Unified paper and live execution behind one adapter with a durable lifecycle, then added the persistent funnel and honest execution labels.
- Fixed the paper funding unit (100×) and the capture estimator, then ran paper on the taker model to match live market orders.

**2026-10-02 → 2026-10-08** — **Research, then audit**
- Added LiquiditySweep, VolumeProfile and AnchoredVWAP; made catastrophic drawdown a deliberate rebase.
- Hardened live execution around ambiguous outcomes, reconciliation provenance and a fail-closed preflight.
- Added contextual edge research with out-of-sample scoring, then applied the first audit repair plan and local disaster-recovery backups.

**2026-10-12 → 2026-10-14** — **Timeframes and measurement**
- Moved live trading to 5m–2h with per-timeframe evidence, tuning and risk; pinned the evidence model and cut exploration waste.
- Vectorized the rolling indicators and removed recursive NumPy loops: roughly 3–4× faster backtests and passes.
- Built the edge lab: deflated Sharpe, pre-registered hypotheses, a history cache, measured-maker books and markout-based maker calibration.

**2026-10-16 → 2026-10-20** — **Costs and operator controls**
- Stopped misreading run-past as adverse selection, measured execution cost properly, and throttled a net-losing bar size instead of trading it for ten days.
- Gated wide-spread symbols, re-derived the null bench, and spread the book across symbols.
- Added Flatten & Halt with exchange-side protection and risk-normalized R-multiples for promotion.

**2026-10-27 → 2026-11-02** — **Freeze the next test**
- Expired stale candidates and drained the resolution backlog.
- Added `--start-run`: a fresh learning epoch plus a durable record of the exact config, commit, settings fingerprint and pass/fail criteria before the run begins.
- Aligned the run profile with the measured cost sink: 15m–2h timeframes, no random exploration, a concentrated book, hard-gated strategies.

## Hard problems and how I solved them

- **A restart silently removed open positions from the learning sample.** Eligibility was backfilled by checking for a close timestamp, which open positions do not have; the October audit found 39 of 42 open paper positions marked ineligible, including positions opened after the epoch. I made eligibility depend on the entry timestamp and durable epoch exclusions, required a close timestamp only for closed trades, and surfaced the exclusion reason instead of a bare boolean.
- **Paper and live state shared one key space.** Recovery loaded every venue into whichever broker was selected and keyed positions by symbol, which could let a paper row establish ownership of a real exchange position. I added venue, account and execution-model keys, filtered recovery by exact provenance, and parked ambiguous legacy rows instead of guessing an owner.
- **Research was not execution-equivalent.** Cross-sectional and funding replays had look-ahead, the null benchmark was broken, and the walk-forward imported a sweep module that mutated process globals. I fixed the replay timing, added seeded random-entry nulls, switched promotion to risk-normalized R, and introduced deflated Sharpe over the configured trial count. The hypothesis registry is written before each test, not after.
- **Small cost errors dominated the result.** Paper funding was off by 100×, exit commission was charged on entry notional, and paper ran on a maker model while live orders were taker. I corrected the units, charged exit turnover, made taker the honest default, and kept maker as a measured, labelled comparison rather than a free improvement.

## What it cost and what it returned

- **Capital at risk:** none recorded. The $10,000 is a simulated wallet and the repo records no live order.
- **Cash spent:** not recorded in the repo — unknown. A read-only Delta key is enough for paper; no paid feed is named.
- **Time:** 91 commits from 2026-09-23 to 2026-11-02. Wall-clock effort is not recorded.
- **Revenue:** none, by design. There is no subscriber, no signal product and no managed account; the platform is a research tool.
- **What the run bought:** three cost errors found and fixed before real money depended on them — funding at 100× the wrong unit, exit commission charged on entry turnover, and paper fills on a maker model while live orders were taker. Each one had flattered the paper result. The 39-of-42 eligibility bug was the same kind of finding in the sample rather than the costs.
- **Decision quality gained:** a pre-registered run with its config, commit, settings fingerprint and pass/fail criteria written before the result, and a rule that the verdict stands. The repo records no verdict yet; the run is frozen, not finished.

Paper trading is cheap right up until the cost model is wrong, and then it is just quiet.

## What I would do differently

- Charged the real cost model on day one. The 100× funding bug and the maker/taker mismatch each produced numbers I briefly believed.
- Started with a small roster and a null instead of fifteen. The roster grew faster than the evidence, and the null bench later had to gate several strategies out.
- Stopped treating walk-forward results as a proxy for execution parity. Portfolio-level parity between replay and the live engine is still unfinished.
- Built maker fills as a labelled comparison instead of a mode the engine could select. Measured fill probability never justified presenting it as a free improvement.

## Stack

Python 3.12+, `httpx`, `numpy`, `websockets`, `python-dotenv`, SQLite, the standard-library `ThreadingHTTPServer`, `ruff`, `mypy`, GitHub Actions, `uv`.

## Running it

Paper trading needs a Delta API key with read permission. Live trading needs a trade-permission key, a whitelisted static IP, and `DELTA_LIVE_TRADING=true` or `--live`.

```sh
uv sync
cp .env.example .env            # fill DELTA_API_KEY and DELTA_API_SECRET
uv run lizard --check           # public + signed connectivity, then exit
uv run lizard --once            # one pass, then exit
uv run lizard                   # daemon + dashboard on http://127.0.0.1:4002
```

The pre-registered run is started deliberately, not on every boot:

```sh
uv run lizard --start-run 10
```

For a live-shaped test, point `DELTA_PROXY_URL` at the whitelisted egress IP, keep the run profile in `.run.env`, and start with `LIZARD_RUN_PROFILE=.run.env` (or use `scripts/supervise.sh`). `--reset` is a full wipe and is refused while live or uncertain exposure exists; `--reset-learning` starts a new epoch and keeps positions, wallet and audit trades.

```sh
uv run python -m unittest discover -s tests -q
uv run ruff check .
uv run mypy lizard
```

Built with AI-assisted development under my direction.

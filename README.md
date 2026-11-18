# Lizard — a local crypto paper-trading platform for Delta Exchange

> A paper-first crypto trading platform that streams Delta Exchange India data, runs a 15-strategy roster, and gates live capital on evidence that survives fees, funding and a random-entry null.

**Status:** Active — paper trading by default; live capital is gated on forward evidence and a pre-registered run.

*Solo project, built with AI-assisted development under my direction. Written engineering standards and recorded agent playbooks kept each change reviewable.*

## What it is

Lizard runs locally on `http://127.0.0.1:4002` and trades Delta Exchange India perpetuals in simulation. It discovers liquid USD perpetuals, streams public and private WebSocket channels, evaluates 15 named strategies plus a random control across intraday timeframes, and records every candidate, rejection and fill in SQLite.

Paper is the default. Delta's write endpoints are refused unless `DELTA_LIVE_TRADING` is armed (or `--live` is passed), and the live path reconciles the exchange account before it submits a reduce-only exit. A paper position is never treated as proof of exchange ownership.

The part I care about most is the evidence loop: cost-aware entry filters, an epoch-based learning ledger, a pre-registered run with a frozen pass/fail rule, and a dashboard that shows why a strategy was promoted, demoted or skipped.

## Why I built it

I wanted a market where the exchange API is a finite, documented surface, so the experiment could be about execution and evidence rather than integration archaeology. Delta is small enough to wrap completely, and crypto trades around the clock, which removes the "the market was closed" excuse from a bad result.

The question was concrete: do common intraday crypto rules survive retail costs at a $10,000 paper wallet, and does passive execution beat taker execution once fill probability is measured rather than assumed? The platform is built so that either answer is allowed to win.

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

- `lizard/delta_client.py` registers the documented v2 REST surface as a self-describing registry; `lizard/feed.py` handles the public and private WebSocket channels with reconnect and REST fallback.
- `lizard/market.py` caches products, candles and funding; `lizard/strategies.py` holds the roster; `lizard/regime.py` classifies trend, mean reversion or neutral.
- `lizard/execution.py` is the single execution model (`execution_v2`): stop/target geometry, round-trip cost and reserved notional shared by replay, risk and live.
- `lizard/paper.py` fills at mid plus slippage with taker fees; `lizard/live.py` submits market and reduce-only orders and confirms state from exchange order/fill records.
- `lizard/engine.py` runs a pass, allocates capital, manages exits, and owns the pre-registered run; `lizard/risk.py` enforces gross leverage, per-symbol and count caps, and drawdown halts.
- `lizard/learning.py` and `lizard/stats.py` compute expectancy, capture, R-multiples and promotion state; `lizard/lab.py` ties replay, purged walk-forward and seeded nulls into one edge-lab run.
- `lizard/hypotheses.py` is a write-once registry of claims written before their tests; `lizard/store.py` is the SQLite journal; `lizard/web.py` is the dashboard.

The learning loop only scales risk. A strategy that is still learning trades at `learning_weight`; a positive one reaches `active`; a negative one goes to `probation` but keeps sampling at `explore_weight` so it can recover. The one exception is the null-prior bench: a strategy whose backtest expectancy is reliably worse than random entries is hard-gated from new entries. The random control, `RandomScout`, is exempt from the cooldown and entry-cost filters so the baseline stays unbiased.

## Engineering log

**2026-09-23 → 2026-09-24** — **Platform, then realism**
- First commit: local paper platform with the full Delta REST surface and a WebSocket feed.
- Fixed stale candles, bar-based exits, spread/funding costs and risk caps; added a 10-day learning gate and per-trade cost visibility.
- Added MFE/MAE, invested capital and per-trade return, then trailing stops, leverage-aligned sizing, capture-ratio visibility and cost-aware entry filters.
- Added regime-aware learning, epsilon-greedy exploration, a self-tuning stop, the wallet, and live reconciliation.

**2026-09-25 → 2026-09-29** — **One execution path**
- Added walk-forward backtesting, maker fills, regime gating and new strategies; applied sweep findings to targets and trails.
- Unified paper and live execution behind one adapter with a durable trade lifecycle, then added the persistent funnel and honest execution labels.
- Introduced a permanent learning epoch with pre-epoch position isolation, backfilled eligibility, and serialized epoch updates under the store lock.
- Fixed the paper funding unit (100×) and the capture estimator, then ran paper on the taker model to match live market-order execution.

**2026-10-02 → 2026-10-08** — **Research, then audit**
- Added LiquiditySweep, VolumeProfile and AnchoredVWAP; guarded self-tuning to profitable strategies; made catastrophic drawdown a deliberate rebase.
- Hardened live execution around ambiguous outcomes, reconciliation provenance and a fail-closed preflight.
- Added contextual edge research: a dislocation dataset, out-of-sample scoring, bounded allocation, and NULL rather than zero for unavailable features.
- Applied the first audit repair plan covering integration, learning/edge evidence, live safety and dashboards; added local disaster-recovery backups and a single-instance lock.

**2026-10-12 → 2026-10-14** — **Timeframes and measurement**
- Moved live trading to 5m–2h with per-timeframe evidence, tuning and risk; pinned the evidence model and cut exploration waste.
- Vectorized the rolling indicators and removed recursive NumPy loops, roughly 3–4× faster backtests and passes.
- Built the edge lab: deflated Sharpe, pre-registered hypotheses, a history cache, measured-maker books, and markout-based maker calibration.
- Added `FundingCarry` as a market-neutral strategy, then fixed look-ahead and a broken null in the cross-sectional and funding replays.

**2026-10-16 → 2026-10-20** — **Costs and operator controls**
- Stopped misreading run-past as adverse selection and measured execution cost properly; throttled a net-losing bar size instead of trading it for ten days.
- Gated wide-spread symbols, re-derived the null bench, and spread the book across symbols.
- Moved maker-panel measurement into the background so `/api/maker` returns immediately, and fixed a broken dashboard ternary.
- Added Flatten & Halt with exchange-side protection, audit fixes, and risk-normalized R-multiples for promotion.

**2026-10-27 → 2026-11-02** — **Freeze the next test**
- Expired stale candidates and drained the resolution backlog.
- Added `--start-run`: a fresh learning epoch plus a durable record of the exact config, commit, settings fingerprint and pass/fail criteria before the run begins.
- Aligned the run profile with the measured cost sink: 15m–2h timeframes, no random exploration, a concentrated book, and hard-gated strategies.

## Hard problems and how I solved them

- **A restart silently removed open positions from the learning sample.** Eligibility was backfilled by checking for a close timestamp, which open positions do not have; the October audit found 39 of 42 open paper positions marked ineligible, including positions opened after the epoch. I made eligibility depend on the entry timestamp and durable epoch exclusions, required a close timestamp only for closed trades, and surfaced the exclusion reason instead of a bare boolean.
- **Paper and live state shared one key space.** Recovery loaded every venue into whichever broker was selected and keyed positions by symbol, which could let a paper row establish ownership of a real exchange position. I added venue, account and execution-model keys, filtered recovery by exact provenance, and parked ambiguous legacy rows instead of guessing an owner.
- **Research was not execution-equivalent.** Cross-sectional and funding replays had look-ahead, the null benchmark was broken, and the walk-forward imported a sweep module that mutated process globals. I fixed the replay timing, added seeded random-entry nulls, made the replay's scope explicit ("independent fixed-notional strategy replay; not a shared portfolio"), switched promotion to risk-normalized R, and introduced deflated Sharpe over the configured trial count. The hypothesis registry is written before each test, not after.
- **Small cost errors dominated the result.** Paper funding was off by 100×, exit commission was charged on entry notional, and paper ran on a maker model while live orders were taker. I corrected the units, charged exit turnover, made taker the honest default, and kept maker as a measured, labelled comparison rather than a free improvement.

## What I would do next

- Let the pre-registered run finish and record its verdict as written. No extension, no re-tuning of the criteria after seeing the result.
- Finish portfolio-level parity between replay and the live engine — shared leverage, one-symbol ownership, cooldowns, fairness and allocation — before treating walk-forward numbers as deployable.
- Replace the guessed reconciliation field mappings in `lizard/reconcile.py` with mappings verified against real `wallet_balances` and `positions_margined` responses, as `LIVE.md` already requires.
- Keep the maker book only if measured fill probability continues to justify it; otherwise delete the mode rather than leave a flattering theoretical option in the UI.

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

For a live-shaped test, point `DELTA_PROXY_URL` at the whitelisted egress IP, keep the run profile in `.run.env`, and start the process with `LIZARD_RUN_PROFILE=.run.env` (or use `scripts/supervise.sh`). `--reset` is a full wipe and is refused while live or uncertain exposure exists; `--reset-learning` starts a new epoch and keeps positions, wallet and audit trades.

```sh
uv run python -m unittest discover -s tests -q
uv run ruff check .
uv run mypy lizard
```

Built with AI-assisted development under my direction.

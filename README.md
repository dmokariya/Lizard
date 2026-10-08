# Lizard

A local crypto trading platform for **Delta Exchange India**, built the simple, SDK-first way. It
reads **live market data** from Delta, runs a broad roster of common crypto strategies as
**paper trades** (simulated fills at mid/last + fee + slippage), places and exits orders, and
**learns/adapts** from the evidence it accumulates.

Everything runs locally on `http://127.0.0.1:4002`. The strategy engine never sends real
orders; Delta's write endpoints are locked unless you explicitly enable live trading.

## What it does

- Discovers the most-liquid USD perpetuals from Delta (ranked by 24h turnover).
- Runs 9 named strategies (plus a random baseline) across intraday timeframes (5m/15m),
  exploring broadly and randomly.
- Opens paper positions with ATR-based stops and reward:risk targets; closes on stop/target/time.
- Intraday focus: takes profit on target, exits losers on stop/time, and rolls into the next trade.
- Records every trade in SQLite and scores each strategy by trades, win rate, expectancy, profit factor.
- Adapts allocation: `learning` (low sample → small risk), `active` (positive edge → full risk),
  `probation` (no edge → reduced risk, but keeps sampling at `explore_weight` so it can recover).
- **All strategies keep trading** — learning state only scales risk, it never benches a strategy.
  Unproven pairs trade at `learning_weight` (0.25), never the benched weight, so they gather their
  first 10 samples at meaningful size.
- **Epsilon-greedy exploration**: while a (strategy, regime) pair is still learning, a fraction
  (`explore_epsilon`, 0.2) of its entries are random coin-flip trades (reason `epsilon-explore`),
  so it samples the market before committing to its own signal.
- **Self-tuning stop**: once a strategy has a full sample, its ATR stop multiplier adapts to its
  realised capture — low capture widens the stop (giving winners room), high capture tightens it
  (locking profit sooner), bounded by `tune_min_mult`/`tune_max_mult`. The Strategies table shows
  the current multiplier (`*` marks a self-tuned value).
- **Regime-aware learning**: every pass detects the market regime (`trend` / `mean_reversion` /
  `neutral`) from price vs the long MA and ATR, and each (strategy, regime) pair is assessed
  independently — so a strategy can be `active` in trend but still `learning` in mean-reversion.
  Each trade is tagged with the regime it opened in.
- **Capture-aware demotion**: a strategy that keeps very little of its favourable moves
  (`avg_capture` < 0.30) is demoted to probation even if it is nominally profitable, so capital is
  withheld until it learns to retain profit.
- Promotion/demotion is decided only after a (strategy, regime) pair has taken **10 trades across
  10 continuous calendar days** (`min_sample_size` / `promotion_days`).
- **Fair allocation**: when several strategies signal on the same symbol, it goes to the least
  represented one (fewest open positions, then fewest lifetime trades) rather than a random
  first-wins race.
- **No position cap**: the book is bounded only by `max_total_leverage` (5x), not a position
  count — so up to ~20 concurrent positions are allowed and each (strategy, regime) pair can gather
  enough samples to graduate from learning.
- RandomScout is a control group: it runs at reduced risk, is capped to `max_random_positions`
  concurrent positions, and `random_reserve` slots are filled with it *before* signal strategies so
  the baseline always samples instead of only seeing leftover capacity.
- **Cost-aware entry filters**: after a trade closes, that strategy-symbol pair is paused for
  `reentry_cooldown_min` (15) so chop is not immediately re-entered, and a trade is skipped when its
  stop distance is smaller than `min_risk_cost_mult` (3) x the round-trip execution cost
  (fees + slippage + spread). RandomScout is exempt from both filters so the control sample stays
  unbiased. The dashboard shows running **Entry Skips** counts.
- **Wallet**: the paper account is a wallet — it starts at `starting_equity` (10,000) and the
  broker sizes every position from the live wallet balance, so it can only trade what is actually
  in the wallet. Realized gains flow back into it, and you can deposit/withdraw from the dashboard
  (persisted to the store, so the balance survives restarts). The Wallet panel shows balance,
  deposits, withdrawals, realized PnL, and the transaction history.
- **Live reconciliation**: with `DELTA_LIVE_TRADING` armed, the broker stops paper trading and
  **mirrors the provider** — it pulls the real wallet balance and margined positions from Delta on
  every cycle and adopts them, so the dashboard, wallet, leverage and positions all reflect the
  true account. The **Live Reconciliation** panel shows the live balance, the paper-vs-live drift,
  and the real open positions; if the provider data can't be parsed the previous state is kept.
- **PnL dashboard tab**: splits every closed trade into **today** vs **all-time** at the day
  boundary (`pnl_day_offset_hours`, default UTC midnight), and into **winning vs losing** lists
  (today's winners/losers and prior-day winners/losers separately). Fees are broken out line-by-line
  (entry fee, exit fee, slippage, spread, funding) so charges never hide inside net PnL.
- Professional local dashboard with **Start / Stop trading** buttons, live equity/PnL,
  open positions, current regime, per-strategy learning decisions, an **Open Questions** panel
  (cooldown/width skips, low capture, strategies still learning, regime, costs-vs-PnL), and full
  trade history.
- **Full Delta API coverage**: every documented v2 REST endpoint is registered and wired in
  (assets, indices, products, tickers, option chain, order book, public trades, stats, candles,
  sparklines, settlement prices, orders, order history, fills, positions, wallet, subaccounts,
  preferences, leverage, MMP, heartbeats, rate-limit quota). The **Delta API** dashboard tab
  lists them all, shows live account data, and can call any of them on demand.
- **Live WebSocket feed**: streams every documented Delta channel — public (`ticker`, `ob_l1`,
  `ob_l2`, `ob_updates`, `trades`, `mark_price`, `candlesticks`, `spot_price`,
  `spot_30mtwap_price`, `funding_rate`, `product_updates`, `system_status`) and private
  (`margins`, `positions`, `orders`, `user_trades`, `v2/user_trades`, `portfolio_margins`,
  `mmp_trigger`). The **Live Feed** dashboard tab shows connection health, the channel catalog,
  latest message per channel, and a live message stream.

## Strategies

Each strategy declares the Delta endpoint it derives signals from, and the engine fetches exactly
that data (`BaseStrategy.endpoints`), so the feed matches what the strategy's name implies.

| Name | Style | Delta endpoint |
| --- | --- | --- |
| MomentumRider | Trend following (EMA stack + trend MA) | `candles` |
| GoldenCross | EMA fast/slow crossover | `candles` |
| BreakoutBlitz | N-bar high/low breakout | `candles` |
| ReversionReaper | Z-score mean reversion | `candles` |
| RSISwing | RSI overbought/oversold | `candles` |
| SqueezePlay | Bollinger Band squeeze breakout | `candles` |
| VolumeVortex | Volume spike + directional candle | `candles` (OHLCV volume) |
| TrendTrail | Supertrend flip | `candles` |
| FundingFarmer | Fade extreme funding rates (z-score) | `candles` (`FUNDING:` history) |

## Requirements

- Python 3.12+ (managed via `uv`)
- A Delta Exchange India API key (read-only is enough for paper trading)

## Setup

```bash
uv sync                      # install deps into .venv
cp .env.example .env         # then edit .env and fill DELTA_API_KEY / DELTA_API_SECRET
```

The `.env` also carries `DELTA_PROXY_URL` — route **all** Delta traffic through a stable,
whitelisted IP (required for trading-permission keys; harmless for read-only keys).

## Run

```bash
uv run lizard --check        # verify connectivity + key, then exit
uv run lizard --once         # one pass, then exit
uv run lizard                # daemon loop + dashboard on http://127.0.0.1:4002
uv run lizard --reset        # wipe learning history
```

### Options

| Flag | Description |
| --- | --- |
| `--once` | run a single pass and exit |
| `--check` | test Delta public + signed connectivity and exit |
| `--reset` | clear the SQLite learning history and exit |
| `--interval N` | override loop interval (seconds) |
| `--port N` | dashboard port (default `4002`) |
| `--no-web` | disable the dashboard |
| `--live` | arm Delta's live write endpoints for this run (see below) |
| `--debug` | verbose logging |

## Delta API coverage

Lizard implements Delta Exchange India's complete v2 REST surface (50 endpoints) as a
self-describing registry in `lizard/delta_client.py`. The dashboard's **Delta API** tab
enumerates every endpoint, auto-refreshes the read ones, and lets you invoke any of them.

Read endpoints always work. **Write endpoints** — place/edit/cancel orders, bracket and batch
orders, leverage, position margin, auto-topup, close-all, subaccount transfers, trading
preferences, margin mode, MMP and heartbeats — are locked by default and only execute when live
trading is explicitly enabled:

```bash
uv run lizard --live             # or set DELTA_LIVE_TRADING=true in .env
```

Without that flag every write call is refused with a `live_trading_disabled` error, so the
platform stays paper-safe. Live write calls are logged as `LIVE TRADING call:` in `lizard.log`.

### WebSocket feed

The feed is on by default and uses `wss://public-socket.india.delta.exchange` for public
channels and `wss://socket.india.delta.exchange` for authenticated private channels (HMAC
`key-auth`). It reconnects automatically and degrades to REST-only if `websockets` is missing.
Disable with `LIZARD_FEED=false`. WebSocket traffic uses `DELTA_WS_PROXY_URL` when set, otherwise
falls back to `DELTA_PROXY_URL`.

## Configuration

Edit `lizard/config.py` for strategy tuning: `starting_equity` (10,000 — initial wallet),
`risk_pct` (default 2%), `reward_risk` (1.0),
`max_open_positions` (100 soft cap — the leverage bound is what limits the book),
`max_total_leverage` (5x), `max_drawdown_pct` (25% soft pause on new entries),
`max_drawdown_from_peak_pct` (45% hard flatten + halt),
`universe_size`, `min_sample_size` (10), `promotion_days` (10), `promote_profit_factor` (1.2),
`max_open_per_strategy` (20), `random_reserve` (1), `notional_frac` (0.25 — 20 positions at 5x),
the exit knobs `trail_trigger_r` (2.5) / `trail_distance_r` (1.5) and `max_holding_hours` (24h
time-exit), the cost-aware entry knobs `reentry_cooldown_min` (15) / `min_risk_cost_mult` (8.0),
the learning knobs `learning_weight` (0.25) / `explore_epsilon` (0.2), the self-tuning knobs
`tune_target_capture` (0.5) / `tune_min_mult` (1.0) / `tune_max_mult` (3.5), the regime knobs
`trend_ma` (200) / `atr_period` (14), ATR/RSI/BB periods, the intraday timeframe
set (`1m`, `5m`, `15m`), and the funding-extreme knobs `funding_zscore_period` (20) /
`funding_zscore` (2.0).

The risk/book, exit, entry-cost, learning-sample and daily-PnL-boundary knobs are also
overridable from the environment (see `.env.example`), with `LIZARD_PNL_DAY_OFFSET_HOURS`
setting the fixed offset from UTC midnight that defines the PnL/learning day (5.5 for IST).
Strategies whose null-prior backtest is reliably worse than coin-flip entries are hard-benched
via `bench_strategies` (currently TrendTrail, GoldenCross, ReversionReaper); they still manage
and exit whatever they already hold but take no new positions.

## Realism model

Paper P&L is deliberately pessimistic so the learner is not fed optimistic evidence:

- **Bar-based exits**: positions are walked against 1m candles; when one bar spans both the
  stop and the target the stop is assumed, and gaps through a level fill at the bar open.
- **Trailing stop**: once a trade is up by `trail_trigger_r` (1.0) x its initial risk, the stop
  trails the best price by `trail_distance_r` (0.75) x risk (so it is at/above breakeven at the
  trigger). Trailing exits are labelled `trail` in the UI.
- **Costs**: half the quoted bid/ask spread plus `slippage_bps` on every fill, taker fees on
  both sides, and funding charged/received per settlement crossed while a position is held.
- **Per-trade cost breakdown**: every closed trade stores its entry/exit fees, slippage, spread
  and funding alongside gross and net PnL. The **Costs & Fees** panel (Overview) and the trade/
  exit/strategy tables show each component, its share of gross, and the total cost per trade.
- **Gross → costs → net**: realized PnL is reconciled on the dashboard as
  `gross PnL − total fees/costs = net PnL` (see the Realized PnL card and the Costs & Fees panel),
  so the fees and funding deducted from every trade are visible, not hidden inside the net number.
- **MFE / MAE / return**: while a position is open, 1m bars are walked to record the maximum
  favourable excursion (MFE) and maximum adverse excursion (MAE) in dollars, plus the return on
  the invested (notional) capital. Every trade row shows `Invested · MFE · MAE · Return %`, and the
  **Trade Excursions & Return** panel on the Overview aggregates avg/best/worst per strategy.
- **Capture ratio**: the share of the favourable move actually kept (`net PnL / MFE`) is tracked
  globally, per strategy and per exit reason, so it is visible whether stops/targets/trailing are
  leaving profit on the table.
- **Risk caps**: total notional is capped at `max_total_leverage`; new entries pause when
  mark-to-market equity falls `max_drawdown_pct` below its peak (existing positions keep being
  managed), and the book is flattened and trading halted at `max_drawdown_from_peak_pct`.
- **Candles are sorted oldest-first** before slicing, so signals always use the most recent
  bars (Delta returns candles newest-first).

## Data storage

`lizard.db` (SQLite) is created in the project root. Delete it (or `--reset`) to clear history.

## Disclaimer

Paper simulation only. No real orders are placed. Paper results differ from live trading (no
liquidation, funding capture, or live order-book fills). Nothing here is financial advice.

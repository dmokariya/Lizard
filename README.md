# Lizard

A local crypto trading platform for **Delta Exchange India**, built the simple, SDK-first way. It
reads **live market data** from Delta, runs a broad roster of common crypto strategies as
**paper trades** (simulated fills at mid/last + fee + slippage), places and exits orders, and
**learns/adapts** from the evidence it accumulates.

Everything runs locally on `http://127.0.0.1:4002`. Paper trading is the default and Delta's
write endpoints are locked. When `DELTA_LIVE_TRADING` is explicitly armed (or `--live` is passed),
the engine submits **real** reduce-only/market orders to Delta and reconciles them from exchange
fills; it never infers a live fill from last price.

## What it does

- Discovers the most-liquid USD perpetuals from Delta (ranked by 24h turnover).
- Runs 15 named strategies (plus a random baseline) across intraday timeframes (5m–2h),
  exploring broadly and randomly. The roster is listed below.
- Opens paper positions with ATR-based stops and reward:risk targets; closes on stop/target/time.
- Intraday focus: takes profit on target, exits losers on stop/time, and rolls into the next trade.
- Records every trade in SQLite and scores each strategy by trades, win rate, expectancy, profit factor.
- Adapts allocation: `learning` (low sample → small risk), `active` (positive edge → full risk),
  `probation` (no edge → reduced risk, but keeps sampling at `explore_weight` so it can recover).
- **Learning never benches a strategy** — it only scales risk. Unproven pairs trade at
  `learning_weight` (0.25), never the benched weight, so they gather their first 10 samples at
  meaningful size. Only the null-prior backtest bench below stops new entries.
- **Epsilon-greedy exploration**: while a (strategy, regime) pair is still learning, a fraction
  (`explore_epsilon`, 0.05) of its entries are random coin-flip trades (reason `epsilon-explore`),
  so it samples the market before committing to its own signal.
- **Self-tuning stop**: once a *profitable* strategy has a robust sample, its ATR stop multiplier
  adapts to realised capture — low capture widens the stop, high capture tightens it, bounded by
  `tune_min_mult`/`tune_max_mult`. Trail values are tuned only when trailing is already enabled;
  the tuner never re-enables a policy the operator disabled. The Strategies table shows the
  current multiplier (`*` marks a self-tuned value) and the tuned trail values.
- **Regime-aware learning**: every pass detects the market regime (`trend` / `mean_reversion` /
  `neutral`) from price vs the long MA and ATR, and each (strategy, regime) pair is assessed
  independently — so a strategy can be `active` in trend but still `learning` in mean-reversion.
  Each trade is tagged with the regime it opened in.
- **Capture-aware demotion**: a strategy that keeps very little of its favourable moves
  (`avg_capture` < 0.30) is demoted to probation even if it is nominally profitable, so capital is
  withheld until it learns to retain profit.
- Promotion/demotion is decided only after a (strategy, regime) pair has taken **10 trades across
  10 continuous calendar days** (`min_sample_size` / `promotion_days`).
- **Risk-normalized promotion**: the default gate ranks by **net R-multiple** (net PnL / initial
  risk), so position size, stop width and the learning weight a trade happened under do not bias
  the decision. ROI on invested notional and dollar expectancy stay visible beside it. Set
  `promotion_basis=roi` to compare a raw ROI gate, or `promotion_basis=dollar` for the old gate.
  Legacy trades without an initial-risk stamp keep the dollar gate until 10 R-stamped trades exist.
- **Fair allocation**: when several strategies signal on the same symbol, it goes to the least
  represented one (fewest open positions, then fewest lifetime trades) rather than a random
  first-wins race.
- The Strategies, Learning and Decisions tables show **R / Trade** next to **ROI / Trade**, so the
  risk-normalized gate and the raw-invested-capital comparison are visible together.
- **At-a-glance trade info**: open positions show initial risk, current ROI and R, MFE/MAE in both
  currency and % of deployed capital, hold time, and distance to stop/target. Closed-trade history
  carries the same excursion percentages, R-multiple, ROI and holding time.
- **Hard safety caps**: gross exposure is bounded by `max_total_leverage` (5x), a per-position /
  per-symbol cap, and `max_open_positions` (100, emergency count guard). The leverage bound is what
  normally limits the book (~20 positions at `notional_frac` 0.25).
- RandomScout is a control group: it runs at reduced risk, is capped to `max_random_positions`
  concurrent positions, and `random_reserve` slots are filled with it *before* signal strategies so
  the baseline always samples instead of only seeing leftover capacity.
- **Cost-aware entry filters**: after a trade closes, that strategy-symbol pair is paused for
  `reentry_cooldown_min` (15) so chop is not immediately re-entered, and a trade is skipped when its
  stop distance is smaller than `min_risk_cost_mult` (8) x the round-trip execution cost
  (fees + slippage + spread), and a symbol whose measured quoted spread exceeds `max_spread_bps`
  is refused. RandomScout is exempt from the cooldown and both entry-cost filters so the control
  sample stays unbiased. The dashboard shows running **Entry Skips** counts.
- **Wallet**: one paper account across every simulation model — it starts at `starting_equity`
  (10,000) and the broker sizes every position from the wallet balance. Switching `FILL_MODE`
  (taker/maker) does not change the balance; legacy NULL-model fills are included. Deposits and
  withdrawals are persisted and must leave margin for open positions. The Wallet panel shows
  balance, deposits, withdrawals, account realized PnL, and the transaction history.
- **Live reconciliation**: with `DELTA_LIVE_TRADING` armed, the broker stops paper trading and
  mirrors the real wallet/positions from Delta. Exits are submitted only after a successful
  reconciliation proves ownership; if the account read fails, protective exchange stops keep
  running but new journal-based exits are paused. The **Live Reconciliation** panel shows balance,
  paper-vs-live drift, external positions, conflicts and errors.
- **PnL dashboard tab**: splits every closed trade into **today** vs **prior local days** at the
  configured local-midnight boundary (`pnl_day_offset_hours`; 5.5 = IST / UTC+05:30), and into
  **winning vs losing** lists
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
| FundingFarmer | Fade extreme funding rates (z-score) | `candles` + `FUNDING:` history |
| FundingCarry | Long lowest-funding / short highest-funding perps | `candles` + funding |
| CrossSection | Long weakest / short strongest relative momentum | `candles` |
| OrderFlow | L1 order-book imbalance | `candles` + live top-of-book |
| LiquiditySweep | Failed sweep of a prior swing extreme | `candles` |
| VolumeProfile | Fade outside the volume value area | `candles` (OHLCV) |
| AnchoredVWAP | Rolling-VWAP reclaim continuation | `candles` |
| RandomScout | Random-direction control baseline | `candles` |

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
uv run lizard --reset          # FULL WIPE: trades, wallet, positions, orders, research
uv run lizard --reset-learning # fresh learning epoch; keeps positions/wallet/audit trades
```

### Options

| Flag | Description |
| --- | --- |
| `--once` | run a single pass and exit |
| `--check` | test Delta public + signed connectivity and exit |
| `--reset` | full wipe: trades, wallet, positions, orders and research; refused while live/uncertain exposure exists |
| `--reset-learning` | start a fresh learning epoch, preserving positions, wallet and audit trades |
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
`max_open_positions` (100 hard count guard — the leverage bound normally limits the book),
`max_total_leverage` (5x), `max_drawdown_pct` (25% soft pause on new entries),
`max_drawdown_from_peak_pct` (45% hard flatten + halt),
`universe_size`, `min_sample_size` (10), `promotion_days` (10), `promotion_basis` (`r`; also
`roi` or `dollar`), `promote_expectancy` (0), `promote_r_expectancy` (0), `promote_roi_pct` (0),
`promote_profit_factor` (1.2),
`max_open_per_strategy` (6), `random_reserve` (1), `notional_frac` (0.25 — 20 positions at 5x),
the exit knobs `trail_trigger_r` (0.0, disabled) / `trail_distance_r` (0.0, disabled) and
`max_holding_hours` (24h time-exit), the cost-aware entry knobs `reentry_cooldown_min` (15) /
`min_risk_cost_mult` (8.0) / `max_spread_bps` (8.0), the learning knobs `learning_weight` (0.25) /
`explore_epsilon` (0.05), the self-tuning knobs
`tune_target_capture` (0.5) / `tune_min_mult` (1.0) / `tune_max_mult` (3.5), the regime knobs
`trend_ma` (200) / `atr_period` (14), ATR/RSI/BB periods, the intraday timeframe
set (`5m`, `15m`, `30m`, `1h`, `2h`), and the funding-extreme knobs `funding_zscore_period` (20) /
`funding_zscore` (2.0).

The risk/book, exit, entry-cost, learning-sample and daily-PnL-boundary knobs are also
overridable from the environment (see `.env.example`), with `LIZARD_PNL_DAY_OFFSET_HOURS`
setting the local UTC offset used for the PnL/learning calendar day (5.5 for IST, so the day
rolls at 18:30 UTC). Strategies whose null-prior backtest is reliably worse than coin-flip
entries are hard-benched via `bench_strategies` (currently RSISwing, LiquiditySweep,
BreakoutBlitz, VolumeProfile); they still manage and exit whatever they already hold but take
no new positions.

## Realism model

Paper P&L is deliberately pessimistic so the learner is not fed optimistic evidence:

- **Bar-based exits**: positions are walked against `exit_resolution` candles (5m by default); when one bar spans both the
  stop and the target the stop is assumed, and gaps through a level fill at the bar open.
- **Trailing stop**: disabled by default (`trail_trigger_r` 0 / `trail_distance_r` 0) because a
  1R target plus a far trigger is unreachable. If enabled (or tuned on a profitable strategy),
  once a trade is up by the trigger x its initial risk, the stop trails the best price by the
  distance x risk. Trailing exits are labelled `trail` in the UI.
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

`lizard.db` (SQLite) is created in the project root. `--reset` is a full wipe; `--reset-learning`
keeps the operational journal/wallet and only starts a new learning epoch.

## Testing, lint and types

```bash
uv run python -m compileall -q lizard
uv run python -m unittest discover -s tests -q
uv run ruff check .
uv run mypy lizard
```

CI runs the same four checks (`.github/workflows/ci.yml`).

## Disclaimer

Paper simulation by default. When live trading is armed, real orders are placed and real capital
is at risk. Paper results differ from live trading (no liquidation modelling, funding capture, or
live order-book fills). Nothing here is financial advice.

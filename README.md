# Lizard

A local crypto trading platform for **Delta Exchange India**, built the simple, SDK-first way. It
reads **live market data** from Delta, runs a broad roster of common crypto strategies as
**paper trades** (simulated fills at mid/last + fee + slippage), places and exits orders, and
**learns/adapts** from the evidence it accumulates.

Everything runs locally on `http://127.0.0.1:4002`. No real orders are sent.

## What it does

- Discovers the most-liquid USD perpetuals from Delta (ranked by 24h turnover).
- Runs 9 named strategies (plus a random baseline) across intraday timeframes (5m/15m),
  exploring broadly and randomly.
- Opens paper positions with ATR-based stops and reward:risk targets; closes on stop/target/time.
- Intraday focus: takes profit on target, exits losers on stop/time, and rolls into the next trade.
- Records every trade in SQLite and scores each strategy by trades, win rate, expectancy, profit factor.
- Adapts allocation: `learning` (low sample → small risk), `active` (positive edge → full risk),
  `disabled` (negative edge → no risk).
- Professional local dashboard with **Start / Stop trading** buttons, live equity/PnL,
  open positions, per-strategy learning decisions, and full trade history.

## Strategies

| Name | Style |
| --- | --- |
| MomentumRider | Trend following (EMA stack + trend MA) |
| GoldenCross | EMA fast/slow crossover |
| BreakoutBlitz | N-bar high/low breakout |
| ReversionReaper | Z-score mean reversion |
| RSISwing | RSI overbought/oversold |
| SqueezePlay | Bollinger Band squeeze breakout |
| VolumeVortex | Volume spike + directional candle |
| TrendTrail | Supertrend flip |
| FundingFarmer | Fade extreme funding rates |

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
| `--debug` | verbose logging |

## Configuration

Edit `lizard/config.py` for strategy tuning: `risk_pct` (default 5%, maximum exploration),
`reward_risk` (2.0), `max_open_positions` (50), `universe_size`, `min_sample_size`, ATR/RSI/BB
periods, the intraday timeframe set (`5m`, `15m`), and `max_holding_hours` (6h time-exit).

## Data storage

`lizard.db` (SQLite) is created in the project root. Delete it (or `--reset`) to clear history.

## Disclaimer

Paper simulation only. No real orders are placed. Paper results differ from live trading (no
liquidation, funding capture, or live order-book fills). Nothing here is financial advice.

# Going live — checklist & known caveats

This file records the things to verify or wire before (and while) running with
`DELTA_LIVE_TRADING=1` against a real Delta account. It is intentionally terse —
each item is a concrete action, not background.

## 1. Verify the reconciliation field mappings (do this first)

`lizard/reconcile.py` parses the provider's account data with defensive guesses at
Delta's field names. Confirm them against a **real** API response, then tighten the
parser so it stops guessing.

- Wallet balances — `GET /v2/wallet/balances`
  - asset symbol: `asset_symbol` (fallbacks: `asset`, `currency`)
  - amount: `balance` → `available_balance` → `margin_balance` → `total_balance` → `equity`
  - prefer the **USDT** row; otherwise sum all rows (best effort).
- Margined positions — `GET /v2/positions/margined`
  - symbol: `product_symbol` (fallbacks: `symbol`, `product_id`)
  - signed size: `size` (positive = long, negative = short)
  - entry: `entry_price` (fallback `average_entry_price`)
  - unrealised PnL: `unrealised_pnl` (fallback `unrealized_pnl`)

Action: dump one real `wallet_balances` and `positions_margined` response, compare
with `total_balance()` / `parse_positions()` in `lizard/reconcile.py`, and fix any
field that differs.

## 2. Live order placement IS wired (when armed)

With `DELTA_LIVE_TRADING=1` (or `--live`), strategy entries and exits are submitted to
Delta through `DeltaDesk.write()` → `place_order` (`live.py`). A market order is
acknowledged and only becomes `OPEN` from exchange order/fill records; exits are
reduce-only and confirmed the same way. **There is no paper fallback in live mode.**

- Exits are only submitted after a successful account reconciliation proves the
  exchange still holds the position. If the account read fails, protective exchange
  stops keep running but journal-based exits are paused.
- A refused/cancelled exit returns the position to `OPEN` and retries under a fresh
  client id; a closed order with an unknown filled size is parked `UNKNOWN` rather
  than archived with possible residual exposure.
- The go-live gate (active strategy, epoch sample days, 2 regimes, WFO beats null,
  deflated Sharpe over the configured trial count, positive since-reset paper PnL)
  blocks new live entries. It does not block exits.

## 3. Wallet deposit/withdraw in live mode

`/api/wallet/deposit` and `/api/wallet/withdraw` return an error in live mode: the
balance is the provider's and real cash movements happen on the exchange. In paper
mode, withdrawals must leave margin for open positions.

## 4. Drawdown guard now tracks peak equity

`Engine._soft_drawdown_state()` pauses new entries when mark-to-market equity falls
`max_drawdown_pct` (25%) below the persisted peak, and `_check_drawdown()` flattens + halts
at `max_drawdown_from_peak_pct` (45%) or the absolute floor `starting_equity * min_equity_frac`.
The soft pause is self-clearing; only the hard flatten requires a manual restart/rebase. In
live mode the peak tracks the live balance (`--rebase-baseline` resets it). At the default 5x
gross leverage the soft pause is a ~5% adverse book move and the hard flatten a ~9% move;
lower `max_total_leverage` further if that is still too tight.

## 5. Other data quirks already observed

- Funding history is fetched via `FUNDING:<symbol>` candles at `resolution=1h`;
  `8h` is rejected by the API.
- Old trade rows (predating the cost/MFE columns) carry `0` for fees/MFE/MAE, so the
  "old" side of the PnL split shows no charges. This is historical, not a live issue.

## Live run notes

- Arm live: `DELTA_LIVE_TRADING=1` (or `uv run lizard --live`).
- The dashboard shows a **Live Reconciliation** panel (balance, drift, positions,
  conflicts, error) — check it first if anything looks off.
- A full `--reset` is refused while any live/uncertain journal row exists, including
  rows isolated under another venue/model. Use `--reset-learning` to start fresh
  evidence without abandoning ownership.
- `--check` uses a read-only database connection and does not migrate, backfill or
  compact the journal; the offline `lizard.lab` CLI refuses to run while the daemon
  holds the instance lock.

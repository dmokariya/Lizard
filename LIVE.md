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

## 2. Auto live order placement is not wired yet

Live mode currently only **mirrors** the provider (balance + positions) and pauses
paper trading. It does not yet turn strategy signals into real orders. To trade live:

- Route strategy entries/exits through `DeltaDesk.write()` → `place_order` /
  `bracket_order` / `close_all` instead of the `PaperBroker`.
- Reconcile fills/positions back into the store so learning stays accurate.

## 3. Wallet deposit/withdraw are local-only

`/api/wallet/deposit` and `/api/wallet/withdraw` mutate the local `wallet` table and
the in-memory broker. In live mode the broker balance is overwritten by reconciliation
each cycle, so these buttons are meaningless — real deposits/withdrawals happen on the
exchange. Decide whether to hide/disable them when live.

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
  error) — check it first if anything looks off.

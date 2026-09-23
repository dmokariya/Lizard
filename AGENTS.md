# AGENTS.md

Guidance for agents and contributors working in this repo.

## Golden rule: everything is visible in the UI

**Every feature, strategy, data source, decision, and background function we build must have
visibility in the dashboard — not just run in the background.** If the engine fetches data, makes a
decision, sizes/closes a position, or changes a strategy's state, a person must be able to see it
on `http://127.0.0.1:4002` without reading the logs.

Concretely, when you add or change something:

- Add or extend a panel, table, column, card, or status indicator in `lizard/web.py` so the data is
  observable live.
- Expose the underlying state from the engine/store (e.g. add it to `Engine.snapshot()`,
  `Engine.strategy_view()`, or a `/api/*` payload) so the UI has something to render.
- Prefer surfacing the same values the engine acts on (endpoint source, weight, state, progress,
  reason) rather than a summary that hides the detail.
- A PR that only adds a background function with no UI surface is incomplete.

## Project layout

- `lizard/config.py` — all tuning knobs (`Settings`), loaded from `.env`.
- `lizard/delta_client.py` — complete, self-describing Delta REST registry (`ENDPOINTS`) + client.
- `lizard/market.py` — liquid-universe discovery, candles, tickers, funding history.
- `lizard/strategies.py` — strategy roster. Each strategy declares `endpoints`, the Delta
  endpoint(s) it derives signals from; the engine fetches exactly those.
- `lizard/engine.py` — orchestration: place/reconcile/close trades, learning plan, `snapshot()`.
- `lizard/learning.py` — promote/demote logic (`active` / `probation` / `learning`).
- `lizard/store.py` — SQLite trade history and per-strategy stats.
- `lizard/paper.py` — paper broker (fees, slippage, spread, funding).
- `lizard/feed.py`, `lizard/delta_desk.py` — WebSocket feed and guarded API access.
- `lizard/web.py` — dashboard HTTP server + the single-page UI.

## Conventions

- Paper-safe by default: Delta write endpoints only execute when live trading is explicitly armed.
- Strategies derive signals only from the endpoint(s) declared in their `endpoints` tuple, so the
  data matches what the strategy name implies (e.g. `FundingFarmer` reads `FUNDING:` history).
- Learning gates on `min_sample_size` trades across `promotion_days` consecutive calendar days;
  until then a strategy stays in `learning` and keeps trading (state scales risk, never benches it).
- No comments in code unless they add non-obvious intent.

## Commands

```bash
uv sync
uv run lizard --check     # connectivity + key
uv run lizard --once      # one pass, then exit
uv run lizard             # daemon + dashboard at http://127.0.0.1:4002
uv run lizard --reset     # wipe learning history
```

Run `uv run python -m compileall -q lizard` after edits. There is no test suite; verify by running
`--once` and checking the dashboard renders the change.

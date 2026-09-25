# Prompt for next agent: apply Lizard sweep findings to the app

Copy everything below this line into the new agent's first message.

---

## Mission

Implement the config, engine, and dashboard changes that a completed 31-variant
backtest sweep justifies in this repo (Lizard — paper-trading platform on Delta
Exchange, Python/uv). Verify per AGENTS.md: everything new must be visible on
the dashboard at http://127.0.0.1:4002, run `uv run python -m compileall -q lizard`
after edits, and confirm with `uv run lizard --once` + the Backtest tab.

## Context you need

- Repo root: `/Users/dinesh/Documents/GitHub/Lizard`. Run everything with
  `uv run python ...` from repo root. Delta API keys are in `.env`; quota is
  tight — never refetch market data, use the caches.
- A parameter sweep already ran. Harness: `lizard/sweep.py`
  (`uv run python -m lizard.sweep`; resume-safe, all bars/funding/regimes
  cached under `.sweep_cache/`, reruns burn zero API quota).
  Results: `.sweep_cache/sweep_results.json` (31 entries: 21 param variants at
  14d/15m, 5 horizon baselines, 3 combos, 2 out-of-window robustness runs).
- Working tree has uncommitted work: `lizard/backtest.py` (regime reuse +
  `_LAST_BROKER` export for the harness), `lizard/main.py` (port-bind error),
  `lizard/web.py` (json-safe snapshot, cache headers, offline pill), and
  untracked `lizard/sweep.py` — commit these as tooling alongside your changes.
- Latest pushed commit: 4dea859 "Streamline Overview and add funding-aware backtest".

## Sweep learnings (the evidence for each change)

Baseline (38 symbols, 14d/15m, maker fills, fixed $1k notional/trade):
4,255 trades, net −16.8k, gross −17.2k (negative before costs), win 39%,
expectancy −3.95. Every horizon is worse (1h/90d exp −6.98, 1d/180d −50.3).

- Exit mix at baseline: stop 59% / trail 31% / target 11%; avg win $26 vs avg
  loss $23. 2R targets are unreachable — that is the core defect.
- Levers ranked by net (14d/15m): trail late (trigger 2.5R / distance 1.5R)
  −16.8k→−4.4k; `reward_risk` 2→1 → −5.1k; `atr_stop_mult` 2→4 → −7.7k;
  `min_risk_cost_mult` 5→8 → −13.4k with 42% fewer trades. `max_holding_hours`
  and `cross_sectional_lookback`: no effect (time exits 0.2%). Trail early
  (0.5/0.5): catastrophic −35.5k. `trend_ma` 300 mildly better, 50/100 worse.
- Combos: rr 1.0 + trail late → net +1.5k (gross +1.0k); atr 3.0 + rr 1.0 +
  trail late → net +1.8k, gross +1.3k, win 50%, target-hits 11%→49%. Per
  strategy under that combo: MomentumRider +2.1k, FundingFarmer +1.5k
  (PF 1.24 — carry wants 1R targets), RSISwing +0.3k; GoldenCross, TrendTrail,
  BreakoutBlitz stay negative.
- Robustness (1h/90d out-of-window): both headline levers improve expectancy
  ~2.5–2.7× (trail late −7.0→−2.75; rr 1.0 −7.0→−2.58) but stay negative. The
  positive sign is single-window; treat as direction-robust, sign-unproven.
- Cost sensitivity flips the sign: maker mode earns $418/14d (spread credit,
  low fee, no adverse selection modeled); taker pays $8.6k. Combo exp
  +0.37/trade (+3.7bps) < taker round trip (~21.6bps) ⇒ ≈ −8.9k under taker.
  Never show maker-only positives as edge.
- Bias checks clean: same-bar stop+target ambiguity ≈ 25 of ~51k stop-exits
  (counter in sweep.py `_scan_counting`); no look-ahead; regime reuse verified.
  Backtest sizes every trade at fixed `backtest_notional` and ignores
  notional_frac/leverage caps/learning weights/epsilon/RandomScout — it
  measures raw signal quality, not the live book.
- Strategy verdicts across all 6 windows: BreakoutBlitz and VolumeVortex
  consistently worst; TrendTrail PF 0.40; SqueezePlay consistently non-negative
  but n≤40 (do not trust it); RSISwing/FundingFarmer least-bad at short
  horizons.

## Changes to make (in this order)

1. `lizard/config.py` — defaults:
   - `reward_risk` 2.0 → 1.0 (~line 51)
   - `trail_trigger_r` 1.5 → 2.5 (~line 70)
   - `trail_distance_r` 1.0 → 1.5 (~line 71)
   - `min_risk_cost_mult` 5.0 → 8.0 (~line 79)
   - Optional: `atr_stop_mult` 2.0 → 3.0 (~line 124) — mild alone, included in
     the best combo. Keep `trend_ma` 200 and `max_holding_hours` 24 (non-levers).

2. `lizard/backtest.py` — surface exit diagnostics (they exist in `rows`
   already, `_stats` (~lines 64–90) just doesn't aggregate them):
   - Add per-strategy `reasons` (Counter over `row["reason"]`) and
     `win_loss_ratio` (avg win / |avg loss|) to `_stats` output.
   - Add a `fill_mode` parameter to `run_backtest` (default None →
     `settings.fill_mode`); internally use
     `dataclasses.replace(settings, fill_mode=...)` for the PaperBroker call so
     one invocation can produce the taker comparison.

3. `lizard/engine.py`:
   - `Engine.run_backtest()` (~lines 73–94): run `run_backtest` twice —
     settings fill_mode and `fill_mode="taker"` — and store both under the
     saved result (e.g. `result["taker"] = taker_result["strategies"]` or a
     `cost_compare` dict). Backtest already runs in a background thread; 2×
     runtime is acceptable.
   - `_questions()` (~line 680): add a question when stop-exit share > ~55%
     (live `store.excursion_summary()`/recent fills): "exits are stop-dominated".
   - `_recompute_tuning()` / `lizard/learning.py` `tuned_atr_stop_mult()`
     (~line 84): extend the self-tuner to also tune `trail_trigger_r` and
     `trail_distance_r` from realised capture, same shape as the existing
     formula (`base * (1 + target − capture)`), clamped to sane bounds
     (trigger 1.0–4.0, distance 0.5–3.0). Sweep evidence: trail shape moves
     PnL ~4× more than stop width.
   - Do NOT hard-bench strategies: `apply_backtest_prior` (learning.py) already
     scales learning-state weights to `explore_weight` when backtest PF < 1.0 —
     with the new defaults saved backtest, BreakoutBlitz/VolumeVortex/TrendTrail/
     GoldenCross demote automatically. No code change needed; just verify.

4. `lizard/web.py` — dashboard visibility (AGENTS.md golden rule):
   - Backtest tab (`renderBacktest` ~line 1136 + table markup ~line 612): add
     exit-mix column (`stop/trail/target/time`) and WL column per strategy;
     render the taker comparison (e.g. "net (taker)" column or a one-line
     summary) when the payload includes it.
   - New `GET /api/sweep` route (~line 215): reads
     `.sweep_cache/sweep_results.json` (path relative to repo root; return
     `{"ok": false}` if missing) and add a collapsible sweep table to the
     Backtest tab: label, trades, net, gross, cost, win, exp, PF.
   - JSON safety: reuse the existing `_json_safe()` helper for the new payload.

5. `lizard/sweep.py` — add a post-fix validation variant so the new defaults are
   measured, e.g. `("newdefaults", {})` with a fresh `base` built from the new
   config (or simply delete `.sweep_cache/sweep_results.json` and re-run; the
   caches keep it offline). Also add `("H 15m/30d newdefaults", ...)` and
   `("H 1h/90d newdefaults", ...)` entries in `EXTRA` to re-check the
   direction out-of-window. Commit `lizard/sweep.py` as repo tooling.

## Verification

- `uv run python -m compileall -q lizard` (no test suite exists).
- `uv run python -m lizard.sweep` — must complete offline from caches; the new
  "newdefaults" labels should show expectancy clearly better than the old
  baseline (−3.95) and trail/target mix closer to ~49% target hits.
- `uv run lizard --once`, then open http://127.0.0.1:4002:
  - Backtest tab shows exit-mix + WL columns and the maker-vs-taker net.
  - /api/sweep renders the sweep table.
  - Strategies tab shows PF<1.0 strategies at explore weight (bt prior).
- `uv run lizard --check` only if you must touch the API (quota is tight).

## Caveats to preserve in any UI copy

- Maker fills earn the spread with zero adverse selection; label maker results
  as optimistic and always show the taker number next to them.
- Backtest uses fixed notional, ignores live sizing/learning/epsilon — it is a
  signal-quality probe, not a P&L forecast.
- The +1.8k combo came from one 14d/15m window; out-of-window it only halves
  losses. Frame changes as exit-structure fixes, not discovered edge.

---

## Addendum (null + real-cost experiments, post-implementation)

Ran after the config changes above. Labels live in `sweep_results.json`;
nulls replace every signal with a coin flip (same exits/sizing/regime gates),
5-seed null distribution computed for 14d/15m. `bps` = net PnL per dollar traded.

- **The old exits were a ~43 bps/$ leak for everyone.** `null oldbaseline`
  −42.8 bps ≈ the real old baseline (−39.5 bps): the old signal family performed
  exactly at random. New exits cut the null bleed to −4.0 bps (14d/15m) and
  −3.1 bps (1h/90d). The exit redesign is the one unambiguously real fix.
- **The book as a whole has no demonstrated edge over random**: `newdefaults`
  +4.76 bps (14d/15m) vs null mean ≈ +1.8 bps ± 7 (z < 0.5σ), and NEGATIVE
  out-of-window (15m/30d −6.75 bps; 1h/90d −12.84 bps, i.e. ~10 bps *worse*
  than its null there).
- **Per-strategy verdicts vs the null (5 draws):**
  - FundingFarmer **+2.9σ** (real +6.85 vs null −0.74±2.66) — the only strategy
    with a real gap over random; economically sensible (carry fade).
  - SqueezePlay +10σ but n=13 trades — promising, needs sample.
  - MomentumRider +0.8σ, BreakoutBlitz/VolumeVortex/RSISwing/CrossSection ≈ 0σ —
    no signal value beyond the shared exits/gates.
  - **TrendTrail −6.6σ, GoldenCross −2.2σ, ReversionReaper −1.2σ — reliably
    worse than coin flips.** Benching them removes ≈ −$1.7k/14d of drag
    (≈ doubles the tuning-window PnL).
- **Measured per-symbol spreads** (`.sweep_cache/spreads.json`, DB book
  snapshots + Corwin-Schultz): median 2.18 bps, not the flat 5 bps guess —
  majors ~0.2–0.5 bps, some alts 10–17 bps. Maker credit collapses from −$333
  to −$42; combo still +2.93 bps/$ maker (+$1,084/14d).
- **Execution is now the whole game**: gross PnL is POSITIVE (+$1,116 ≈ +3 bps/$)
  even under taker fills, but taker costs (~19–20 bps/$ round trip) take net to
  −17.1 bps/$ (−$6,335/14d). Every 10 bps of execution improvement ≈ the entire
  edge. Priorities: (1) bench below-null strategies, (2) FundingFarmer research,
  (3) real maker execution (fill-probability + adverse selection from the book
  archive), (4) institutionalize multi-seed nulls (22 s per draw offline).
- Null runs are cheap (~22 s) because no indicators are computed; use seeds
  other than the harness default (12345) for distributions — single-draw null
  variance is large (FF null spans −5.6..+2.6 across seeds).

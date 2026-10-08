# 1st audit — Lizard findings, repair status and implementation plan

Date: 8 October 2026 (Asia/Kolkata). Audited baseline: `8258c78`.

This is the consolidated handoff for the entire first application audit. It includes all 24 findings, all eight edge-discovery criticisms, all seven additional integration/recovery risks, the ordered repair list, current work and verification, and the complete original audit as an immutable historical appendix.

**Application repair is unfinished. Only the restart eligibility core fix has a focused added regression check. Most work through repair step 10 is an uncommitted draft; steps 11–13 remain largely outstanding. The latest full-suite checkpoint was not green. This document is ready for a documentation commit; the application patch is not marked ready for release.**

The user asked to pause implementation and prepare this file for their own commit in GitHub Desktop. No commit or push is performed. Only this file is intended to be staged. Existing modified application files, the new execution helper and the original audit file are retained outside this documentation staging scope.

## Current status — integrated & green (post `8b6c540` + correctness fixes)

Supersedes the paragraph above. The draft is integrated, the regressions are fixed, and the
remaining steps are implemented (see the ledger below for depth).

- **Correctness fixes (with regressions):** cancelled live exits no longer close without a
  confirmed quantity; a refused full reset is reported as `error`, not `applied`; repeated
  `recover_state()` no longer re-deducts entry fees; paper closes are stamped/funded at the
  detected **event time**; a per-symbol exit failure no longer aborts the rest of the book; the
  CLI `--reset` honours the same live/uncertain-exposure guard as the dashboard.
- **Suite:** `uv run python -m unittest discover -s tests -q` → **236 tests, green**;
  `compileall` clean.
- **Not performed (operational, by design):** live/authenticated verification, and the F01
  production eligibility data-repair (needs a consistent backup + the real account).

## Deferred (intentionally, not defects)

| Item | Why deferred |
| --- | --- |
| I02 fill/order/history/product pagination | live-account only; no effect on the paper run |
| F22 currency conversion + external unrealized equity | live-account only; paper is single-currency USD |
| F04 exchange-native protective stops | live-only; paper scans exits every pass |
| F15 WebSocket resubscription on symbol change + engine consumers | feed is display-only; REST drives every decision |
| F16 CrossSection entry cooldown on the universe path | small cost drag; fold into the next tuning pass |
| F18 per-tab background refresh + remaining provenance rendering | polish; the Overview already refreshes |
| F23 true timezone (vs fixed UTC offset) + startup range/combination validation | operator hardening |
| C02 correlated-evidence clustering/embargo, C03 research null-beating requirement, C04 frozen holdout + portfolio replay | research-statistics workstream; needs adequate forward samples |

## Status definitions

- **Core fix implemented / focused regression passed:** the specified local code behavior passed the named targeted check; this does not imply deployment, production data repair or entire-finding completion.
- **Partial draft:** code exists in the working tree, but acceptance criteria, migration, UI and/or regression verification remain. Do not treat it as closed.
- **Not implemented:** the solution below is planned; no complete implementation is claimed.
- **Original evidence:** observations at the audited baseline. Appendix line links refer to that baseline and may have shifted in the working tree.

## What was actually verified

| Check | Observed result | What it establishes |
| --- | --- | --- |
| Original baseline full suite | 224 tests passed in 58.004 seconds | Baseline suite passed despite uncovered defects. |
| Restart eligibility focused check | `tests.test_learning_epoch`: 15 tests passed | Entry-based startup eligibility and wallet-preserving reopen regression passed at that checkpoint. |
| Early eligibility/lifecycle check | 21 tests passed | Focused eligibility and lifecycle checks passed before later draft edits. |
| Early live adapter check | `tests.test_live_broker`: 13 tests passed | Existing adapter cases passed before later parity/learning changes; not a final partial-fill/restart sign-off. |
| Latest full-suite checkpoint | 225 tests ran in 6.987 seconds; **15 failures, 11 errors** | Draft is not regression-clean. This run occurred before the final step-9/10 edits; no later full-suite pass is claimed. |
| Current source syntax | `.venv/bin/python -m compileall -q lizard` passed after the pause | Current Python parses; syntax success does not establish runtime correctness. |
| Original dashboard static smoke | JavaScript parsed; no duplicate/missing fixed IDs; 15 render paths passed with synthetic payloads | Baseline static rendering only. Updated dashboard/browser behavior has not been signed off. |
| Production data | Read-only SQLite inspection only | No production trade, wallet, eligibility or ownership repair was applied. |
| Real runtime/provider | No production `--once`, authenticated provider validation or real order | Fake/temporary checks do not establish real-exchange compatibility. |

Temporary audit reproductions and logs were kept under `/tmp`; they are not durable commit artifacts or substitutes for regression tests. The complete findings and observed test failure names are preserved in this document.

## The 13 must-do repairs, in the agreed order

| Step | Repair | Audit coverage | Current state |
| --- | --- | --- | --- |
| 1 | Restart eligibility and safe historical repair | F01 | Core code + focused test done; production dry run/backup/repair/exclusion reasons pending. |
| 2 | Isolate recovery, accounts and learning by venue/model | F02, F08, F22 | Partial; recovery idempotency/legacy ownership and wallet scope pending. |
| 3 | Protect held positions before entry/discovery/research | F04, F11 | Partial; per-symbol fault isolation, coverage and native stops pending. |
| 4 | Reserve pending/uncertain exposure | F03 | Partial; shared gate/UI reconciliation and tests pending. |
| 5 | Fresh, validated, correctly dimensioned account reconciliation | F05, F22 | Partial; full pagination, conversion, external PnL and integration tests pending. |
| 6 | Correct partial fills and durable execution ownership | F06 | Partial; durable per-fill ledger and restart matrix pending. |
| 7 | Persist excursion, funding and event-time provenance | F07, F13, F11 | Partial; authoritative cashflows, coverage and UI pending. |
| 8 | Shared execution/candidate/backtest semantics | F09–F12, F21; criticism C02/C04 | Partial; CrossSection/null/sweep parity, event-time closure and legacy research migration pending. |
| 9 | Prevent theoretical maker evidence from granting capital | F08; C03/C07 | Partial; policy/version assertions and exact prior UI pending. |
| 10 | Consecutive-day/regime learning and consistent labels | F14; C01/C06 | Partial; policy tests, experiment partition and full label wiring pending. |
| 11 | Shared fair candidate selection and complete funnel | F16–F17 | Not implemented. |
| 12 | Serialized mutations, durable controls and safe restore | F19–F20; I03–I07 | Mostly not implemented; hard guard and WFO/buffer reset changes are partial. |
| 13 | Complete UI, settings, feed, indicators and docs | F15, F18, F23–F24; C05/C08 | Mostly not implemented; only some health/progress fields added. |

## Immediate resumption order

1. Review the existing draft and resolve its regressions before adding further feature work. Start with repeated recovery of the same client ID, legacy journal model metadata and the sweep helper coupling.
2. Add focused behavior tests for steps 2–10 using temporary databases and fake exchange records. Keep valid safety gates; change an old test only when its asserted policy is deliberately superseded, and test the replacement behavior.
3. Finish the shared selection/funnel, serialized operations and observability/settings/feed/indicator work in steps 11–13.
4. Verify the completed change once with the full suite, compile check, isolated single-pass integration and dashboard smoke. Broaden checks only for actual failures or unresolved concerns; do not spend credits on repeated parameter sweeps.
5. Apply any production eligibility migration only after a consistent backup, instance lock, dry-run evidence and reconciliation checks. Do not wipe history to make results look clean.

## Draft regressions and compatibility decisions that must be resolved

- **Confirmed draft regression:** `recover_state()` raises for any already loaded symbol, including a second recovery of the same durable client ID. Preserve idempotency and ensure open fees are not deducted twice.
- **Recovery compatibility:** exact execution-model filtering leaves legacy NULL-model rows outside recovery. Decide a provenance-based migration and show ambiguous rows; do not guess ownership. Test fixtures need realistic venue/model data where appropriate.
- **Readiness compatibility:** existing fake-ready helpers lack the new quote/source timestamps, blocking tests before their intended execution path. Supply valid observations in fixtures; keep fail-closed production gates.
- **Research compatibility:** legacy candidates lack execution_spec and old tests assume four-hour/fallback outcomes. Provide explicit legacy/expired/unsupported status, and test the new full-hold, versioned, coverage-checked model.
- **Ownership policy change:** the test expecting smaller exchange size to be silently adopted conflicts with the new unresolved-shrink policy. Assert a conflict until actual exit fills reconcile the missing size.
- **Risk policy change:** the test expecting pending orders to consume no exposure must be replaced by a reservation-cap regression, not removed without replacement.
- **WFO accounting mismatch:** purged cross-boundary trades are excluded from folds while aggregate counts still include them. Report included/purged counts and calculate comparable aggregates on the same population, or explicitly label different populations.
- **Known unfinished sweep coupling:** backtest no longer exports `_LAST_BROKER`, while sweep still reads it; importing sweep still monkeypatches broker/scanner globals, and null CrossSection still uses process-global random state. Replace those dependencies with explicit return values/pure helpers and per-run RNG.
- **Known unfinished startup metadata:** product registry is populated during discovery, but protective live reconciliation runs before discovery. Persist/load a validated registry or independently fetch required held-product metadata without blocking other protective work.
- **Known unfinished time/cost parity:** engine paper closures still use processing time for historical stop detection, CrossSection/null walkers are not fully aligned, and candidate scoring still uses an approximate round-trip subtraction instead of the exact broker fill accounting.

Some failing cases reflect deliberate new safety policy; others are real bugs. No blanket “tests are obsolete” conclusion is justified. Inspect each failure and retain the underlying safety/correctness requirement.

### Failed/error tests from the latest full-suite checkpoint

- `test_fallback_without_geometry_uses_1h (test_audit_fixes.ForwardOutcomeTests.test_fallback_without_geometry_uses_1h)`
- `test_stop_hit_first_scores_the_stop (test_audit_fixes.ForwardOutcomeTests.test_stop_hit_first_scores_the_stop)`
- `test_target_hit_first_scores_the_target (test_audit_fixes.ForwardOutcomeTests.test_target_hit_first_scores_the_target)`
- `test_live_engine_exit_submitted_then_confirmed_once (test_engine.EngineRecoveryTests.test_live_engine_exit_submitted_then_confirmed_once)`
- `test_restart_recovery_is_idempotent (test_health_and_edges.RestartEdgeTests.test_restart_recovery_is_idempotent)`
- `test_rejected_position_is_not_resubmitted_automatically (test_live_safety.AmbiguousEntryTests.test_rejected_position_is_not_resubmitted_automatically)`
- `test_C_intent_with_landed_order_is_adopted (test_live_safety.RestartMatrixTests.test_C_intent_with_landed_order_is_adopted)`
- `test_D_ambiguous_entry_landed_is_adopted (test_live_safety.RestartMatrixTests.test_D_ambiguous_entry_landed_is_adopted)`
- `test_F_ambiguous_exit_landed_is_adopted_once (test_live_safety.RestartMatrixTests.test_F_ambiguous_exit_landed_is_adopted_once)`
- `test_G_ambiguous_exit_never_landed_resumes (test_live_safety.RestartMatrixTests.test_G_ambiguous_exit_never_landed_resumes)`
- `test_I_partial_exit_survives_restart (test_live_safety.RestartMatrixTests.test_I_partial_exit_survives_restart)`
- `test_recover_false_does_not_roll_back_intent (test_audit_fixes.RecoverFlagTests.test_recover_false_does_not_roll_back_intent)`
- `test_restart_during_intent_rolls_back_without_ghost (test_health_and_edges.RestartEdgeTests.test_restart_during_intent_rolls_back_without_ghost)`
- `test_uncertain_entry_is_kept_not_deleted (test_live_safety.AmbiguousEntryTests.test_uncertain_entry_is_kept_not_deleted)`
- `test_ready_live_allows_open (test_live_safety.PreflightTests.test_ready_live_allows_open)`
- `test_A_acknowledged_entry_recovered_and_confirmed (test_live_safety.RestartMatrixTests.test_A_acknowledged_entry_recovered_and_confirmed)`
- `test_B_intent_without_order_is_reaped (test_live_safety.RestartMatrixTests.test_B_intent_without_order_is_reaped)`
- `test_smaller_exchange_size_is_adopted (test_live_safety.SyncAccountProvenanceTests.test_smaller_exchange_size_is_adopted)`
- `test_exploration_allowed_on_live_when_enabled (test_rejection_accounting.RejectionAccountingTests.test_exploration_allowed_on_live_when_enabled)`
- `test_exploration_blocked_on_live_by_default (test_rejection_accounting.RejectionAccountingTests.test_exploration_blocked_on_live_by_default)`
- `test_engine_resolves_pending_candidate_and_populates_edge_view (test_research.EngineResearchTests.test_engine_resolves_pending_candidate_and_populates_edge_view)`
- `test_forward_outcome_is_direction_adjusted (test_research.EngineResearchTests.test_forward_outcome_is_direction_adjusted)`
- `test_resolution_waits_until_4h_price_exists (test_research.EngineResearchTests.test_resolution_waits_until_4h_price_exists)`
- `test_resolve_candidates_returns_new_count (test_research.EngineResearchTests.test_resolve_candidates_returns_new_count)`
- `test_pending_positions_do_not_count_as_exposure (test_risk.PretradeTests.test_pending_positions_do_not_count_as_exposure)`
- `test_walk_forward_structure_and_folds (test_walk_forward.WalkForwardTests.test_walk_forward_structure_and_folds)`

## Per-finding implementation ledger

### F01 — Restart removes eligible open positions from learning

**Status:** Core fix implemented; focused regression passed. Production repair and explanatory labels remain.

**Written so far:** Startup position eligibility now compares the entry date to the epoch without requiring a close timestamp. Closed-trade eligibility uses parsed dates and rejects reversed timestamps. A new reopen test deliberately sets a valid post-epoch position ineligible and checks restoration without changing the wallet.

**Exactly what remains:** Before any production repair, hold the instance lock and take a consistent SQLite backup. Produce a dry-run list of affected client IDs, timestamps, flags and reasons; distinguish reset exclusions from corruption. Apply the eligibility correction transactionally, compare counts and wallet totals, and show explicit exclusion reasons in the UI. Do not reset learning or delete history.

**Method and verification:** Use SQLite julianday comparisons, an idempotent migration, before/after reconciliation queries and the existing temporary-database tests. Add offset-date and invalid-epoch cases. Reopen twice and prove flags and balances remain stable.

**Why:** Valid closes must contribute to learning after restart. A boolean alone cannot justify a “pre-epoch” label.

**Completion criteria:** The 39 observed post-epoch exclusions are accounted for individually; wallet, trade history and ownership are preserved. The current checkout has not been run against the production database.

### F02 — Paper, maker, taker and live recovery/evidence mix

**Status:** Partial draft; full recovery suite is failing.

**Written so far:** Engine chooses exchange, taker_sim or maker_sim evidence. Recovery filters venue/model; learning aggregates, paper realized PnL and open entry fees use model filters. Health/UI list isolated journal rows. Duplicate-symbol recovery now raises, but this also incorrectly rejects a second recovery of the same client ID.

**Exactly what remains:** Make recovery idempotent for the same durable identity and reject only different owners. Define a non-destructive migration for legacy NULL models using reliable provenance; keep ambiguous rows isolated with an actionable reason. Partition wallet transactions and equity peaks by paper account/model as well as PnL. Provide an explicit management/reconciliation path for isolated held rows. Do not let a paper row establish live ownership.

**Method and verification:** Use durable venue/account/model keys and exchange order/fill IDs. Test paper→live, live→paper, maker→taker, legacy NULL metadata, duplicate owners and repeated recovery. Never merely relax filtering to satisfy old fixtures.

**Why:** Switching execution mode must not turn another book into owned exposure or reuse its performance as evidence.

**Completion criteria:** Recovery preserves every row, repeats without fee deductions or exceptions, and only verified exchange-owned positions can receive live exits.

### F03 — Pending orders do not reserve exposure

**Status:** Partial draft; pending-limit behavior changed, final verification outstanding.

**Written so far:** All non-terminal states reserve exposure in risk checks. Shared reserved_notional uses requested quantity while an entry remainder is pending. Live total exposure includes pending entries and external contract multipliers; health exposes a pending-notional value.

**Exactly what remains:** Use the same reservation helper for every sizing, count, symbol, leverage and dashboard path. The health reservation currently sums position notional and must also include requested-but-unfilled remainder. Ensure external exposure is included in the final gate, and release a reservation only on confirmed cancellation/rejection/absence. Track reservations in the journal.

**Method and verification:** Construct deterministic acknowledged, partial, uncertain, exit-pending and rejected orders. Assert that $50,000 already reserved against $10,000 equity blocks another order at the 5x cap. Update the old test that intentionally expected pending exposure to be excluded.

**Why:** Asynchronous orders can fill together; waiting until OPEN to enforce limits is too late.

**Completion criteria:** Managed + pending + external exposure agrees across broker, gate and UI; simultaneous submissions cannot exceed configured limits.

### F04 — Discovery/entry failures starve exits and held-symbol marks

**Status:** Partial draft; protection ordering changed, fault-isolation tests still needed.

**Written so far:** _manage_existing runs before universe discovery and optional work. It fetches held-symbol marks, advances live fills/account state, scans exits and runs the hard guard. Time exits require an observed fresh quote instead of an entry-price fallback. Exit errors are surfaced in health.

**Exactly what remains:** Isolate errors per held symbol and per provider read, not only around the entire scanner. A failure for one position must not stop the others. Mark incomplete/gapped candles and absent quotes explicitly. Preserve protective management during empty universe, strategy exceptions, entry halt and research failure. Define exchange-native stop protection with durable IDs/ownership and visible armed/missing/error state; it has not been implemented.

**Method and verification:** Inject faults independently in universe, tickers, candles, features and research using fake providers. Keep two held symbols outside the selected universe and prove the healthy one still exits. Test stop protection and reconciliation in paper/fake-live mode before any real order.

**Why:** Existing exposure needs protection regardless of eligibility for a new trade or optional research availability.

**Completion criteria:** An empty or failed entry universe cannot suppress held-book management, and each missing protection/data path is visible.

### F05 — Stale account cache masquerades as fresh truth

**Status:** Partial draft; fresh-read path exists, live compatibility not verified.

**Written so far:** DeltaDesk.refresh_account directly fetches balances and margined positions. Responses carry observation timestamps. Reconciliation reports source observation times; live preflight rejects stale/unobserved account and quote data. Malformed books leave the previous displayed live book intact.

**Exactly what remains:** Distinguish request/observation time, provider event time and completed reconciliation time. Fetch/confirm fills before adopting the fresh book and prevent later cached reads from rolling it back. Check response freshness, complete parsing and consistency before status.ok. Timestamp cached ticker observations at fetch time rather than resetting their age on every map read. Retain last-good state and show stale/error/conflict status separately.

**Method and verification:** Fake the sequence cached empty book→entry fill→fresh held book, and partial exit→fresh smaller book. Test failed, stale, future-dated, malformed and delayed responses. Change test readiness helpers to provide actual timestamps instead of disabling gates.

**Why:** A successful old response is not evidence that a newly filled position vanished.

**Completion criteria:** New fills remain managed; readiness and health reflect the real age and consistency of the data.

### F06 — Partial fills lose ownership and corrupt final trade quantities

**Status:** Partial draft; 13 live-broker tests passed at an earlier checkpoint, full restart validation outstanding.

**Written so far:** Position journal gained requested/filled/original quantity, original notional and accumulated exit value. Confirmation reads unfilled_size, adopts terminal partial entries, and banks partial-exit value/PnL/fees for a weighted final exit price. Unexpected exchange size shrink is now a conflict instead of silently reducing ownership. An entry cancellation path was added before exiting pending entry remainders.

**Exactly what remains:** Finish the per-order fill ledger and retrieve all pages. Deduplicate fill IDs and preserve zero/invalid/unknown quantities distinctly. Prove cancellation before releasing entry remainder; do not classify positive fills with unknown size as rejection. Ensure repeated partial reports are applied once, partial funding scales by time-varying held quantity, and final totals use original quantity/notional. Persist every leg before acknowledging it; close-archive exactly once.

**Method and verification:** Use order state + size/unfilled_size + unique exchange fill IDs, transactional journal updates and weighted arithmetic. Test open partial, cancelled partial, rejected zero fill, lost cancellation reply, multiple exit legs, restart between legs and delayed historical fills.

**Why:** A cancelled remainder can leave real exposure; a final remaining-size denominator misstates return and investment.

**Completion criteria:** Sum of entry/exit contracts balances, no fill is booked twice, every remainder is owned, and final gross/net/fees/weighted price reconcile.

### F07 — Live excursion evidence disappears during asynchronous exit

**Status:** Partial draft; persistence added, coverage and semantics unverified.

**Written so far:** Position and journal now carry best/worst prices, MFE/MAE, last scanned timestamp and trail policy. The shared scanner updates extrema; the engine saves them before an asynchronous exit. Live confirmed fills copy durable MFE/MAE.

**Exactly what remains:** Define pre-entry, post-entry and exit-bar excursion coverage. Avoid measuring prices reached after the actual exit. Combine partial-exit excursion evidence consistently and preserve monotonic maxima across restarts. Expose current MFE/MAE, coverage start/end, missing intervals and effective stop in the position table. Missing excursion data must be unknown, not a zero-capture penalty.

**Method and verification:** Use timestamped bars/ticks with known paths and a restart between exit submission and confirmation. Verify long/short, stop/target/trail, partial exits and no-data cases. Compare capture against independently computed expected values.

**Why:** Capture-dependent promotion cannot be valid if live winners are archived with synthetic zero excursions.

**Completion criteria:** A profitable asynchronous live close retains its measured evidence and missing data cannot silently demote a strategy.

### F08 — Theoretical maker evidence changes real capital allocation

**Status:** Partial draft; allocation rules changed, matching-version tests outstanding.

**Written so far:** Maker and taker/exchange learning are isolated. Backtest prior requires execution_v2 and selects the taker result; live and maker mode bypass that prior. Positive backtest evidence no longer doubles learning weight. Maker allocations remain learning and capped; research evidence can reduce, but no longer lift a thin learning allocation above its base.

**Exactly what remains:** Add a durable experiment/settings fingerprint to fills, aggregates and priors. Reject old/mismatched evidence explicitly, show the exact prior source and before/after weight, and provide audit-only mixed-history views. Decide whether conservative priors may only reduce risk; document that policy. Invalidate old unversioned results without deleting audit history.

**Method and verification:** Test maker PF 2/taker PF 0.5, model changes, settings changes, legacy backtests and absent taker results. Assert maker evidence never increases exchange/taker capital or promotes a strategy.

**Why:** A simulation assumption is not proof of execution edge; mixed models create misleading promotion.

**Completion criteria:** Every allocation names its model/version/sample and cannot be raised by a theoretical maker result.

### F09 — Historical replay ignores deadlines and undercharges carry

**Status:** Partial draft; historical clock/shared deadline added, CrossSection/null/sweep parity unfinished.

**Written so far:** Replay delegates to shared scan_exit, which scans levels only before the hold deadline. Broker close accepts historical timestamps and replay supplies them. Historical funding series are passed into replay costs. Results carry model_version and explicitly identify independent fixed-notional research scope.

**Exactly what remains:** Unify historical entry time, exit event time, trailing policy, spread/fees and settlement coverage for all strategy and null walkers. CrossSection still needs matching neutral/minimum-universe/cost rules and timing. Remove legacy sweep paths that bypass the repaired model. Do not interpret missing historical funding as free carry. Record actual tested interval and gaps; rerun affected studies only after parity tests pass.

**Method and verification:** Use tiny hand-calculated price/funding paths: one-hour deadline with a two-hour target, weekend/multi-settlement carry, long/short and gap exits. Compare operational, candidate, backtest and null decisions on identical data.

**Why:** Incorrect holding time changes the trade being tested and can invent carry profits or invalidate bench decisions.

**Completion criteria:** No replay target can occur after its maximum hold; historical funding and event times match the held interval for every walker.

### F10 — Forward candidates score different execution geometry

**Status:** Partial draft; shared geometry/version snapshot added, research tests currently failing.

**Written so far:** New execution.py supplies shared geometry, quoted round-trip cost, timing and coverage helpers. Candidate and order stop/target are recentered consistently while preserving signal reward distance. Candidates persist selected timeframe and a sanitized execution/settings snapshot. Forward scoring uses shared exits, hold duration, trailing and estimated funding, and refuses legacy candidates without a model version.

**Exactly what remains:** Specify migration/status for legacy candidates instead of leaving them pending forever. Capture features from the chosen timeframe, not a different default timeframe. Snapshot an allowlist of non-secret execution parameters and fingerprint it. Use the identical fill/slippage/fee model, rather than subtracting an approximate flat cost after a mid-price exit. Expose unresolved, legacy, expired and coverage-failed statuses. Resolve FundingFarmer only when its full horizon is covered.

**Method and verification:** Use a signal at 100 and quote at 200 to prove identical 190/210 geometry; compare both long/short candidate and real paper fill PnL under gaps, trails, funding and varying spread. Update old fixtures to include valid versioned settings/coverage, while preserving real regression checks.

**Why:** Evidence for one entry/exit/cost model cannot establish edge for a different executed trade.

**Completion criteria:** Identical inputs produce matching execution outcomes within explicit rounding; legacy or incomplete evidence is never labeled EDGE.

### F11 — Candle timing creates blind intervals and wrong exit dates

**Status:** Partial draft; completed signals and quote exit checks added, event-time close remains unfinished.

**Written so far:** Signal candles are filtered by completion time. Scanner can include a candle exactly at an entry boundary, skips previously scanned bars and uses the prior completed extrema for trailing to reduce same-bar lookahead. Fresh held-symbol quote checks can detect stops/targets while the entry candle is incomplete.

**Exactly what remains:** Separate submission, execution, detection and archived event timestamps. The engine obtains exit_at but still closes ordinary paper positions at processing time; pass the event time into broker close and funding. Obtain post-entry ticks/finer bars for the skipped partial candle, or label the remaining resolution limitation. Align cache expiry to bar close and show real candle/quote ages. Define pessimistic ordering without counting post-exit extrema.

**Method and verification:** Test mid-bar entry, boundary entry, cached unfinished signals, entry-bar stop touch, offline stop reconstruction and a quote gap. Ensure a yesterday stop is archived yesterday and charged funding only until that event.

**Why:** Including the whole entry bar looks into pre-entry history; skipping it permanently can miss protection. Processing time mislabels PnL and carry.

**Completion criteria:** The event/detection times and coverage limits are explicit, and all available post-entry observations participate in protection.

### F12 — Cost gate ignores observed bid/ask spread

**Status:** Partial draft; shared quoted-spread helper wired, invalid-quote cases unverified.

**Written so far:** _passes_cost, _open and candidate cost now use quoted bid/ask spread through round_trip_cost, with configured fallback when unavailable.

**Exactly what remains:** Validate finite, ordered, positive and fresh quotes for paper as well as live. Surface bid/ask, observed-versus-fallback source, spread, fees, slippage, risk width and gate threshold for each decision. Ensure the selected execution model and cost evidence agree; retain rejected decisions.

**Method and verification:** Test quoted 10% spread against a 5% stop and an 8x threshold, plus zero/NaN/inverted/stale quotes. Reconcile the exact gate cost with broker costs.

**Why:** A trade that clears a fallback spread can still be uneconomic at the real quote.

**Completion criteria:** Wide quotes fail the gate and the dashboard shows the actual inputs and rejection math.

### F13 — Funding estimates and execution times are memory-only or mislabeled facts

**Status:** Partial draft; durable estimates/provenance fields added, authoritative cashflows outstanding.

**Written so far:** Position funding cost/source and execution timestamp source are persisted; live final fills consume those fields. Fill timestamps prefer provider fields, with an explicitly named observation_estimate fallback. Trade journal now stores funding_source and timestamp_source.

**Exactly what remains:** Retrieve actual settlement cashflows and exchange fill event times, match them by owned product/position/hold interval, and distinguish allocated estimates from confirmed provider amounts. Preserve first/last fill time for partial entries and exits rather than one latest stamp. Correct funding after delayed settlement with an auditable adjustment, never a silent overwrite. Show provenance on open and closed rows.

**Method and verification:** Use realistic timestamp formats (ISO, seconds/milliseconds/microseconds) and settlement rows. Restart with an exit in flight and prove a saved $3 funding estimate survives. Test partial size changes and late provider truth.

**Why:** A rate-based estimate is useful but cannot be presented as a settled exchange charge.

**Completion criteria:** Restart loses no estimate; every cost/time states its provenance; confirmed cashflow replaces estimation through a traceable reconciliation.

### F14 — Learning policy and progress do not match consecutive-day/regime promises

**Status:** Partial draft; new streak/regime policy written, not verified by updated learning tests.

**Written so far:** Store computes longest consecutive UTC close-date run. assess/has_sample use consecutive_days. plan assesses only the current regime; overall fallback promotion was removed. Strategy payload exposes learning_trades, learning_days, regime/model and tuning values; learning progress bars use decision-bucket counts.

**Exactly what remains:** Choose and document completed streak versus current streak, calendar timezone and sample window; current code computes longest historical streak. Validate parsed epoch comparisons consistently in reset and aggregate queries. Partition by execution/settings experiment. Show aggregate metrics separately from decision metrics and make trade purpose/state/research labels agree. Guard capture when excursion coverage is unknown.

**Method and verification:** Test ten alternate trading dates across eighteen days, a true ten-day run, timezone boundaries, a thin/unseen regime with profitable overall results and negative other-regime evidence. Check UI progress against the exact allocator input.

**Why:** Displayed progress must explain the actual promotion decision, and an unrelated regime must not grant capital.

**Completion criteria:** Promotion requires the documented sample and consecutive-day policy in the selected regime/model/version; dashboard counts reconcile.

### F15 — WebSocket subscriptions and advertised consumers are disconnected

**Status:** Not implemented.

**Written so far:** The original feed subscription/catalog behavior remains. No trading consumer was added.

**Exactly what remains:** Recognize supported candlestick_<resolution> channels, distinguish available from active channels, and send unsubscribe/subscribe when symbol/channel configuration changes while connected. Handle compact batched ticker payloads by symbol. Explicitly label display-only data; wire fresh validated marks/books/fills only where intended, with REST fallback and age checks.

**Method and verification:** Test generated subscribe messages and a fake reconnecting socket; change symbols during connection, feed compact multi-symbol payloads, and assert actual active subscriptions shown in the UI. Test stale feed→REST fallback independently.

**Why:** A channel catalog or visible symbol list is not proof of a running subscription or an engine consumer.

**Completion criteria:** Displayed active channels/symbols equal sent subscriptions, and every claimed consumer has a tested live data path.

### F16 — Strategy ordering starves CrossSection and viable alternatives

**Status:** Not implemented.

**Written so far:** The existing symbol-first selection and separate CrossSection loop remain.

**Exactly what remains:** Generate symbol and universe strategy candidates before shared allocation. Evaluate candidates even when capacity prevents trading and record the reason. Apply common cooldown/cost/risk/model gates, sort by an explicit fairness rule, try the next viable candidate after a failed winner, and stop if an uncertain submission reserves that symbol. Record all held-symbol candidates, not just five. Keep random exploration separate so it cannot replace a valid live signal when exploration is disabled.

**Method and verification:** Use two signal strategies and CrossSection competing for the same symbol; make the first fail cost and verify the next eligible one is selected. Test full capacity, per-strategy limits, cooldown, roster reordering and uncertain order responses.

**Why:** The current ordering changes both who receives capital and which forward evidence is collected.

**Completion criteria:** CrossSection uses the same selection policy, valid alternatives are tried safely, and every evaluated candidate has one observable disposition.

### F17 — Opportunity funnel loses rejection paths and mixes counters with gauges

**Status:** Not implemented.

**Written so far:** funnel.KEYS/UI still omit preflight_rejected, submission_uncertain and not_selected; unknown_pending remains a summed lifetime gauge.

**Exactly what remains:** Define units: one strategy-symbol evaluation, one candidate and one submission. Add explicit error/rejection keys and display every key. Keep pending/open/unknown as current gauges, not additive lifetime totals. Count one selected signal per evaluation while preserving per-timeframe attempts separately. Record generator exceptions as evaluation_error with visible detail. Establish a candidate disposition identity.

**Method and verification:** Use a synthetic pass with every rejection path and assert evaluated candidates = accepted + rejected + unselected + unresolved, with defined no-signal/error handling. Replay two passes to prove gauges are not double-counted.

**Why:** A funnel that omits stages cannot explain why code exists but trades do not occur.

**Completion criteria:** API, stored history, lifetime counters and UI agree for every path; errors cannot masquerade as no signal.

### F18 — Dashboard refresh and important decision/state visibility are incomplete

**Status:** Partial draft; some health/progress fields added, most display wiring remains.

**Written so far:** Health cards gained isolated journal, evidence model, pending exposure and exit management. Snapshot gained excursion/funding/partial-fill fields; learning progress now references regime evidence. Merely exposing fields in JSON does not complete the required UI.

**Exactly what remains:** Refresh every selected tab at a bounded interval without overlapping requests. Render backup status/last archive/next attempt/error; selected timeframe and data age; original/executable levels; trail tuning and effective stop; MFE/MAE coverage; fill model and provenance on history; partial fills and reservations; prior source and before/after allocation. Add real input freshness to health instead of treating last successful pass as market-data age.

**Method and verification:** Run the strict-ID JavaScript smoke with new payloads, then a temporary fake-provider dashboard in a browser. Advance state while staying on PnL/Edges/Rejections/Delta/history tabs and assert each updates. Inspect empty, stale, pending, malformed and error layouts.

**Why:** Repo policy requires users to see the values acted on without reading logs.

**Completion criteria:** Each changed engine behavior has an updating visible surface; UI labels and numbers match the executing path.

### F19 — HTTP handlers race with the engine and wallet/reset operations

**Status:** Not implemented.

**Written so far:** strategy_view no longer recomputes tuning from request threads; direct threaded HTTP mutations and research workers otherwise remain.

**Exactly what remains:** Introduce an engine-owned action queue with action ID, queued/applied/error state, result and state version. Drain actions only on the engine thread between coherent passes. Serialize wallet check+mutation, resets, rebase and trading toggles; return truthful action status instead of optimistic applied state. Make snapshots immutable. Research workers use isolated inputs and publish only if their experiment/epoch version still matches.

**Method and verification:** Use simultaneous withdrawal requests and a reset between candidate evaluation/flush with barriers, not timing guesses. Test duplicate start requests and old research results completing after reset. Observe action status in the dashboard.

**Why:** A SQLite lock does not make corresponding in-memory broker/cache transitions atomic.

**Completion criteria:** Concurrent operations cannot overspend, resurrect pre-reset evidence or misreport action completion.

### F20 — Halt, cooldown and destructive reset safety are not durable

**Status:** Partial draft; hard guard now runs with entries stopped, state persistence/reset guard outstanding.

**Written so far:** _check_drawdown no longer returns early when trading_enabled is false. Reset learning clears buffered candidates, cached WFO and persisted WFO metadata. Trading-enabled state and cooldowns still default/reset in memory; full live wipe is still accepted.

**Exactly what remains:** Persist explicit entry halt and cooldown expiry per account/model; recover them before any entry. Keep exits/hard risk checks active while halted. Reject full journal wipes when live/uncertain exposure exists, and ensure CLI/UI share that guard. Serialize risk rebases and show old/new baseline. Prevent in-flight research from publishing into a new epoch.

**Method and verification:** Restart after manual stop, after a close with cooldown, and during uncertain live entry/exit. Test hard breach while stopped and CLI/UI reset attempts with owned live exposure. Use temporary DBs and fake live only.

**Why:** Restart must not undo an operator halt or erase ownership of real exposure.

**Completion criteria:** Operational state survives restart; full reset cannot abandon owned/uncertain exposure; protection remains active while entries are off.

### F21 — Fetched candle coverage is shorter than configured history

**Status:** Partial draft; chunked exit/history fetching added, completeness and warmup not finished.

**Written so far:** Signal requests use the requested bar count rather than a fixed seven-day default. History/exit requests are chunked into 1,900-bar windows and merged by timestamp. Deep history no longer truncates to 4,000/2,000 by default.

**Exactly what remains:** Use the chunk helper for signal windows over the provider cap as well. Validate complete closed bars, dedupe/order, gaps, coverage bounds, warmup and requested-versus-returned interval. Preserve per-chunk failures instead of silently treating incomplete history as adequate. Bound request budgets and expose actual first/last bar, gaps and initialized strategy status.

**Method and verification:** Fake a provider cap of 2,000 bars and request thirty days of 15m bars plus warmup; confirm all chunks and boundaries. Test 300 one-hour bars, a missing middle chunk, duplicate endpoints and rate-limit errors without making production requests.

**Why:** Requested days are not tested days; an uninitialized 200-period indicator can silently produce no signals.

**Completion criteria:** Reported coverage equals received data, warmup is adequate, and incomplete history cannot certify an edge.

### F22 — Currency, external exposure and malformed account normalization are wrong

**Status:** Partial draft; conservative rejection and multiplier fixes added, conversion/equity reconciliation unfinished.

**Written so far:** Mixed non-USD/stablecoin nonzero balances now return unvalued instead of summing raw currencies. Strict position parsing rejects malformed rows. Fresh reconciliation checks contract metadata; external notional multiplies by contract_value. Product metadata is joined into ticker-based universe selection rather than defaulting missing multipliers to 1.

**Exactly what remains:** Implement explicit authoritative currency conversion when required, including rate/time/source; do not assume USD, USDT and USDC are always interchangeable. Map product IDs through a complete paginated registry. Include external unrealized PnL in account risk with provider-equity semantics that prevent double counting. Display unsupported rows/currencies. Keep authoritative registry available before first startup reconciliation and when products leave the trading universe.

**Method and verification:** Test 100 USD + 8,500 INR, BTC multiplier 0.001, non-finite/fractional sizes, product-ID-only rows and external PnL. Compare provider cash/equity definitions before computing total equity. Test registry pagination/unknown products.

**Why:** Risk thresholds require consistent currency and contract units; silent row drops can make a held book appear empty.

**Completion criteria:** Every balance/exposure has valid dimensions and provenance, and an incomplete account response never replaces known ownership.

### F23 — Environment configuration and local PnL day boundaries are misleading

**Status:** Not implemented.

**Written so far:** Settings loader and day-boundary calculations remain as audited.

**Exactly what remains:** Load supported Settings fields from documented environment names using typed bool/int/float/tuple parsers. Validate ranges and combinations once at startup and expose a sanitized effective-settings view with source/defaults; never expose secrets. Calculate today from timezone-aware local midnight converted to UTC. Define the calendar timezone used by learning separately if different.

**Method and verification:** Test representative risk/exit/learning/research/backup overrides, invalid numbers/tuples and unsupported options. Check IST midnight at UTC 18:30 of the preceding day, before/after midnight and another timezone with daylight-saving transitions.

**Why:** Operators cannot control claimed knobs that are ignored, and wrong midnight boundaries mislabel daily performance.

**Completion criteria:** Every documented knob changes the effective setting or fails clearly; today boundaries and timezone are shown and correct.

### F24 — Indicator and strategy names differ from implemented rules

**Status:** Not implemented.

**Written so far:** Supertrend, rolling VWAP under AnchoredVWAP, and VolumeProfile generic targets remain unchanged.

**Exactly what remains:** Compute Supertrend basic bands from current HL2 and verify standard final-band/direction rules. Choose a fixed event anchor for AnchoredVWAP and persist/expose that anchor, or explicitly label the actual rolling strategy while retaining historical identifiers. Either implement VolumeProfile POC targeting through shared executable geometry or correct its description. Revalidate affected historical benchmarks after any rule change.

**Method and verification:** Use independent hand-calculated indicator vectors and deterministic bars, not tests that repeat implementation formulas. Compare long/short signal and target behavior with declared strategy documentation. Show indicator/strategy version and anchor/POC values in UI.

**Why:** Empirical evidence and strategy labels must refer to the rule actually traded.

**Completion criteria:** Names, signal rules, target rules, UI and versioned experiments agree; changed indicators cannot reuse old bench evidence blindly.

## All edge-discovery criticisms and their resolution methods

### C01 — Two incompatible EDGE labels

**Status:** Partial only: regime/model progress fields exist, but trade kind and research classification are still distinct/inconsistent.

**Exactly how to address it:** Separate trade purpose (strategy/control/exploration), allocation state and evidence state in the schema/API/UI. Reserve “proven edge” for an explicit verified policy. Persist decision-time states on the position/fill so later state changes cannot rewrite its origin. Test an active allocator with REJECTED research and require unambiguous labels.

**Why:** Users must be able to tell why capital was allocated without mistaking a name for evidence.

### C02 — Overlapping/correlated evidence and no horizon embargo

**Status:** Not implemented; WFO gained partial boundary purging but this does not solve candidate independence.

**Exactly how to address it:** Group overlapping candidate horizons into time/market clusters; purge train/test overlaps and embargo by maximum label horizon. Report raw samples and effective independent clusters. Use block/bootstrap confidence intervals across time and related symbols, with a reserved untouched evaluation period.

**Why:** Thirty correlated observations are not thirty independent confirmations; leaking overlapping outcomes across splits inflates confidence.

### C03 — Research EDGE lacks a null-beating/uncertainty requirement

**Status:** Not implemented.

**Exactly how to address it:** Capture version-matched RandomScout/null outcomes in research under the same gates, costs and coverage. Require adequate realized evidence, an explicitly specified advantage over the null and a confidence threshold. Treat absent realized evidence as unknown. Mark conditional buckets/family lift exploratory and account for multiple comparisons before selecting them.

**Why:** Positive expectancy or descriptive family association alone does not demonstrate deployable edge.

### C04 — Repeated historical selection and missing portfolio replay

**Status:** Partial scope label added; deployable portfolio validation not implemented.

**Exactly how to address it:** Keep discovery/tuning data separate from a frozen holdout. Freeze strategy, parameters, model and selection policy before the holdout. Replay engine portfolio constraints: shared leverage, ownership, fairness, timeframes, exploration, cooldown and allocation. Use multiple independent null seeds. Report signal-level research separately from portfolio results.

**Why:** A repeatedly optimized fixed-notional strategy replay cannot certify actual shared-book performance.

### C05 — Default trailing activation is beyond the normal target

**Status:** No default change or complete UI explanation implemented.

**Exactly how to address it:** Expose target R, trail trigger R and distance R, including an unreachable-before-target warning. Choose and version a coherent exit policy: earlier trail activation, a farther/partial target or explicitly disabled trailing for this geometry. Test monotonic and gap paths with conservative intrabar ordering before changing a trading rule.

**Why:** At a 1R target and 2.5R trail trigger, ordinary movement exits before trailing can activate.

### C06 — Learning claims exceed scoring/adaptation behavior; parameters mix

**Status:** Partial: stricter regime/streak policy and durable trail fields exist; experiment partition and complete policy snapshot remain.

**Exactly how to address it:** Describe learning as measured allocation/scoring plus heuristic exit tuning. Fingerprint immutable strategy/settings/exit/model experiments; avoid pooling differently sized dollar outcomes without normalized returns/risk. Freeze each position’s complete exit policy at entry, record later adaptation for future entries and display before/after policy with evidence.

**Why:** Parameter changes can change the experiment and retroactively alter open trades; the UI must show actual adaptation rather than imply signal discovery.

### C07 — Maker fill probability only scales spread credit

**Status:** Maker isolation/capital cap partially added; execution model itself remains theoretical.

**Exactly how to address it:** Keep the scenario explicitly theoretical, or implement deterministic/seeded fill/no-fill events from recorded book/trade evidence with queue/adverse-selection limitations shown. A failed maker fill must not receive directional PnL. Compare matched opportunities against taker execution and real fills if available; never promote capital from the scenario alone.

**Why:** Scaling spread credit while filling every directional trade is not a realistic probability-of-execution model.

### C08 — Operational docs and endpoint claims are stale

**Status:** Not implemented.

**Exactly how to address it:** Update README, LIVE.md and AGENTS.md from verified behavior: roster, default resolution/R, live arming/placement, tests and available/active/consumed endpoint distinctions. Add a compact feature→engine state→API→visible UI→verification matrix. Preserve historical strategy IDs and document changed rule/model versions.

**Why:** An endpoint registry and old documentation can promise behavior the app never executes or hide real live capability.

## All additional integration/recovery risks and methods

### I01 — Ticker metadata is not a validated contract registry

**Status:** Partial product join exists; no complete paginated/persisted registry verification.

**Exactly how to address it:** Page the documented products registry with preserved pagination metadata, validate operational status, tick size, contract value and settlement currency, and map by ID and symbol. Retain held-product specs outside the selected universe. Fail clearly on missing specs instead of using multiplier 1. Show registry source, age, completeness and rejected symbols.

**Why:** Correct contract units and ownership mapping depend on actual product metadata.

### I02 — Pagination is discarded and live fill retrieval is incomplete

**Status:** unfilled_size support and smaller page size added; pagination/per-order history still pending.

**Exactly how to address it:** Provide a client response mode that retains result plus cursor metadata without breaking existing callers. Use bounded cursor iteration or targeted per-order time windows for fills/history/products, dedupe IDs, retain retrieval range and completeness, and surface limits/errors. Recover delayed fills by durable order ID and client ID; do not rely on client-ID lookup forever.

**Why:** A first recent page cannot prove an old or partially filled order never existed.

### I03 — --check and offline sweep mutate the production store before the daemon lock

**Status:** Not implemented.

**Exactly how to address it:** Make connectivity check construct only the client/desk or an explicitly read-only store, not Engine migrations/recovery. Offline sweep must use an isolated research store or pure market/replay components. Any genuine journal migration takes the same instance lock as the daemon. Test that probes/research leave production file contents and journal unchanged.

**Why:** Read-only tools must not race a daemon or silently rewrite learning/ownership.

### I04 — Restore releases the lock before replacing database files

**Status:** Not implemented.

**Exactly how to address it:** Acquire and retain the exclusive instance lock through extraction, SQLite verification, preserving old DB/WAL/SHM, atomic replacement and cleanup. Use try/finally for lock release and recoverable backups on failure. Test a concurrent startup during restore and interrupted replacement. Fix weekly/monthly retention=0 to retain no extra tier candidates while keeping the newest backup.

**Why:** A check-then-release gap lets a daemon start against files being replaced.

### I05 — Research workers hide failures and publish stale epoch results

**Status:** Partial WFO/cache/buffer clearing added; worker result/error/epoch guards pending.

**Exactly how to address it:** Use isolated immutable inputs plus job IDs and epoch/settings versions. Return queued/running/completed/error state, retain error details in UI and persist results only when versions still match. Reset invalidates publication tokens; do not kill an executing order or erase operational state. Serialize start flags so duplicate requests cannot launch duplicate jobs.

**Why:** Users need to see failures, and old results must not repopulate a newly reset learning epoch.

### I06 — Null/sweep helpers mutate globals and engine random state

**Status:** Local RNG added for normal null signal; CrossSection/import/global side effects remain.

**Exactly how to address it:** Move null helpers into a pure module, inject a random.Random instance into every path, and return broker/rows/stats explicitly. Remove import-time monkeypatches and process-global seeding. Make sweep use explicit replay arguments instead of temporary mutation of strategy classes. Test importing/replaying null leaves engine callables/RNG unchanged.

**Why:** Background research must not change live strategies, exploration choices or exit code.

### I07 — Numeric/trade verification and unique close identity are insufficient

**Status:** Not implemented.

**Exactly how to address it:** Reject NaN/Infinity and invalid amounts at API, engine and store boundaries. Validate execution quantities/prices, event ordering and gross − fees − execution costs − funding = net within tolerance with documented provenance. Add a unique non-empty closed-trade identity and transactional idempotent archive after a duplicate-history dry run; retain any duplicate historical rows as audited corrections instead of silently deleting. Serialize wallet checks/mutations.

**Why:** Non-finite values bypass comparisons, duplicate closes inflate learning/wallet totals, and unbalanced records undermine evidence.

## Verification and completion workflow

1. Use temporary SQLite databases, explicit paper-safe Settings, fake REST/order/fill/socket responses and fixed timestamped datasets for focused tests. Keep credentials empty, feed disabled, backups pointed at temporary paths and live writes fake.
2. Prove each fix through behavior/contract assertions: preserved ownership, exposure ceilings, balanced costs, correct event times, exact allocation sample and visible decision state. Do not add tests that merely reproduce the implementation formula.
3. After coherent repairs, run `.venv/bin/python -m compileall -q lizard` and `.venv/bin/python -m unittest discover -s tests -q`. Investigate actual failures before repeating the whole suite.
4. Exercise the CLI single-pass path using injected fake market/provider components and a temporary database. Do not launch the real configured `uv run lizard --once` as a smoke test: it may contact authenticated endpoints or trade when armed.
5. Serve an isolated dashboard and verify the selected-tab refresh, controls/action status, model/provenance, partial orders, stale data, settings, backup and learning/edge views. Record real browser verification separately from a DOM stub.
6. Verify a consistent backup and restoration under the instance lock before any historical flag migration. Compare positions, trades, wallet, lifecycle and relevant learning aggregates before/after.
7. Rerun targeted historical studies only after the execution model is stable and versioned. Preserve original results as audit-only; separate hypothesis research from untouched validation and deployable portfolio evidence.
8. Close a ledger item only when code, safe data handling, API, direct UI visibility, meaningful regression checks and relevant integration behavior all meet its completion criteria. Record the verifying commit and check result here when completed.

## Commit handoff

Suggested documentation-only commit title: `docs: record first app audit and repair status`.

Intended staged file: `1staudit.md` only. No application release, migration or live activation is implied by this documentation commit. The draft application changes remain available for continued repair and must be reviewed and verified before a separate implementation commit. The original audit is embedded below, so this document is self-contained even if `APP_AUDIT_2026-10-08.md` is not committed.

## Original audit — complete historical appendix

The following is the original audit content, preserved verbatim. Its “no source changes” statement describes the original audit phase, before the draft repair phase documented above. Baseline code references and test results must not be read as verification of the current draft.

Original audit SHA-256 (UTF-8): `bbbdfc117686eabbbbf864eea8e6e8c39d801743d9caffea8d4ca2bd3ed92dc9`.

---

# Lizard application audit — 8 October 2026

Audited checkout: `8258c78`. Scope: all Python modules, strategy registration and signals, market data, execution and recovery, risk, learning, research/backtests/sweeps, SQLite, backups, dashboard APIs and embedded JavaScript, documentation and existing tests.

**Assessment: the app is wired enough to run and display results, but its current evidence cannot reliably establish trading edge. There are confirmed defects in learning eligibility, execution accounting, exit timing, and research/execution parity.** Live execution has additional ownership and exposure defects.

This is an audit, not a repair. Application source, trading settings, balances, and production trade records were not changed. No trading pass, authenticated provider request, live order, reset, or parameter sweep was executed.

## Evidence and limits

- Existing suite: **224 tests passed**, one run, 58 seconds (`.venv/bin/python -m unittest discover -s tests -q`). Passing tests do not cover the defects below.
- Small deterministic reproductions used temporary databases, explicit `Settings` without credentials, and fake exchange responses. Results are identified below as **reproduced**.
- Production SQLite was inspected using `mode=ro`. It contained **42 open paper positions**. **39 opened after the learning epoch but had `learning_eligible=0` and no close timestamp**. The epoch was `2026-09-25T08:08:33.921156+00:00`.
- Production records include both models: 364 learning-eligible post-epoch maker records and 736 taker records, before the separate exploration exclusion. Their stored net totals were approximately **−$7.37** and **−$2,948.02** respectively. These are raw historical totals, with different trades/settings, not a controlled maker/taker comparison.
- Dashboard JavaScript parsed successfully. No duplicate HTML IDs or missing fixed `getElementById` targets were found. Fifteen rendering paths passed a strict DOM-stub smoke check using synthetic API payloads, including positions and closed trades.
- Nothing answered at `127.0.0.1:4002`. Browser layout, a running daemon's actual behavior, provider fills, and real-account reconciliation were not validated.
- Provider-specific comparisons used [Delta's official API documentation](https://docs.delta.exchange/). Documentation discrepancies are identified as integration risks, not claims that a real response was observed failing.

P1 means fix before trusting learning results or using live execution. P2 means substantive behavior, observability, or research reliability work. Findings are ordered primarily by practical impact, not by file order.

## Findings requiring priority

### F01 — P1: restarting silently removes open positions from the learning sample

**Evidence:** [store.py:368](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:368). Startup backfill tests `julianday(closed_at) IS NOT NULL` on the **positions** table. Open positions naturally have `closed_at=NULL`, so their eligibility becomes zero even when they opened after the epoch. Recovery copies that flag into the position and eventual fill.

**Reproduced:** a post-epoch open position changed from eligible `1` to `0` merely by closing and reopening the store. The production DB already contains 39 positions matching this defect's condition.

**Impact:** valid future closes stop contributing to promotion, tuning, strategy statistics and epoch PnL. The dashboard calls them “pre-epoch” even though they opened after the reset.

**Repair direction:** determine open-position eligibility from the entry timestamp and durable reset exclusions; require a close timestamp only for closed trades. Audit previously excluded positions/trades before correcting flags. Show the exclusion reason rather than inferring it from a boolean.

### F02 — P1: paper and live state are not isolated

**Evidence:** [engine.py:200](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:200), [store.py:563](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:563), [store.py:428](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:428). Recovery loads all venues into whichever broker was selected. Positions are then keyed only by symbol. Trade learning and wallet aggregates also lack execution-model/venue separation.

**Reproduced:** a paper `OPEN` position was recovered inside `LiveBroker` with `venue='paper'`.

**Impact:** switching modes can simulate closure of a real position, park synthetic positions as unresolved, or mistake coincident exchange exposure for something Lizard owns. A matching paper journal row is not proof of ownership of an exchange position.

**Repair direction:** partition recovery, accounts, fees and learning by venue/model; require exchange order/fill ownership before managing recovered live exposure. Show both books explicitly if they share a database.

### F03 — P1: pending live entries consume no leverage budget

**Evidence:** [live.py:177](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:177), [risk.py:67](/Users/dinesh/Documents/GitHub/Lizard/lizard/risk.py:67). Both sizing and the final exposure check count only `OPEN`/`FILLED` states. New live entries remain `ACKNOWLEDGED` until a later poll.

**Reproduced:** with $10,000 equity and $50,000 of acknowledged entry orders, reserved notional was reported as zero and another $2,500 order passed the 5x limit.

**Impact:** an entire pass can submit exposure beyond the intended leverage limit before fills arrive. The exchange may reject orders on its own margin checks, but the app's limit is not enforced.

**Repair direction:** reserve worst-case exposure for submitted, acknowledged and uncertain entries until cancellation/absence is proved. Surface managed, reserved and external exposure separately.

### F04 — P1: entry-data failure can prevent management of existing positions

**Evidence:** [engine.py:1094](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1094), [engine.py:1106](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1106), [engine.py:1302](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1302). Universe/ticker/strategy work precedes exits. An empty universe returns before reconciliation, exits and drawdown handling; an uncaught refresh or feature-building failure also aborts those stages.

**Reproduced:** an empty universe caused zero exit-management calls.

Only selected-universe tickers populate `_last_tickers` ([engine.py:1111](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1111)). A held symbol that drops from that universe loses its current mark. Its unrealized PnL then falls back to entry price, and a time exit can use that fabricated flat reference.

Live entries do not submit exchange-native protective stops ([live.py:210](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:210)), so daemon availability is part of the stop-loss mechanism.

**Repair direction:** manage the held book independently and before optional research/entry work; fetch marks for held symbols regardless of eligibility for new entries. Make exit-loop health and protective-order status visible.

### F05 — P1: cached account snapshots are treated as fresh reconciliation truth

**Evidence:** [delta_desk.py:113](/Users/dinesh/Documents/GitHub/Lizard/lizard/delta_desk.py:113), [engine.py:1384](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1384), [live.py:665](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:665). The default account refresh interval is 300 seconds versus a 30-second engine loop. Reconciliation can repeatedly use the same old book while reporting a new `at` time and `ok=True`.

**Reproduced:** an open live position reconciled against an earlier cached empty book became `UNKNOWN`, while reconciliation reported success. This is the condition after an entry fills during the account-cache window.

**Impact:** newly filled positions can temporarily lose exit management; partial exits can conflict with stale larger position sizes. Readiness can appear current during that interval.

**Repair direction:** reconcile against a fresh account read after orders/fills, retain provider observation time, and distinguish “read succeeded” from “book fresh and consistent.”

### F06 — P1: partial live fills can lose ownership or distort closed-trade accounting

**Evidence:** [live.py:537](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:537), [live.py:588](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:588), [live.py:642](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:642). Entry confirmation does not reconcile executed quantity. A cancelled entry becomes `REJECTED` even when fills exist; the engine then deletes ownership. Partial exits reduce `qty` and `notional`; the final trade reports the remaining quantity/notional while adding PnL from earlier exited contracts.

**Reproduced:** a two-contract entry with one real fill and cancelled remainder became `REJECTED`. A synthetic closed response reporting a smaller fill also left the original quantity unchanged.

**Impact:** filled exposure can become unmanaged/external. Partial-exit return percentages and “invested” labels use an undersized denominator.

**Repair direction:** reconstruct all executed legs, cancelled remainders and weighted prices; retain original entry quantity/notional for trade reporting. Adopt documented remaining-size fields and reconcile fill history, not only a first page. Display partial execution explicitly.

### F07 — P1: live MFE/MAE disappear before a confirmed close reaches learning

**Evidence:** [engine.py:1729](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1729), [engine.py:1361](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1361), [live.py:645](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:645). Exit scanning calculates excursions, but an asynchronous live exit stores none of them. Later `poll_fills()` produces a `Fill` with default zero excursions, and the engine archives it directly.

**Reproduced:** a confirmed profitable live fill had `mfe=0`, `mae=0`. A profitable strategy with a full sample and zero capture was assessed as `probation`.

**Impact:** capture-aware learning systematically penalizes live strategies, and exit quality cannot be assessed correctly.

**Repair direction:** accumulate and persist excursions through the full lifecycle, including partial exits. Expose current excursion and its observation coverage on open positions.

### F08 — P1: theoretical maker performance influences real allocation and mixes with taker evidence

**Evidence:** [engine.py:282](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:282), [learning.py:144](/Users/dinesh/Documents/GitHub/Lizard/lizard/learning.py:144), [store.py:428](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:428). The top-level backtest `strategies` result is maker; taker is stored separately. Allocation priors use the maker result. Current learning SQL combines eligible maker and taker records.

**Reproduced:** maker PF 2 with losing taker PF 0.5 raised learning allocation from 0.25 to 0.5. Mixed execution models are already present in the production post-epoch records.

**Impact:** changing a simulation model can manufacture an apparent recovery/promotion. Running a backtest has an allocation side effect that the UI does not clearly announce.

**Repair direction:** use matching conservative execution evidence for allocation, isolate maker hypotheses, and version evidence by settings/model. Show the exact prior used and its effect on capital.

### F09 — P1: replay exits and carry accounting do not match the operational strategy

**Evidence:** [backtest.py:77](/Users/dinesh/Documents/GitHub/Lizard/lizard/backtest.py:77), [backtest.py:325](/Users/dinesh/Documents/GitHub/Lizard/lizard/backtest.py:325), [paper.py:203](/Users/dinesh/Documents/GitHub/Lizard/lizard/paper.py:203).

1. `_scan_exit` searches the entire future history for stop/target/trail before considering the holding deadline. **Reproduced:** a one-hour maximum hold exited at a target two hours later.
2. Historical broker positions are opened and closed with wall-clock timestamps. Funding replay supplies an entry-time rate but does not set historical holding timestamps or pass a historical settlement cost. It therefore typically charges zero settlements for multi-day historical carry trades.
3. CrossSection replay omits the normal cost-width gate, treats neutral regime differently from the engine, and uses a different minimum-universe condition ([backtest.py:235](/Users/dinesh/Documents/GitHub/Lizard/lizard/backtest.py:235)).

**Impact:** backtest, sweep and null results—including the rationale for hard benching strategies—need revalidation after parity repairs. Existing historical results cannot certify current behavior.

**Repair direction:** use one timestamped execution/exit model, enforce the earliest deadline/event, and feed historical funding settlement observations. Show actual tested interval and model version.

### F10 — P1: forward edge evidence scores different trades from those actually opened

**Evidence:** [engine.py:744](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:744), [engine.py:1553](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1553), [engine.py:777](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:777).

Candidates use the current quote as entry but retain the signal's old absolute stop/target. Actual execution shifts both levels to the current reference. **Reproduced:** for a signal at 100 and current reference 200, the candidate recorded stop/target 90/110 while the position used 190/210. The large move makes the discrepancy easy to see; normal quote drift causes the same mismatch.

The forward evaluator also uses a fixed four-hour horizon instead of the 24-hour normal/72-hour funding hold, omits trailing and funding, and fills stop/target exactly rather than applying the shared gap rules. It uses configured fallback spread rather than the observed quote spread.

**Impact:** `EDGE`/`VALIDATING` can scale allocation using evidence for a different exit and cost model. The docstring's “same exit the engine would have” assertion is false.

**Repair direction:** persist executable geometry, chosen timeframe, settings/model version and costs, then replay the shared exit/carry logic. If retaining fixed-horizon research, label it as a separate hypothesis and validate it before allocation.

### F11 — P1: candle timing leaves a stop-loss blind interval and misdates paper exits

**Evidence:** [exits.py:32](/Users/dinesh/Documents/GitHub/Lizard/lizard/exits.py:32), [engine.py:1688](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1688), [engine.py:1745](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1745).

**Reproduced:** a stop touch in the bar containing a mid-bar entry was ignored because its timestamp preceded entry. With 5m exits, that bar is permanently skipped. Including the whole bar would introduce pre-entry information, so this needs sub-bar data or a clearly specified timing model.

Signals do not filter for completed candles, and TTL caching is not synchronized to candle boundaries. A crossover or sweep can therefore act on an unfinished bar or a cached bar from the previous interval.

The engine discards the exit-bar timestamp returned by `scan_bars`; paper close and funding use processing time. After downtime, an old stop can be booked today and accrue funding after its simulated exit.

**Repair direction:** define completed-bar signal semantics and use fresh post-entry ticks/finer bars for exits. Preserve event time separately from detection time. Show both times and data resolution.

## Further wiring and behavior findings

### F12 — P2: observed spread is missing from the supposedly cost-aware entry gate

**Evidence:** [engine.py:520](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:520), [engine.py:619](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:619). The gate receives a ticker but computes cost using `Settings.spread_bps`. Actual paper execution uses the quoted spread.

**Reproduced:** a 5% stop passed the 8x-cost filter despite a quoted 10% round-trip spread. Small or illiquid quotes can invalidate the entry premise even without such an extreme example. Display the spread and total cost actually used by the gate and by execution.

### F13 — P2: live funding and execution timestamps are not durable exchange facts

**Evidence:** [live.py:166](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:166), [live.py:258](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:258), [live.py:630](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:630). Exit funding is held only in `_exit_funding`; no persisted position field restores it. **Reproduced:** an in-flight exit had a $3 memory-only funding value. Restarting before confirmation loses that value. Live close uses engine-estimated funding rather than provider settlement cashflows, and entry/close times are submission/poll times rather than fill times. Persist estimates with provenance until authoritative cashflows and execution times are available.

### F14 — P2: learning gates do not implement the documented consecutive-day/regime contract

**Evidence:** [store.py:731](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:731), [learning.py:35](/Users/dinesh/Documents/GitHub/Lizard/lizard/learning.py:35), [learning.py:88](/Users/dinesh/Documents/GitHub/Lizard/lizard/learning.py:88).

Active days are distinct closed-trade dates plus elapsed span, not a consecutive-day streak. **Reproduced:** ten trading days spread across eighteen elapsed days promoted. Overall evidence can also promote a thin or unseen current-regime pair, contrary to the repo's independent-pair rule. Dashboard trade/day progress uses overall counts even when the decision uses a regime bucket. Decide the intended policy and expose the exact bucket, streak and sample behind each allocation.

### F15 — P2: the WebSocket implementation advertises subscriptions it never makes

**Evidence:** [feed.py:69](/Users/dinesh/Documents/GitHub/Lizard/lizard/feed.py:69), [feed.py:173](/Users/dinesh/Documents/GitHub/Lizard/lizard/feed.py:173), [feed.py:132](/Users/dinesh/Documents/GitHub/Lizard/lizard/feed.py:132).

**Reproduced:** neither `candlestick_5m` nor `candlestick_15m` appeared in the subscription message. These names are in defaults but not in `CHANNELS`, so they are skipped. `set_symbols()` clears `_subscribed`, but the worker never examines it or sends a new subscription while connected. Displayed symbols can therefore differ from subscribed symbols until reconnect. The catalog includes channels that are not default subscriptions and has no control to activate them.

The engine only starts/stops the feed, sets symbols, and reads display summaries; it never consumes feed prices, books, fills or maintenance status. That makes the feed an observation panel, not a trading data path. Show this explicitly and either wire its intended consumers or narrow the claims.

### F16 — P2: selection systematically excludes some strategies and rejected evidence

**Evidence:** [engine.py:1241](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1241), [engine.py:1253](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1253), [engine.py:1232](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1232).

CrossSection runs after symbol strategies have already claimed positions, so it does not participate in the advertised fair allocation. The chosen symbol candidate is not replaced by another viable candidate when it fails cost/risk or becomes blocked live exploration. CrossSection also bypasses the cooldown check. On held symbols only the first five candidates are persisted, creating roster-order bias in forward evidence. Capacity and regime gates prevent other candidates being evaluated at all, despite the “every evaluated/rejected signal” research narrative. Include all strategies in a shared selection policy, try viable alternatives, and show coverage and rejection reasons.

### F17 — P2: the opportunity funnel cannot account for its own rejection paths

**Evidence:** [engine.py:1515](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1515), [engine.py:1622](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1622), [funnel.py:6](/Users/dinesh/Documents/GitHub/Lizard/lizard/funnel.py:6), [web.py:1581](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:1581).

`preflight_rejected` and `submission_uncertain` are incremented but omitted from `funnel.KEYS` and the UI's fixed row order. They disappear from lifetime merging and the funnel display. `not_selected` candidates are not counted as funnel rejections; multi-timeframe evaluation can count several signals for one evaluation. `unknown_pending` is a current gauge but is summed into a “lifetime” count every pass. Generator exceptions are logged at debug level and emerge as ordinary no-signal behavior. Define count units and display failure stages; add an evaluated → selected/rejected identity that actually reconciles.

### F18 — P2: several important views become stale or hide the active behavior

**Evidence:** [web.py:1028](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:1028), [web.py:2057](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:2057), [engine.py:1022](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1022), [engine.py:1804](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1804).

PnL, Edges, Rejections and Delta tabs are not periodically refreshed while selected; they can stay unchanged while evidence and trades advance. Only some tabs have the five-second refresh path. The following behavior lacks the required direct UI visibility:

- backup success/failure, archive time/path and next attempt (only log/meta);
- selected signal timeframe, actual input freshness, and original-versus-executable levels;
- tuned trail trigger/distance: tuning changes them but only ATR multiplier is shown;
- effective trailing stop and current MFE/MAE on open positions;
- per-trade execution model in the normal history tables, although the API has it;
- pending exposure reservation and underlying prior/model used for allocation.

The global taker-mode card can label a mixed-history book “truthful” even though rows contain maker simulation. Refresh selected views and expose the values actually acted on.

### F19 — P2: HTTP mutations race with the engine's mutable state

**Evidence:** [web.py:315](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:315), [web.py:348](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:348), [engine.py:428](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:428). The threaded server directly resets learning, rebases risk and changes wallet balances while the main engine can place/archive trades. SQLite's lock does not make the corresponding broker/cache changes atomic. Two withdrawal requests can each pass the same balance check. Reset can occur between a candidate evaluation and flush, admitting old buffered evidence into the new epoch. `strategy_view()` also mutates tuning from request threads. Queue mutations on the engine thread and return their applied state/version.

### F20 — P2: stopping/resetting does not preserve the intended operational safety state

**Evidence:** [engine.py:69](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:69), [engine.py:477](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:477), [engine.py:1777](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1777), [web.py:317](/Users/dinesh/Documents/GitHub/Lizard/lizard/web.py:317).

Manual trading-off is not persisted, so restart enables entries. The hard drawdown check also stops running when entries are halted, despite an existing managed book. A full wipe is accepted in live mode and deletes ownership without closing provider positions; subsequent reconciliation treats those positions as external. Cooldowns exist only in memory, so restart permits immediate re-entry. Persist explicit halt/cooldown state, keep protective risk checks active, and refuse destructive live journal wipes while exposure is owned.

### F21 — P2: configured candle coverage and requested research windows exceed what is fetched

**Evidence:** [delta_client.py:450](/Users/dinesh/Documents/GitHub/Lizard/lizard/delta_client.py:450), [market.py:255](/Users/dinesh/Documents/GitHub/Lizard/lizard/market.py:255), [market.py:278](/Users/dinesh/Documents/GitHub/Lizard/lizard/market.py:278).

Default signal fetching requests seven days regardless of `bar_limit`. One-hour data therefore contains about 168 bars, below the 200-period trend requirement; the configured 300-bar longer-timeframe trend analysis cannot initialize. Historical fetching makes one request with a claimed 4,000-bar limit, while Delta currently documents a 2,000-candle response maximum. A nominal 30-day 15m backtest needs 2,880 bars before warmup and can be truncated. The UI still reports requested days. Page/chunk the history and display actual first/last bars, missing intervals and initialized strategies.

### F22 — P2: account normalization can corrupt exposure dimensions or hide malformed rows

**Evidence:** [reconcile.py:50](/Users/dinesh/Documents/GitHub/Lizard/lizard/reconcile.py:50), [reconcile.py:62](/Users/dinesh/Documents/GitHub/Lizard/lizard/reconcile.py:62), [live.py:179](/Users/dinesh/Documents/GitHub/Lizard/lizard/live.py:179).

**Reproduced:** wallet parsing adds 100 USD and 8,500 INR as 8,600 units without conversion. External notional is `price × contract count`, omitting contract value; a BTC contract with multiplier 0.001 is counted 1,000x too large. External unrealized PnL is displayed but excluded from engine total-equity/drawdown calculations. Malformed position rows are silently skipped; a successful HTTP response can become an apparently empty book. A product-ID fallback is not mapped back to the symbol used for ownership. Normalize dimensions and validate completeness before adoption; display currency and unparsed rows.

### F23 — P2: configuration and day-boundary behavior do not match operator expectations

**Evidence:** [config.py:282](/Users/dinesh/Documents/GitHub/Lizard/lizard/config.py:282), [store.py:841](/Users/dinesh/Documents/GitHub/Lizard/lizard/store.py:841).

Only a small subset of `Settings` is loaded from environment variables; most risk, exit, learning, research and backup knobs are code constants despite the repo description saying tuning comes from `.env`. There is no effective-settings UI.

The documented `pnl_day_offset_hours=5.5` for IST adds 5.5 hours to UTC midnight, which is not IST midnight. Before that UTC time it can create a future boundary and an empty “today”; it never shifts to the previous applicable day. Use a timezone-aware local calendar boundary and show it with the actual timezone.

### F24 — P2: named indicator/strategy behavior differs from its description

**Evidence:** [indicators.py:126](/Users/dinesh/Documents/GitHub/Lizard/lizard/indicators.py:126), [strategies.py:516](/Users/dinesh/Documents/GitHub/Lizard/lizard/strategies.py:516), [strategies.py:449](/Users/dinesh/Documents/GitHub/Lizard/lizard/strategies.py:449).

Supertrend computes its next basic bands from the midpoint of **previous final bands**, rather than current `(high+low)/2`; TrendTrail therefore implements a different indicator from the usual Supertrend flip. AnchoredVWAP moves its anchor forward every bar and is a rolling VWAP, not a fixed event-anchored VWAP. VolumeProfile says it targets the point of control but emits a generic reward/risk target; no POC target is calculated. These may be acceptable custom strategies, but labels and empirical claims must refer to the implemented rules. Validate indicator output independently before reusing historical bench decisions.

## Criticism of the current edge-discovery design

These are limitations and conflicting product claims, rather than additional reproduced runtime failures.

1. **“EDGE” has two incompatible meanings.** Trade kind is `EDGE` whenever the legacy allocator says `active` ([engine.py:1221](/Users/dinesh/Documents/GitHub/Lizard/lizard/engine.py:1221)); the research state machine independently reports `UNPROVEN`, `REJECTED`, etc. An “EDGE” trade can belong to a research-rejected strategy. Separate allocation state, strategy evidence state, and trade purpose in the labels.
2. **Evidence is not independent.** Candidate dedupe is 30 minutes against a four-hour outcome; adjacent candidates share much of the same price path. Multiple crypto symbols and strategies also share market moves. The 60/40 chronological split has no horizon embargo. Sample counts, fold consistency and OOS positivity should not be read as independent confirmations.
3. **Research `EDGE` does not require beating a random baseline or a quantified uncertainty threshold.** RandomScout is intentionally excluded from candidate capture; the classifier does not compare forward edge against its outcomes. A missing realized sample becomes expectancy zero, satisfying `realized_exp >= 0`. Conditional buckets/family-lift are descriptive associations, with no correction for many comparisons.
4. **Historical validation is descriptive segmentation, not a new untouched experiment.** The same period can be rerun after knobs are selected from sweeps. Current WFO defaults to one null seed. There is no portfolio replay of the engine's shared leverage, one-symbol ownership, fairness, live multi-timeframe choice, epsilon exploration, cooldowns, or adaptive allocation. It is useful signal research, but cannot certify deployable portfolio performance.
5. **Default trailing behavior is effectively unreachable on an ordinary path.** Target is 1R while trail activation is 2.5R. A continuously moving price reaches target before trailing activates. Coarse bars can report a trail when the same bar jumps beyond activation and retraces, so the distinction depends on unknowable intrabar ordering. The UI should explain active exit geometry.
6. **Learning is allocation/scoring plus a heuristic exit adjustment.** It does not discover new signals or fit a causal trading edge. It aggregates dollar PnL across different position sizes and settings without parameter-version partitioning. The heuristic changes open-position trailing policy as strategy statistics change. Make the experiment/version and intended adaptation explicit.
7. **Maker “fill probability” scales spread credit, not the probability of a trade existing.** Every signal still receives a position and directional PnL. Candle-through-quote evidence is a fill proxy without queue position or actual fill records. The maker warning is useful, but these results remain a separate theoretical scenario.
8. **Documentation is stale in operationally important places.** `LIVE.md` says live placement is not wired; it is wired. README says nine signal strategies, 1m exits, 2R targets and no real orders, while current defaults/roster differ. `AGENTS.md` says there is no test suite, while 224 tests exist. The registry/catalog is not evidence that every provider capability is consumed by a strategy.

## Additional integration and recovery risks

- Universe selection relies on ticker `product_trading_status`, `contract_value`, and `tick_size` ([market.py:94](/Users/dinesh/Documents/GitHub/Lizard/lizard/market.py:94)). Those fields are not in Delta's documented ticker example, although this database has historical correct multipliers. Join the documented product metadata and fail closed on missing contract specifications instead of silently using 1.0. This is a documentation-contract risk, not a verified current production failure.
- `DeltaClient.unwrap()` drops pagination metadata. Live polling requests up to 200 fills but reads only one page. Provider documentation describes remaining size as `unfilled_size`, which `_filled_size()` does not use. Delayed/restarted confirmation needs per-order historical fill retrieval and full aggregation.
- `--check` is described as read-only but constructs `Store`, which runs schema/migration/backfill writes before the instance lock ([main.py:86](/Users/dinesh/Documents/GitHub/Lizard/lizard/main.py:86)). The sweep harness likewise constructs `Engine` without taking the daemon lock ([sweep.py:383](/Users/dinesh/Documents/GitHub/Lizard/lizard/sweep.py:383)). These tools can modify shared journal/eligibility state beside a daemon.
- Restore checks then releases the daemon lock before replacing files ([backup.py:107](/Users/dinesh/Documents/GitHub/Lizard/lizard/backup.py:107)); a concurrent startup can acquire it during restore. Hold the lock for the entire replacement.
- HTTP research jobs report `started` but do not retain an error result if the worker throws. A learning reset clears `_backtest_latest` but leaves `_wfo_latest` and its persisted metadata. An older research job can also publish pre-reset results after reset.
- Walk-forward imports the sweep module for null helpers; the import replaces backtest broker/scanner globals and the null replay seeds the process-global RNG. Concurrent engine exploration therefore does not have independent random state. Use pure helpers and a per-run RNG.
- Trade verification checks prices/quantity/timestamps/provenance, not finite PnL/costs or reconciliation identities. There is no unique closed-trade client-ID constraint. Wallet methods accept non-finite amounts. Validate numeric inputs and store balanced, uniquely identified execution records.

## Recommended repair order

1. Fix F01 and audit incorrectly excluded records without wiping wallet/journal/history.
2. Separate venue/model state; reserve pending exposure; repair live ownership, fresh reconciliation, partial fills and durable excursions/funding (F02–F07, F13).
3. Make existing-position management independent of universe/entry/research failures and define event-time candle semantics (F04, F11).
4. Restore parity between executed trades, candidates, historical replay, costs and funding; re-run the affected studies only after those targeted fixes (F08–F12).
5. Correct learning policy and evidence coverage, then complete the funnel, refresh and settings/decision visibility (F14–F24).

The most valuable next step is repairing the learning exclusion and execution/evidence mismatch, not adding strategies or running more parameter sweeps. More samples collected under the current behavior can reinforce incorrect conclusions.

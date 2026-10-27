import dataclasses
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from lizard import research
from lizard.config import load_settings
from lizard.engine import Engine
from lizard.execution import MODEL_VERSION
from lizard.strategies import Signal


def exec_spec(**over):
    base = {"exit_resolution": "5m", "max_holding_hours": 4.0, "funding_holding_hours": 4.0,
            "trail_trigger_r": 2.5, "trail_distance_r": 1.5}
    base.update(over)
    return json.dumps({"version": MODEL_VERSION, "model": "taker_sim",
                       "timeframe": "15m", "settings": base})


def slim_spec(**over):
    base = {"exit_resolution": "5m", "max_holding_hours": 4.0, "funding_holding_hours": 4.0,
            "funding_interval_hours": 8.0, "trail_trigger_r": 2.5, "trail_distance_r": 1.5,
            "version": MODEL_VERSION, "model": "taker_sim", "timeframe": "15m",
            "settings_hash": "deadbeef"}
    base.update(over)
    return json.dumps(base)


def five_min_bars(start_ts, n=48, price=100.0, step=0.0):
    return [{"time": start_ts + 300 * (i + 1), "open": price + i * step,
             "high": price + i * step + 0.5, "low": price + i * step - 0.5,
             "close": price + i * step, "volume": 1.0} for i in range(n)]


def settings_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


class EvidenceFamilyTests(unittest.TestCase):
    def test_price_indicators_share_one_family(self):
        for name in ("MomentumRider", "RSISwing", "GoldenCross", "TrendTrail", "BreakoutBlitz"):
            self.assertEqual(research.family_of(name), "price")
        self.assertEqual(research.family_of("CrossSection"), "relative")
        self.assertEqual(research.family_of("FundingFarmer"), "positioning")
        self.assertEqual(research.family_of("OrderFlow"), "microstructure")
        self.assertEqual(research.family_of("LiquiditySweep"), "liquidity")

    def test_context_counts_families_not_indicators(self):
        feat = {"rel_rank": 0.9, "trend_sign": 1.0, "ob_imbalance": 0.8,
                "funding_z": -2.0, "sweep_state": 0.0, "atr_pct": 0.01}
        ctx = research.candidate_context(feat, "long", "MomentumRider")
        self.assertEqual(ctx["families_present"], 5)
        self.assertEqual(ctx["families_aligned"], 4)
        self.assertEqual(set(ctx["families"]),
                         {"price", "relative", "microstructure", "positioning"})

    def test_mean_reversion_fades_momentum_family(self):
        feat = {"rel_rank": 0.95, "trend_sign": 1.0}
        mom = research.candidate_context(feat, "long", "MomentumRider")
        rev = research.candidate_context(feat, "long", "RSISwing")
        self.assertIn("relative", mom["families"])
        self.assertNotIn("relative", rev["families"])

    def test_positioning_and_liquidity_are_direct_reversal_signals(self):
        feat = {"funding_z": -2.0, "sweep_state": 1.0}
        ctx = research.candidate_context(feat, "long", "ReversionReaper")
        self.assertIn("positioning", ctx["families"])
        self.assertIn("liquidity", ctx["families"])


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        self.s = settings_for(tempfile.mkdtemp(), edge_min_sample=20, edge_min_days=2)

    def rows(self, n, mean, spread=0.01):
        import random
        random.seed(7)
        return [{"strategy": "MomentumRider", "hyp_net": mean + random.gauss(0, spread),
                 "active_day": f"2026-01-{i % 4 + 1:02d}", "regime": "trend",
                 "funding_z": 0.0, "rel_rank": 0.5, "atr_pct": 0.01,
                 "turnover_usd": 5e6, "ob_imbalance": 0.0, "families_aligned": 1,
                 "families": json.dumps(["price"])}
                for i in range(n)]

    def test_active_days_derived_from_timestamp_when_active_day_absent(self):
        rows = [{"strategy": "MomentumRider", "hyp_net": 0.001,
                 "at": f"2026-01-0{d}T12:00:00+00:00"} for d in (1, 2, 3, 4, 5)]
        self.assertEqual(research.summarize(rows)["active_days"], 5)

    def test_adequate_sample_can_leave_unproven(self):
        rows = []
        for d in range(1, 7):
            for _ in range(8):
                rows.append({"strategy": "MomentumRider", "hyp_net": 0.004,
                             "at": f"2026-01-{d:02d}T12:00:00+00:00",
                             "families": json.dumps(["price"])})
        res = research.classify("MomentumRider", rows, {"expectancy": 1.0}, self.s)
        self.assertTrue(res["data_adequate"])
        self.assertGreaterEqual(res["active_days"], 5)
        self.assertNotEqual(res["state"], "UNPROVEN")

    def test_tiny_sample_is_unproven_and_not_adequate(self):
        res = research.classify("MomentumRider", self.rows(5, 0.01), None, self.s)
        self.assertEqual(res["state"], "UNPROVEN")
        self.assertFalse(res["data_adequate"])

    def test_negative_adequate_sample_rejected(self):
        res = research.classify("MomentumRider", self.rows(60, -0.01), None, self.s)
        self.assertEqual(res["state"], "REJECTED")
        self.assertTrue(res["data_adequate"])

    def test_positive_out_of_sample_reaches_promising_or_better(self):
        res = research.classify("MomentumRider", self.rows(80, 0.006), {"expectancy": 1.0}, self.s)
        self.assertIn(res["state"], ("PROMISING", "VALIDATING", "EDGE"))
        self.assertGreater(res["oos_samples"], 0)

    def test_prior_edge_with_negative_oos_degrades(self):
        res = research.classify("MomentumRider", self.rows(60, -0.01), None, self.s,
                                prior_state="EDGE")
        self.assertEqual(res["state"], "DEGRADED")

    def test_edge_cap_never_above_one(self):
        for state in research.STATE_ORDER:
            self.assertLessEqual(research.edge_cap(state, self.s), 1.0)
        self.assertLess(research.edge_cap("REJECTED", self.s),
                        research.edge_cap("EDGE", self.s))


class StoreCandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.s = settings_for(self.tmp)
        self.engine = Engine(self.s)
        self.store = self.engine.store

    def tearDown(self):
        self.engine.close()

    def test_candidate_round_trip_and_resolution(self):
        now = datetime.now(timezone.utc)
        self.store.record_candidates([{
            "at": now.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
            "side": "long", "regime": "trend", "entry_ref": 100.0, "stop_price": 95.0,
            "target_price": 110.0, "qty": 1, "notional": 100.0, "kind": "EDGE",
            "accepted": 1, "reject_reason": "accepted", "families_aligned": 2,
            "families_present": 3, "families": json.dumps(["price", "relative"]),
        }])
        summary = self.store.candidate_summary()
        self.assertEqual(summary["candidates"], 1)
        self.assertEqual(summary["resolved"], 0)
        self.assertEqual(summary["accepted"], 1)

        old = (now - timedelta(hours=5)).isoformat()
        self.store.record_candidates([{
            "at": old, "strategy": "FundingFarmer", "symbol": "ETHUSD",
            "side": "short", "regime": "mean_reversion", "entry_ref": 50.0,
            "stop_price": 52.0, "target_price": 45.0, "kind": "EDGE", "accepted": 0,
            "reject_reason": "cost_rejected",
        }])
        pending = self.store.pending_candidates(4 * 3600, 72 * 3600, limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["symbol"], "ETHUSD")
        self.store.resolve_candidates([{**{"id": pending[0]["id"]}, "fwd_15m": 0.001,
                                        "fwd_30m": 0.002, "fwd_1h": 0.004, "fwd_4h": 0.005,
                                        "mfe_pct": 0.01, "mae_pct": -0.005, "hyp_net": 0.003}])
        self.assertEqual(self.store.candidate_summary()["resolved"], 1)
        rows = self.store.candidate_rows(resolved=True)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["hyp_net"], 0.003)

    def test_expired_candidates_are_retired_and_counted_separately(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(hours=120)).isoformat()
        self.store.record_candidates([{
            "at": old, "strategy": "MomentumRider", "symbol": "BTCUSD",
            "side": "long", "entry_ref": 100.0, "stop_price": 95.0,
            "target_price": 110.0, "accepted": 1}])
        retired = self.store.expire_candidates((now - timedelta(hours=96)).isoformat())
        self.assertEqual(retired, 1)
        summary = self.store.candidate_summary()
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["expired"], 1)
        self.assertEqual(summary["scored"], 0)
        self.assertIsNone(summary["newest_resolved_at"])

        fresh = (now - timedelta(hours=5)).isoformat()
        self.store.record_candidates([{
            "at": fresh, "strategy": "MomentumRider", "symbol": "BTCUSD",
            "side": "long", "entry_ref": 100.0, "stop_price": 95.0,
            "target_price": 110.0, "accepted": 1}])
        pending = self.store.pending_candidates(4 * 3600, 96 * 3600, limit=10)
        self.assertEqual(len(pending), 1)
        self.store.resolve_candidates([{**{"id": pending[0]["id"]}, "fwd_15m": 0.001,
                                        "fwd_30m": 0.002, "fwd_1h": 0.004, "fwd_4h": 0.005,
                                        "mfe_pct": 0.01, "mae_pct": -0.005, "hyp_net": 0.003}])
        summary = self.store.candidate_summary()
        self.assertEqual(summary["scored"], 1)
        self.assertEqual(summary["expired"], 1)
        self.assertEqual(summary["resolved"], 2)
        self.assertEqual(summary["newest_resolved_at"], fresh)

        self.assertEqual(self.store.expire_candidates((now - timedelta(hours=96)).isoformat()), 0)

    def test_edge_state_history_and_persistence(self):
        self.store.save_edge_state("MomentumRider", {"state": "PROMISING", "samples": 40,
                                                     "expectancy": 0.001, "profit_factor": 1.2,
                                                     "max_drawdown": 0.1, "oos_expectancy": 0.001,
                                                     "active_days": 6, "reason": "promising"}, 0.5)
        self.store.save_edge_state("MomentumRider", {"state": "EDGE", "samples": 80,
                                                     "expectancy": 0.002, "profit_factor": 1.5,
                                                     "max_drawdown": 0.08, "oos_expectancy": 0.002,
                                                     "active_days": 12, "reason": "edge"}, 1.0)
        states = self.store.edge_states()
        self.assertEqual(states["MomentumRider"]["state"], "EDGE")
        hist = self.store.edge_state_history("MomentumRider")
        self.assertEqual([h["state"] for h in hist], ["EDGE", "PROMISING"])

    def test_missing_features_persist_as_null_not_zero(self):
        self.store.record_candidates([{
            "at": datetime.now(timezone.utc).isoformat(), "strategy": "OrderFlow",
            "symbol": "BTCUSD", "side": "long", "accepted": 0,
            "funding_z": None, "ob_imbalance": None, "vol_dir": None, "sweep_state": None,
            "rel_rank": 0.9, "turnover_usd": 5e6}])
        row = self.store.candidate_rows(resolved=False)[0]
        for col in ("funding_z", "ob_imbalance", "vol_dir", "sweep_state"):
            self.assertIsNone(row[col], col)
        self.assertAlmostEqual(row["rel_rank"], 0.9)
        self.assertAlmostEqual(row["turnover_usd"], 5e6)

    def test_edge_state_survives_restart(self):
        self.store.save_edge_state("FundingFarmer", {"state": "EDGE", "samples": 90,
                                                     "expectancy": 0.002, "profit_factor": 1.6,
                                                     "max_drawdown": 0.05, "oos_expectancy": 0.001,
                                                     "active_days": 15, "data_adequate": True,
                                                     "reason": "edge"}, 1.0)
        self.engine.close()
        engine2 = Engine(self.s)
        try:
            self.assertEqual(engine2.store.edge_states()["FundingFarmer"]["state"], "EDGE")
            self.assertTrue(engine2.store.edge_states()["FundingFarmer"]["data_adequate"])
        finally:
            engine2.close()

    def test_book_snapshots_are_bounded(self):
        for i in range(10):
            self.store.record_book_snapshots(
                f"2026-01-01T00:00:{i:02d}+00:00",
                [{"symbol": "BTCUSD", "best_bid": 100.0 + i, "best_ask": 101.0 + i,
                  "bid_size": 1.0, "ask_size": 1.0}], limit=5)
        rows = self.store.book_snapshots(limit=100)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["best_bid"], 109.0)  # newest kept

    def test_reset_learning_clears_research_evidence(self):
        self.store.record_candidates([{"at": datetime.now(timezone.utc).isoformat(),
                                       "strategy": "OrderFlow", "symbol": "BTCUSD",
                                       "side": "long", "accepted": 0}])
        self.store.save_edge_state("OrderFlow", {"state": "PROMISING", "samples": 40}, 0.5)
        self.store.reset_learning()
        self.assertEqual(self.store.candidate_summary()["candidates"], 0)
        self.assertEqual(self.store.edge_states(), {})


class EngineResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.s = settings_for(self.tmp, edge_min_sample=3, edge_min_days=1,
                              edge_resolve_seconds=0, candidate_dedupe_min=0,
                              edge_resolve_horizon_hours=4.0, max_holding_hours=4.0)
        self.engine = Engine(self.s)

    def tearDown(self):
        self.engine.close()

    def _uptrend(self, base=100.0, n=60):
        base_time = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        return [{"time": base_time + i * 3600, "open": base + i, "high": base + i + 1,
                 "low": base + i - 1, "close": base + i + 0.5, "volume": 10.0}
                for i in range(n)]

    def test_features_and_candidate_recording(self):
        symbols = ["BTCUSD", "ETHUSD"]
        bars = {"BTCUSD": self._uptrend(100.0), "ETHUSD": self._uptrend(50.0)}
        tickers = {"BTCUSD": {"best_bid": 99.9, "best_ask": 100.1, "bid_size": 8,
                              "ask_size": 2, "turnover_usd": 5e6, "funding_rate": 0.01},
                   "ETHUSD": {"best_bid": 50.0, "best_ask": 50.1, "bid_size": 1,
                              "ask_size": 9, "turnover_usd": 3e6, "funding_rate": -0.02}}
        self.engine._build_features(symbols, {self.s.timeframes[-1]: bars}, tickers, {})
        self.assertIn("rel_rank", self.engine._features["BTCUSD"])
        for sym in symbols:
            self.assertGreaterEqual(self.engine._features[sym]["rel_rank"], 0.0)
            self.assertLessEqual(self.engine._features[sym]["rel_rank"], 1.0)
        self.assertNotEqual(self.engine._features["BTCUSD"]["rel_rank"],
                            self.engine._features["ETHUSD"]["rel_rank"])
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "uptrend")
        self.engine._note_candidate("MomentumRider", sig, tickers["BTCUSD"], "EDGE",
                                    True, "accepted")
        self.engine._flush_candidates()
        self.assertEqual(self.engine.store.candidate_summary()["candidates"], 1)
        stored = self.engine.store.conn.execute(
            "SELECT execution_spec FROM candidates ORDER BY id DESC LIMIT 1").fetchone()
        spec = json.loads(stored["execution_spec"])
        self.assertNotIn("settings", spec)          # slim, not the whole Settings dump
        self.assertIn("settings_hash", spec)

    def test_forward_outcome_resolves_slim_spec(self):
        at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        bars = five_min_bars(at.timestamp(), price=100.0, step=0.5)
        row = {"at": at.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
               "side": "long", "entry_ref": 100.0, "stop_price": 90.0, "target_price": 110.0,
               "cost_frac": 0.001, "funding_rate": 0.0, "execution_spec": slim_spec()}
        out, status = self.engine._forward_outcome(row, bars)
        self.assertEqual(status, "resolved")
        self.assertGreater(out["fwd_1h"], 0)

    def test_forward_outcome_is_direction_adjusted(self):
        at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        bars = five_min_bars(at.timestamp(), price=100.0, step=0.5)
        row = {"at": at.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
               "side": "long", "entry_ref": 100.0, "stop_price": 90.0, "target_price": 110.0,
               "cost_frac": 0.001, "funding_rate": 0.0, "execution_spec": exec_spec()}
        out, status = self.engine._forward_outcome(row, bars)
        self.assertEqual(status, "resolved")
        self.assertIsNotNone(out)
        self.assertGreater(out["fwd_1h"], 0)
        short, status = self.engine._forward_outcome({**row, "side": "short"}, bars)
        self.assertEqual(status, "resolved")
        self.assertLess(short["fwd_1h"], 0)

    def test_legacy_candidate_is_retired_not_left_pending(self):
        now = datetime.now(timezone.utc)
        self.engine.store.record_candidates([{
            "at": (now - timedelta(hours=6)).isoformat(), "strategy": "MomentumRider",
            "symbol": "BTCUSD", "side": "long", "entry_ref": 100.0,
            "stop_price": 95.0, "target_price": 110.0, "accepted": 1}])
        self.engine.market.candles_since = lambda *a, **k: {"BTCUSD": []}
        self.engine._resolve_candidates()
        self.assertEqual(self.engine.store.pending_candidates(10 * 3600, 72 * 3600), [])

    def test_resolve_candidates_expires_stale_backlog_without_fetching(self):
        now = datetime.now(timezone.utc)
        self.engine.store.record_candidates([{
            "at": (now - timedelta(hours=120)).isoformat(),
            "strategy": "MomentumRider", "symbol": "BTCUSD", "side": "long",
            "entry_ref": 100.0, "stop_price": 95.0, "target_price": 110.0,
            "accepted": 1}])
        fetched = {"n": 0}

        def no_fetch(*args, **kwargs):
            fetched["n"] += 1
            return {}

        self.engine.market.candles_since = no_fetch
        self.assertEqual(self.engine._resolve_candidates(), 1)
        self.assertEqual(fetched["n"], 0)
        summary = self.engine.store.candidate_summary()
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["expired"], 1)

    def test_full_pass_offline_builds_edge_view(self):
        base_time = datetime.now(timezone.utc).timestamp() - 3600 * 400
        bars = [{"time": base_time + i * 900, "open": 100.0, "high": 100.0,
                 "low": 100.0, "close": 100.0, "volume": 10.0} for i in range(300)]
        tickers = {"BTCUSD": {"best_bid": 99.9, "best_ask": 100.1, "bid_size": 1,
                              "ask_size": 1, "turnover_usd": 5e6, "funding_rate": 0.0},
                   "ETHUSD": {"best_bid": 50.0, "best_ask": 50.1, "bid_size": 1,
                              "ask_size": 1, "turnover_usd": 5e6, "funding_rate": 0.0}}
        e = self.engine
        e.market.refresh_universe = lambda force=False: []
        e.market.symbols = lambda: ["BTCUSD", "ETHUSD"]
        e.market.product_specs = lambda: {"BTCUSD": {"contract_value": 1.0},
                                          "ETHUSD": {"contract_value": 1.0}}
        e.market.tickers_map = lambda symbols=None: tickers
        e.market.candles = lambda symbols, res, limit: {s: bars for s in symbols}
        e.market.funding_history = lambda symbols, **k: {}
        e.market.funding_series_cached = lambda symbols: {}
        e.market.candles_since = lambda symbols, res, s0, e0: {s: bars for s in symbols}
        e.desk.refresh = lambda force=False: {}
        e.feed.set_symbols = lambda syms: None
        e.run_pass()
        view = e.edge_view()
        self.assertTrue(view["enabled"])
        self.assertEqual(len(view["strategies"]), len(research.FAMILY_BY_STRATEGY))
        self.assertIn("strategies", e.snapshot())

    def test_resolution_waits_until_4h_price_exists(self):
        now = datetime.now(timezone.utc)
        at = now - timedelta(hours=6)
        self.engine.store.record_candidates([{
            "at": at.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
            "side": "long", "entry_ref": 100.0, "stop_price": 95.0, "target_price": 110.0,
            "accepted": 1, "families": json.dumps(["price"]),
            "execution_spec": exec_spec(exit_resolution="15m")}])
        start = at.timestamp()

        def bars(n):
            return [{"time": start + 900 * (i + 1), "open": 100.0, "high": 100.4,
                     "low": 99.9, "close": 100.2} for i in range(n)]

        self.engine.market.candles_since = lambda *a, **k: {"BTCUSD": bars(4)}
        self.engine._resolve_candidates()
        self.assertEqual(self.engine.store.candidate_summary()["resolved"], 0)

        self.engine.market.candles_since = lambda *a, **k: {"BTCUSD": bars(20)}
        self.engine._resolve_candidates()
        self.assertEqual(self.engine.store.candidate_summary()["resolved"], 1)
        row = self.engine.store.candidate_rows(resolved=True)[0]
        self.assertIsNotNone(row["fwd_4h"])

    def test_edge_recompute_is_event_and_interval_gated(self):
        import time as _time
        calls = {"n": 0}
        orig = research.conditional_tables

        def spy(rows, settings):
            calls["n"] += 1
            return orig(rows, settings)

        research.conditional_tables = spy
        try:
            e = self.engine
            e._recompute_edges(force=True)
            self.assertEqual(calls["n"], 1)
            # unchanged evidence, fresh interval -> skipped
            e._last_edge_recompute = _time.monotonic()
            e._edge_dirty = False
            e._recompute_edges()
            self.assertEqual(calls["n"], 1)
            # new evidence marks dirty -> recompute
            e._edge_dirty = True
            e._recompute_edges()
            self.assertEqual(calls["n"], 2)
            # interval elapsed -> recompute even without new evidence
            e._edge_dirty = False
            e._last_edge_recompute = _time.monotonic() - self.s.edge_recompute_seconds - 1
            e._recompute_edges()
            self.assertEqual(calls["n"], 3)
        finally:
            research.conditional_tables = orig

    def test_resolve_candidates_returns_new_count(self):
        now = datetime.now(timezone.utc)
        at = now - timedelta(hours=6)
        self.engine.store.record_candidates([{
            "at": at.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
            "side": "long", "entry_ref": 100.0, "stop_price": 95.0, "target_price": 110.0,
            "accepted": 1, "families": json.dumps(["price"]),
            "execution_spec": exec_spec()}])
        bars = five_min_bars(at.timestamp(), price=100.0, step=0.2)
        self.engine.market.candles_since = lambda *a, **k: {"BTCUSD": bars}
        self.assertEqual(self.engine._resolve_candidates(), 1)
        self.assertEqual(self.engine._resolve_candidates(), 0)

    def test_daily_evidence_logs_once_per_day(self):
        self.engine._recompute_edges()
        self.engine.store.set_meta("evidence_daily_at", "")
        with self.assertLogs("lizard.engine", level="INFO") as cm:
            self.engine._log_daily_evidence()
        self.assertTrue(any("EVIDENCE" in line for line in cm.output))
        today = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(self.engine.store.get_meta("evidence_daily_at"), today)
        self.engine._log_daily_evidence()  # same day -> no-op, no raise

    def test_edge_allocation_only_acts_on_adequate_evidence(self):
        self.engine._regime = "neutral"
        self.engine._edge_states = {}
        base = self.engine._allocations({})["MomentumRider"]["weight"]
        self.assertAlmostEqual(base, self.s.learning_weight)

        self.engine._edge_states = {"MomentumRider": {
            "state": "PROMISING", "multiplier": 0.5, "data_adequate": False}}
        self.assertAlmostEqual(
            self.engine._allocations({})["MomentumRider"]["weight"], base)

        self.engine._edge_states = {"MomentumRider": {
            "state": "EDGE", "multiplier": 1.0, "data_adequate": True}}
        # Validating/EDGE evidence may lift a still-learning strategy to its cap.
        self.assertAlmostEqual(
            self.engine._allocations({})["MomentumRider"]["weight"], 1.0)

        self.engine._edge_states = {"MomentumRider": {
            "state": "DEGRADED", "multiplier": 0.25, "data_adequate": True}}
        self.assertAlmostEqual(
            self.engine._allocations({})["MomentumRider"]["weight"], 0.25)

    def test_engine_resolves_pending_candidate_and_populates_edge_view(self):
        now = datetime.now(timezone.utc)
        at = now - timedelta(hours=6)
        self.engine.store.record_candidates([{
            "at": at.isoformat(), "strategy": "MomentumRider",
            "symbol": "BTCUSD", "side": "long", "regime": "trend", "entry_ref": 100.0,
            "stop_price": 95.0, "target_price": 110.0, "kind": "EDGE", "accepted": 1,
            "families_aligned": 1, "families": json.dumps(["price"]),
            "execution_spec": exec_spec()}])
        bars = five_min_bars(at.timestamp(), price=100.0, step=0.2)
        self.engine.market.candles_since = lambda symbols, res, s0, e0: {"BTCUSD": bars}
        self.engine._resolve_candidates()
        self.assertEqual(self.engine.store.candidate_summary()["resolved"], 1)
        self.engine._recompute_edges()
        view = self.engine.edge_view()
        self.assertTrue(view["enabled"])
        self.assertTrue(any(s["strategy"] == "MomentumRider" for s in view["strategies"]))

    def test_full_pass_survives_provider_network_errors(self):
        e = self.engine

        def boom(*a, **k):
            raise RuntimeError("network down")

        e.market.refresh_universe = boom
        e.market.symbols = lambda: ["BTCUSD", "ETHUSD"]
        e.market.product_specs = lambda: {"BTCUSD": {"contract_value": 1.0},
                                          "ETHUSD": {"contract_value": 1.0}}
        e.market.tickers_map = boom
        e.market.candles = lambda symbols, res, limit: {s: [] for s in symbols}
        e.market.funding_history = lambda symbols, **k: {}
        e.market.funding_series_cached = lambda symbols: {}
        e.market.candles_since = lambda *a, **k: {}
        e.desk.refresh = lambda force=False: {}
        e.feed.set_symbols = lambda syms: None
        e.run_pass()  # a provider blip must not abort the pass
        self.assertIsNotNone(e.snapshot().get("last_pass_at"))


class SingleInstanceTests(unittest.TestCase):
    def test_exclusive_flock_blocks_a_second_engine(self):
        import fcntl
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "lizard.db.lock")
        first = open(path, "w")
        fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
        second = open(path, "w")
        with self.assertRaises(OSError):
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Releasing the first frees the lock for a restart.
        first.close()
        fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        second.close()


if __name__ == "__main__":
    unittest.main()

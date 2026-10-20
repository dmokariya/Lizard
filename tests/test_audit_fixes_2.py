import dataclasses
import json
import math
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from lizard import backtest, backup, sweep
from lizard.config import Settings, settings_fingerprint
from lizard.engine import Engine
from lizard.feed import DeltaFeed
from lizard.learning import apply_backtest_prior, assess
from lizard.paper import Fill, PaperBroker
from lizard.store import Store, local_day_start
from lizard.strategies import Signal
from lizard.web import origin_allowed


def fill(client_id="c1", pnl=1.0, model="taker_sim", opened="2026-10-01T00:00:00+00:00",
         closed="2026-10-01T01:00:00+00:00"):
    return Fill(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                entry_price=100.0, exit_price=101.0, stop_price=99.0, target_price=102.0,
                pnl=pnl, reason="target", opened_at=opened, closed_at=closed,
                notional=100.0, client_id=client_id, execution_model=model)


def settings_for(tmp):
    return Settings(db_path=os.path.join(tmp, "t.db"), feed_enabled=False,
                    starting_equity=10_000.0)


class BoundaryTests(unittest.TestCase):
    def test_ist_local_midnight_is_previous_utc_evening(self):
        now = datetime(2026, 10, 19, 3, 0, tzinfo=timezone.utc)
        start, day = local_day_start(now, 5.5)
        self.assertEqual(day, "2026-10-19")
        self.assertEqual(start.isoformat(), "2026-10-18T18:30:00+00:00")

    def test_utc_boundary_is_midnight(self):
        now = datetime(2026, 10, 19, 3, 0, tzinfo=timezone.utc)
        start, day = local_day_start(now, 0.0)
        self.assertEqual(day, "2026-10-19")
        self.assertEqual(start.isoformat(), "2026-10-19T00:00:00+00:00")


class StreakAndStaleTests(unittest.TestCase):
    def test_consecutive_days_is_the_current_trailing_streak(self):
        self.assertEqual(Store._consecutive_days("2026-10-01,2026-10-02,2026-10-04,2026-10-05,2026-10-06"), 3)
        self.assertEqual(Store._consecutive_days("2026-10-01,2026-10-02"), 2)
        self.assertEqual(Store._consecutive_days(""), 0)

    def test_stale_evidence_cannot_promote(self):
        stats = {"trades": 40, "consecutive_days": 12, "span_days": 12.0,
                 "expectancy": 2.0, "profit_factor": 1.5, "avg_capture": 0.6,
                 "last_at": "2026-01-01T00:00:00+00:00"}
        now = datetime(2026, 10, 19, tzinfo=timezone.utc)
        out = assess(stats, Settings(promotion_days=10), now=now)
        self.assertEqual(out["state"], "learning")
        self.assertIn("stale", out["reason"])


class WalletAccountTests(unittest.TestCase):
    def test_wallet_spans_every_paper_model_and_excludes_exchange(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(os.path.join(tmp, "t.db"), execution_model="taker_sim")
            s.record_trade(fill("t1", 5.0, "taker_sim"))
            s.record_trade(fill("m1", -3.0, "maker_sim"))
            s.record_trade(fill("l1", 1.0, None))
            s.record_trade(fill("x1", -4.0, "exchange"))
            summary = s.wallet_summary(1000.0, "taker_sim")
            self.assertAlmostEqual(summary["realized_pnl"], 3.0)
            self.assertAlmostEqual(summary["realized_pnl_model"], 5.0)
            self.assertAlmostEqual(summary["balance"], 1003.0)
            s.close()


class ModelIsolationTests(unittest.TestCase):
    def test_candidates_and_edge_states_are_model_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(os.path.join(tmp, "t.db"), execution_model="taker_sim")
            for i, model in enumerate(("taker_sim", "maker_sim", None)):
                s.record_candidates([{
                    "at": "2026-10-01T00:00:00+00:00", "execution_model": model,
                    "strategy": "MomentumRider", "symbol": "BTCUSD", "side": "long",
                    "entry_ref": 100.0, "stop_price": 99.0, "target_price": 101.0,
                }])
            rows = s.candidate_rows(resolved=False, execution_model="taker_sim")
            self.assertEqual({r["execution_model"] for r in rows}, {"taker_sim"})
            self.assertEqual(s.candidate_summary("taker_sim")["candidates"], 2)
            self.assertEqual(s.candidate_summary("maker_sim")["candidates"], 1)

            s.save_edge_state("MomentumRider", {"state": "EDGE", "samples": 40}, 1.0,
                              execution_model="maker_sim")
            s.save_edge_state("MomentumRider", {"state": "REJECTED", "samples": 40}, 0.05,
                              execution_model="taker_sim")
            self.assertEqual(s.edge_states("taker_sim")["MomentumRider"]["state"], "REJECTED")
            self.assertEqual(s.edge_states("maker_sim")["MomentumRider"]["state"], "EDGE")
            s.close()


class ResetCleanupTests(unittest.TestCase):
    def test_full_reset_clears_research_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(os.path.join(tmp, "t.db"))
            s.save_backtest({"at": "x", "strategies": {}}, {})
            s.register_hypothesis("h", "statement")
            s.record_book_snapshots("2026-10-01T00:00:00+00:00",
                                    [{"symbol": "BTCUSD", "best_bid": 1, "best_ask": 2}])
            s.reset()
            self.assertIsNone(s.backtest_latest())
            self.assertEqual(s.hypotheses(), [])
            self.assertEqual(s.book_snapshots(), [])
            s.close()


class OriginTests(unittest.TestCase):
    def test_same_origin_and_non_browser_requests_are_allowed(self):
        self.assertTrue(origin_allowed({"Host": "127.0.0.1:4002"}))
        self.assertTrue(origin_allowed({
            "Host": "127.0.0.1:4002", "Origin": "http://127.0.0.1:4002"}))
        self.assertFalse(origin_allowed({
            "Host": "127.0.0.1:4002", "Origin": "https://evil.example"}))
        self.assertFalse(origin_allowed({
            "Host": "127.0.0.1:4002",
            "Content-Type": "application/x-www-form-urlencoded"}))
        self.assertTrue(origin_allowed({
            "Host": "127.0.0.1:4002", "Content-Type": "application/json"}))


class ReadOnlyStoreTests(unittest.TestCase):
    def test_missing_read_only_store_does_not_create_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "missing.db")
            s = Store(path, read_only=True)
            self.assertTrue(s.read_only)
            self.assertFalse(os.path.exists(path))
            s.close()

    def test_read_only_store_does_not_migrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            s = Store(path)
            s.record_trade(fill("c1", 2.0))
            s.close()
            ro = Store(path, read_only=True)
            self.assertAlmostEqual(ro.realized_pnl(), 2.0)
            self.assertEqual(ro.hypotheses(), [])
            ro.close()


class RetentionTests(unittest.TestCase):
    def test_zero_tiers_keep_only_the_newest_daily_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            for stamp in ("2026-10-01-030000", "2026-10-02-030000", "2026-10-03-030000"):
                open(os.path.join(tmp, f"lizard-backup-{stamp}.zip"), "w").close()
            backup.apply_retention(tmp, daily=1, weekly=0, monthly=0)
            self.assertEqual(os.listdir(tmp), ["lizard-backup-2026-10-03-030000.zip"])


class TunedTrailTests(unittest.TestCase):
    def test_paper_broker_uses_supplied_trail(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000)
        pos = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0,
                     "t", trail_trigger_r=2.0, trail_distance_r=1.0)
        self.assertEqual(pos.trail_trigger_r, 2.0)
        self.assertEqual(pos.trail_distance_r, 1.0)

    def test_engine_open_passes_tuned_trail(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(settings_for(tmp))
            e._tuning = {"MomentumRider": {"trail_trigger_r": 2.0,
                                           "trail_distance_r": 1.0}}
            sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "t")
            self.assertTrue(e._open("BTCUSD", "MomentumRider", sig,
                                    {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0))
            self.assertEqual(e.broker.positions["BTCUSD"].trail_trigger_r, 2.0)
            self.assertEqual(e.broker.positions["BTCUSD"].trail_distance_r, 1.0)
            e.close()


class RiskMetricPersistenceTests(unittest.TestCase):
    def test_paper_close_stamps_initial_risk_and_store_computes_r(self):
        b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000)
        b.open("BTCUSD", "MomentumRider", "long", 2, 100.0, 95.0, 110.0, 1.0, "t")
        closed = b.close("BTCUSD", 105.0, "target")
        self.assertIsNotNone(closed)
        risk = abs(closed.entry_price - closed.stop_price) * closed.qty
        self.assertAlmostEqual(closed.initial_risk, risk)
        self.assertAlmostEqual(closed.return_pct,
                               closed.pnl / closed.notional * 100.0)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "t.db"), execution_model="taker_sim")
            store.record_trade(closed)
            st = store.strategy_stats()["MomentumRider"]
            self.assertEqual(st["trades"], 1)
            self.assertEqual(st["r_trades"], 1)
            self.assertAlmostEqual(st["avg_r"], closed.pnl / risk)
            self.assertAlmostEqual(st["avg_return_pct"], closed.return_pct)
            row = store.list_trades()[0]
            self.assertAlmostEqual(row["r_multiple"], closed.pnl / risk)
            self.assertAlmostEqual(row["mfe_pct"], closed.mfe / closed.notional * 100.0)
            self.assertAlmostEqual(row["mae_pct"], closed.mae / closed.notional * 100.0)
            store.close()


class RunningTradeInfoTests(unittest.TestCase):
    def test_open_position_snapshot_exposes_risk_roi_r_and_excursions(self):
        with tempfile.TemporaryDirectory() as tmp:
            e = Engine(settings_for(tmp))
            pos = e.broker.open("BTCUSD", "MomentumRider", "long", 2,
                                100.0, 95.0, 110.0, 1.0, "t")
            pos.mfe, pos.mae = 8.0, 2.0
            e._last_tickers["BTCUSD"] = {"last": 105.0, "mark": 105.0}
            row = next(p for p in e.snapshot()["positions"] if p["symbol"] == "BTCUSD")
            risk = abs(pos.entry_price - pos.stop_price) * pos.qty
            uplift = (105.0 - pos.entry_price) * pos.qty
            self.assertAlmostEqual(row["initial_risk"], risk, places=2)
            self.assertAlmostEqual(row["roi_pct"], uplift / pos.notional * 100.0, places=2)
            self.assertAlmostEqual(row["r_now"], uplift / risk, places=2)
            self.assertAlmostEqual(row["mfe_pct"], 8.0 / pos.notional * 100.0, places=2)
            self.assertAlmostEqual(row["mae_pct"], 2.0 / pos.notional * 100.0, places=2)
            self.assertGreaterEqual(row["hold_seconds"], 0)
            e.close()


class BacktestPriorTests(unittest.TestCase):
    def test_prior_requires_the_current_settings_fingerprint(self):
        s = Settings(fill_mode="taker")
        alloc = {"MomentumRider": {"state": "learning", "weight": 0.25, "reason": ""}}
        bt = {"model_version": "execution_v2", "taker": {"MomentumRider": {
            "trades": 40, "profit_factor": 0.5, "avg_capture": 0.1}}}
        unchanged = apply_backtest_prior(dict(alloc), bt, s)
        self.assertEqual(unchanged["MomentumRider"]["weight"], 0.25)
        bt["settings_fingerprint"] = settings_fingerprint(s)
        applied = apply_backtest_prior(dict(alloc), bt, s)
        self.assertEqual(applied["MomentumRider"]["weight"], s.explore_weight)


class EpochTimestampTests(unittest.TestCase):
    def test_offset_timestamp_is_compared_as_an_instant(self):
        """A +05:30 value sorts above a UTC epoch textually but is earlier in time."""
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(os.path.join(tmp, "t.db"), execution_model="taker_sim")
            s.reset_learning(epoch="2026-10-19T00:00:00+00:00")
            s.record_trade(fill("pre", opened="2026-10-19T00:00:00+05:30",
                                closed="2026-10-19T00:30:00+05:30"))
            s.record_trade(fill("post", opened="2026-10-19T06:00:00+05:30",
                                closed="2026-10-19T06:30:00+05:30"))
            self.assertEqual(s.learning_sample()["trades"], 1)
            s.close()


def synth_bars(n=320, base=100.0, phase=0.0):
    return [{"time": 1_700_000_000 + i * 3600,
             "open": base + 20.0 * math.sin(i / 25.0 + phase) + i * 0.05,
             "high": (base + 20.0 * math.sin(i / 25.0 + phase) + i * 0.05) * 1.004,
             "low": (base + 20.0 * math.sin(i / 25.0 + phase) + i * 0.05) * 0.996,
             "close": base + 20.0 * math.sin(i / 25.0 + phase) + i * 0.05,
             "volume": 100.0 + (i % 7) * 15}
            for i in range(n)]


class BacktestTuningTests(unittest.TestCase):
    def test_run_backtest_uses_the_tuned_trail(self):
        captured = {}

        class CapturingBroker(PaperBroker):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.trails = []
                captured["broker"] = self

            def open(self, *a, **k):
                pos = super().open(*a, **k)
                self.trails.append((pos.trail_trigger_r, pos.trail_distance_r))
                return pos

        with tempfile.TemporaryDirectory() as tmp:
            s = dataclasses.replace(settings_for(tmp), backtest_days=30,
                                    backtest_resolution="1h", bar_limit=300)
            symbols = ["BTCUSD", "ETHUSD"]
            bars = {"BTCUSD": synth_bars(),
                    "ETHUSD": synth_bars(base=50.0, phase=0.7)}
            specs = {sym: {"contract_value": 1.0} for sym in symbols}
            res = backtest.run_backtest(
                s, symbols, bars, specs, _regimes=["trend"] * len(bars["BTCUSD"]),
                fill_mode="taker", broker_factory=CapturingBroker,
                tuning={"MomentumRider": {"trail_trigger_r": 0.3,
                                          "trail_distance_r": 0.2}})
            self.assertIn((0.3, 0.2), captured["broker"].trails)
            self.assertGreaterEqual(
                res["strategies"]["MomentumRider"]["reasons"].get("trail", 0), 1)


class GoLiveDsrTests(unittest.TestCase):
    def test_gate_redeflates_with_trial_std_and_configured_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = dataclasses.replace(settings_for(tmp), go_live_trial_count=100)
            e = Engine(s)
            try:
                e.strategy_view = lambda **k: [
                    {"name": "X", "state": "active", "benched": False}]
                e.store.learning_sample = lambda **k: {"days": 10}
                e.store.regime_stats = lambda **k: {
                    ("X", "trend"): {"trades": 12},
                    ("X", "mean_reversion"): {"trades": 12}}
                e.store.realized_pnl = lambda *a, **k: 5.0
                e.walk_forward_latest = lambda: {
                    "multiple_testing": {"n_trials": 1, "trial_sharpe_std": 1.0},
                    "strategies": {"X": {
                        "beats_null": True,
                        "multiple_testing": {"sharpe": 0.5, "n": 1000, "skew": 0.0,
                                             "kurtosis": 3.0,
                                             "deflated_sharpe": 0.99}}}}
                st = e.go_live_status()
                self.assertEqual(st["dsr_trials"], 100)
                self.assertLess(st["best_deflated_sharpe"], 0.99)
                self.assertFalse(st["criteria"]["deflated_sharpe"])
            finally:
                e.close()


class SweepCountingTests(unittest.TestCase):
    def test_counting_scanner_records_ambiguous_stops(self):
        sweep._AMB.update({"stop_exits": 0, "stop_but_target_touched": 0})
        try:
            b = PaperBroker(Settings(fill_mode="taker"), starting_equity=10_000)
            pos = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0,
                         105.0, 1.0, "t")
            bars = [{"time": 1000.0, "high": 106.0, "low": 94.0}]
            with mock.patch.object(sweep, "_orig_scan",
                                   return_value=(100.0, "stop", 100.0, 0.0, 2000.0)):
                sweep._scan_counting(pos, bars, 0.0, None)
            self.assertEqual(sweep._AMB["stop_exits"], 1)
            self.assertEqual(sweep._AMB["stop_but_target_touched"], 1)
        finally:
            sweep._AMB.update({"stop_exits": 0, "stop_but_target_touched": 0})


class FeedResubscribeTests(unittest.TestCase):
    def test_set_symbols_arms_and_replace_emits_unsubscribe_and_subscribe(self):
        with tempfile.TemporaryDirectory() as tmp:
            feed = DeltaFeed(None, settings_for(tmp))
            feed._subscribed = {"public": ["ticker"], "private": []}
            feed.set_symbols(["BTCUSD"])
            self.assertTrue(feed._resub_event.is_set())
            sent: list = []

            class WS:
                def send(self, message):
                    sent.append(json.loads(message))

            feed._subscribe_public(WS(), replace=True)
            self.assertFalse(feed._resub_event.is_set())
            self.assertEqual(sent[0]["type"], "unsubscribe")
            self.assertEqual(sent[1]["type"], "subscribe")
            channels = {c["name"]: c for c in sent[1]["payload"]["channels"]}
            self.assertEqual(channels["trades"]["symbols"], ["BTCUSD"])


if __name__ == "__main__":
    unittest.main()

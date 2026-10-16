import dataclasses
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from lizard.config import load_settings
from lizard.engine import Engine
from lizard.live import LiveBroker
from lizard.store import Store
from lizard.strategies import Signal
from tests.test_live_broker import FakeDesk, mark_live_ready


def engine_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return Engine(dataclasses.replace(s, **kwargs))


class SpreadCalibrationTests(unittest.TestCase):
    def test_book_spread_stats_measures_quoted_spread(self):
        tmp = tempfile.mkdtemp()
        s = Store(os.path.join(tmp, "b.db"))
        s.record_book_snapshots("2024-01-01T00:00:00+00:00", [
            {"symbol": "BTCUSD", "best_bid": 100.0, "best_ask": 100.1,
             "bid_size": 1, "ask_size": 1}])
        stats = s.book_spread_stats()
        self.assertGreater(stats["spread_bps"], 9.0)   # (0.1/100.05)*1e4 ≈ 10 bps
        self.assertEqual(stats["symbols"]["BTCUSD"]["snapshots"], 1)
        s.close()

    def test_calibration_flags_an_optimistic_sim(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, spread_bps=1.0)
        e.store.record_book_snapshots("2024-01-01T00:00:00+00:00", [
            {"symbol": "BTCUSD", "best_bid": 100.0, "best_ask": 100.5,
             "bid_size": 1, "ask_size": 1}])
        cal = e.slippage_calibration()
        self.assertTrue(cal["optimistic"])            # measured ~50bps > configured 1bps
        e.close()


class LabPersistenceTests(unittest.TestCase):
    def test_lab_latest_round_trips(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            self.assertIsNone(e.lab_latest())
            e.store.set_meta("lab_latest", json.dumps({"at": "x", "results": {}}))
            self.assertEqual(e.lab_latest()["at"], "x")
        finally:
            e.close()


class MarkoutTests(unittest.TestCase):
    def test_markout_measures_post_fill_drift(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, exit_resolution="5m")
        try:
            base = 1_700_000_000
            t0 = datetime.fromtimestamp(base, tz=timezone.utc).isoformat()
            e.store.record_book_snapshots(t0, [
                {"symbol": "BTCUSD", "best_bid": 99.0, "best_ask": 101.0,
                 "bid_size": 1, "ask_size": 1}])
            # price drifts down after the quote -> a passive bid fills then is adverse
            bars = [{"time": base + i * 300, "open": 100.0, "high": 100.5, "low": 98.0,
                     "close": 100.0 - i * 0.5, "volume": 1.0} for i in range(8)]
            e.market.candles_since = lambda *a, **k: {"BTCUSD": bars}
            mo = e.markout_evidence(horizons_min=(5,), max_snapshots=100)
            self.assertTrue(mo["ok"])
            self.assertIn("5", mo["horizons"])
            self.assertGreaterEqual(mo["horizons"]["5"]["adverse_selection_bps"], 0.0)
        finally:
            e.close()


class MakerCalibrationTests(unittest.TestCase):
    def test_falls_back_to_configured_without_archive(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            cal = e.maker_calibration()
            self.assertFalse(cal["ok"])
            self.assertEqual(cal["source"], "configured")
            self.assertEqual(cal["fill_prob"], e.s.maker_fill_prob)
        finally:
            e.close()

    def test_uses_measured_fills_when_available(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            e.maker_evidence = lambda *a, **k: {
                "ok": True, "buy_fill_prob": 0.6, "sell_fill_prob": 0.4,
                "run_past_bps": 60.0, "snapshots": 100, "symbols": {}}
            e.markout_evidence = lambda *a, **k: {
                "ok": True, "adverse_selection_bps": 2.0, "horizons": {}}
            cal = e.maker_calibration()
            self.assertTrue(cal["ok"])
            self.assertAlmostEqual(cal["fill_prob"], 0.5)
            self.assertEqual(cal["adverse_selection_bps"], 2.0)
            self.assertEqual(cal["adverse_selection_source"], "markout")
        finally:
            e.close()

    def test_maker_view_is_non_blocking_when_cold(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            import time as _t

            def slow(*a, **k):
                _t.sleep(5)
                return {"ok": True, "calibration": {"ok": True}}
            e.maker_evidence = slow
            e.maker_calibration = slow
            t0 = _t.monotonic()
            out = e.maker_view_cached()
            self.assertLess(_t.monotonic() - t0, 1.0)
            self.assertEqual(out.get("source"), "warming")
        finally:
            e.close()

    def test_run_past_proxy_is_not_used_as_adverse_selection(self):
        # The touch "run past" excursion is not adverse selection; with no
        # markout the calibration must fall back to the configured prior.
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            e.maker_evidence = lambda *a, **k: {
                "ok": True, "buy_fill_prob": 0.6, "sell_fill_prob": 0.4,
                "run_past_bps": 60.0, "snapshots": 100, "symbols": {}}
            e.markout_evidence = lambda *a, **k: {"ok": False, "error": "no candles"}
            cal = e.maker_calibration()
            self.assertEqual(cal["adverse_selection_bps"], e.s.maker_adverse_selection_bps)
            self.assertEqual(cal["adverse_selection_source"], "configured")
        finally:
            e.close()


class EdgeCostGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.e = engine_for(self.tmp, min_sample_size=5, min_edge_cost_mult=1.5)

    def tearDown(self):
        self.e.close()

    def test_thin_sample_is_exempt(self):
        self.e._aggregate_stats = {"S": {"trades": 2, "avg_notional": 100.0,
                                         "gross_before_cost": -5.0, "total_cost": 3.0}}
        self.assertTrue(self.e._edge_covers_cost("S")[0])

    def test_edge_below_cost_multiple_is_rejected(self):
        self.e._aggregate_stats = {"S": {"trades": 10, "avg_notional": 100.0,
                                         "gross_before_cost": 0.1, "total_cost": 20.0}}
        ok, why = self.e._edge_covers_cost("S")
        self.assertFalse(ok)
        self.assertIn("edge", why)

    def test_edge_above_cost_multiple_passes(self):
        self.e._aggregate_stats = {"S": {"trades": 10, "avg_notional": 100.0,
                                         "gross_before_cost": 50.0, "total_cost": 20.0}}
        self.assertTrue(self.e._edge_covers_cost("S")[0])

    def test_open_records_edge_cost_rejection(self):
        self.e._aggregate_stats = {"MomentumRider": {
            "trades": 10, "avg_notional": 100.0, "gross_before_cost": 0.1, "total_cost": 20.0}}
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")
        ok = self.e._open("BTCUSD", "MomentumRider", sig,
                          {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertGreaterEqual(self.e._funnel.get("edge_cost_rejected", 0), 1)

    def test_benched_edge_is_reprobed_after_cooldown(self):
        self.e._aggregate_stats = {"MomentumRider": {
            "trades": 10, "avg_notional": 100.0, "gross_before_cost": 0.1, "total_cost": 20.0}}
        self.assertFalse(self.e._edge_probe_due("MomentumRider"))
        self.e._edge_bench_at["MomentumRider"] = (
            datetime.now(timezone.utc) - timedelta(minutes=self.e.s.edge_rebench_minutes + 1))
        self.assertTrue(self.e._edge_probe_due("MomentumRider"))
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")
        ok = self.e._open("BTCUSD", "MomentumRider", sig,
                          {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertTrue(ok)
        self.assertGreaterEqual(self.e._funnel.get("edge_cost_probe", 0), 1)


class GoLiveGateTests(unittest.TestCase):
    def test_not_ready_without_evidence(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            st = e.go_live_status()
            self.assertFalse(st["ready"])
            self.assertTrue(st["enforced"])
            self.assertIn("active_strategy", st["criteria"])
            self.assertFalse(st["criteria"]["active_strategy"])
        finally:
            e.close()

    def test_ready_when_every_criterion_holds(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp)
        try:
            e.strategy_view = lambda: [{"name": "X", "state": "active", "benched": False}]
            e.store.learning_sample = lambda: {"days": 10}
            e.store.regime_stats = lambda: {("X", "trend"): {"trades": 12},
                                            ("X", "mean_reversion"): {"trades": 12}}
            e.walk_forward_latest = lambda: {"strategies": {"X": {
                "beats_null": True, "multiple_testing": {"deflated_sharpe": 0.99}}}}
            e.store.realized_pnl = lambda *a, **k: 5.0
            self.assertTrue(e.go_live_status()["ready"])
        finally:
            e.close()

    def test_live_gate_reads_paper_evidence_model(self):
        """The gate must not evaluate against `exchange` (empty until a live
        trade closes, which the gate itself blocks) — it reads the paper book."""
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, live_trading=True)
        try:
            seen = {}
            e.strategy_view = lambda **k: (seen.setdefault("view", k.get("execution_model")),
                                           [{"name": "X", "state": "active", "benched": False}])[1]
            e.store.learning_sample = lambda **k: (seen.setdefault("sample", k.get("execution_model")),
                                                   {"days": 10})[1]
            e.store.regime_stats = lambda **k: {("X", "trend"): {"trades": 12},
                                                ("X", "mean_reversion"): {"trades": 12}}
            e.store.realized_pnl = lambda model, **k: (seen.setdefault("pnl", model), 5.0)[1]
            e.walk_forward_latest = lambda: {"strategies": {"X": {
                "beats_null": True, "multiple_testing": {"deflated_sharpe": 0.99}}}}
            st = e.go_live_status()
            paper = e._paper_evidence_model()
            self.assertEqual(st["evidence_model"], paper)
            self.assertEqual(seen.get("sample"), paper)
            self.assertEqual(seen.get("pnl"), paper)
            self.assertTrue(st["criteria"]["paper_pnl_positive"])
            self.assertTrue(st["criteria"]["active_strategy"])
        finally:
            e.close()


class SpreadGateTests(unittest.TestCase):
    def _open(self, e, ticker):
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")
        return e._open("BTCUSD", "MomentumRider", sig, ticker, 1.0, 1.0, regime="trend")

    def test_wide_measured_spread_is_refused(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, max_spread_bps=8.0)
        try:
            e._spread_by_sym = {"BTCUSD": 20.0}
            self.assertFalse(self._open(e, {"best_bid": 99.99, "best_ask": 100.01}))
            self.assertGreaterEqual(e._funnel.get("cost_rejected", 0), 1)
        finally:
            e.close()

    def test_wide_live_quote_is_admitted_until_measured(self):
        # Without a book measurement a symbol is still admitted (it is measured
        # only because it is in the universe), so a transient wide quote does not
        # permanently exclude it.
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, max_spread_bps=8.0)
        try:
            e._spread_by_sym = {}
            self.assertTrue(self._open(e, {"best_bid": 99.95, "best_ask": 100.05}))
        finally:
            e.close()

    def test_narrow_spread_passes(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, max_spread_bps=8.0)
        try:
            e._spread_by_sym = {"BTCUSD": 1.5}
            self.assertTrue(self._open(e, {"best_bid": 99.99, "best_ask": 100.01}))
        finally:
            e.close()


class CanarySizingTests(unittest.TestCase):
    def test_live_max_notional_caps_position_size(self):
        tmp = tempfile.mkdtemp()
        e = engine_for(tmp, live_trading=True, live_max_notional=100.0, live_risk_scale=1.0)
        try:
            e.broker = LiveBroker(FakeDesk(), e.s)
            e.broker.equity = 1_000_000.0
            mark_live_ready(e, "BTCUSD")
            sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")
            ok = e._open("BTCUSD", "MomentumRider", sig,
                         {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
            self.assertTrue(ok)
            self.assertLessEqual(e.broker.positions["BTCUSD"].notional, 100.0 * 1.05)
        finally:
            e.close()


if __name__ == "__main__":
    unittest.main()

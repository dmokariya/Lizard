import dataclasses
import json
import os
import random
import tempfile
import unittest
from datetime import datetime, timezone

from lizard import backtest, funnel, research
from lizard.config import Settings, load_settings
from lizard.engine import Engine
from lizard.paper import Position
from lizard.regime import detect, detect_series
from lizard.risk import drawdown_pause
from lizard.store import Store
from lizard import lifecycle as lc


def settings_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


class BenchTests(unittest.TestCase):
    def test_null_prior_bench_is_populated(self):
        s = Settings()
        for name in ("TrendTrail", "GoldenCross", "ReversionReaper"):
            self.assertIn(name, s.bench_strategies)

    def test_benched_strategy_is_flagged_not_benched_is_not(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp))
        view = {x["name"]: x for x in e.strategy_view()}
        self.assertTrue(view["TrendTrail"]["benched"])
        self.assertFalse(view["MomentumRider"]["benched"])
        self.assertIn("benched", view["TrendTrail"]["reason"])
        e.close()


class ExplorationIsolationTests(unittest.TestCase):
    def test_exploration_excluded_but_randomscout_kept(self):
        tmp = tempfile.mkdtemp()
        s = settings_for(tmp)
        store = Store(s.db_path)
        now = datetime.now(timezone.utc).isoformat()
        store.record_candidates([
            {"at": now, "strategy": "MomentumRider", "symbol": "BTCUSD", "side": "long",
             "kind": "EXPLORATION", "accepted": 1},
            {"at": now, "strategy": "MomentumRider", "symbol": "BTCUSD", "side": "long",
             "kind": "EDGE", "accepted": 1},
            {"at": now, "strategy": "RandomScout", "symbol": "BTCUSD", "side": "long",
             "kind": "EXPLORATION", "accepted": 1},
        ])
        rows = store.candidate_rows(resolved=False, exclude_exploration=True)
        self.assertEqual({(r["strategy"], r["kind"]) for r in rows},
                         {("MomentumRider", "EDGE"), ("RandomScout", "EXPLORATION")})
        store.close()


class ForwardOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.s = settings_for(self.tmp, edge_resolve_horizon_hours=4.0)
        self.engine = Engine(self.s)
        self.at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.base = self.at.timestamp()
        self.row = {"at": self.at.isoformat(), "side": "long", "entry_ref": 100.0,
                    "stop_price": 90.0, "target_price": 110.0, "cost_frac": 0.001}

    def tearDown(self):
        self.engine.close()

    def _bars(self, high, low, close):
        return [{"time": self.base + 900 * (i + 1), "high": high, "low": low,
                 "close": close} for i in range(20)]

    def test_target_hit_first_scores_the_target(self):
        out = self.engine._forward_outcome(self.row, self._bars(111.0, 100.0, 110.0))
        self.assertAlmostEqual(out["hyp_net"], 0.10 - 0.001, places=6)

    def test_stop_hit_first_scores_the_stop(self):
        out = self.engine._forward_outcome(self.row, self._bars(100.0, 89.0, 90.0))
        self.assertAlmostEqual(out["hyp_net"], -0.10 - 0.001, places=6)

    def test_fallback_without_geometry_uses_1h(self):
        out = self.engine._forward_outcome(
            {"at": self.at.isoformat(), "side": "long", "entry_ref": 100.0, "cost_frac": 0.001},
            self._bars(101.0, 99.0, 100.5))
        self.assertAlmostEqual(out["hyp_net"], out["fwd_1h"] - 0.001, places=9)


class RegimeTests(unittest.TestCase):
    def test_confidence_is_not_constant(self):
        s = Settings(trend_ma=20, atr_period=14)
        flat = [{"close": 100.0, "high": 100.5, "low": 99.5} for _ in range(60)]
        extended = [{"close": 100.0 + i * 0.2, "high": 100.5 + i * 0.2,
                     "low": 99.5 + i * 0.2} for i in range(60)]
        flat_conf = detect(flat, s)[1]
        ext_conf = detect(extended, s)[1]
        self.assertNotEqual(flat_conf, ext_conf)
        self.assertGreater(flat_conf, ext_conf)

    def test_detect_series_matches_detect(self):
        s = Settings(trend_ma=20, atr_period=14)
        random.seed(11)
        closes = [100.0]
        for _ in range(200):
            closes.append(max(0.1, closes[-1] + random.uniform(-2, 2.2)))
        bars = [{"close": c, "high": c + 0.5, "low": c - 0.5} for c in closes]
        labels = detect_series(bars, s)
        for i in range(len(bars)):
            self.assertEqual(labels[i] or "neutral", detect(bars[:i + 1], s)[0], i)


class SoftDrawdownTests(unittest.TestCase):
    def test_pause_trips_below_threshold_and_clears_above(self):
        s = Settings(max_drawdown_pct=0.25)
        self.assertTrue(drawdown_pause(7000.0, 10000.0, s)[0])
        self.assertFalse(drawdown_pause(9000.0, 10000.0, s)[0])


class ResetTests(unittest.TestCase):
    def test_full_reset_clears_in_memory_lifetime_funnel(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp))
        e._funnel_lifetime = funnel.empty()
        e._funnel_lifetime["filled"] = 9
        e.store.set_meta("funnel_lifetime", json.dumps({"filled": 9}))
        e.request_reset()
        e.drain_actions()
        self.assertEqual(e._funnel_lifetime["filled"], 0)
        self.assertIsNone(e.store.get_meta("funnel_lifetime"))
        e.close()


class RecoverFlagTests(unittest.TestCase):
    def test_recover_false_does_not_roll_back_intent(self):
        tmp = tempfile.mkdtemp()
        s = settings_for(tmp)
        store = Store(s.db_path)
        store.save_position(Position(
            symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
            entry_price=100.0, stop_price=95.0, target_price=110.0, contract_value=1.0,
            notional=100.0, entry_fee=0.0,
            opened_at=datetime.now(timezone.utc).isoformat(), reason="r",
            client_id="intent-x", state=lc.INTENT, venue="paper"))
        store.close()
        e = Engine(s, recover=False)
        self.assertEqual([r["state"] for r in e.store.load_positions()], [lc.INTENT])
        e.close()
        e2 = Engine(s)
        self.assertEqual(e2.store.load_positions(), [])
        e2.close()


class BreadthRegimeTests(unittest.TestCase):
    def test_breadth_regimes_align_to_reference_and_vote(self):
        s = Settings(trend_ma=20, atr_period=14)
        random.seed(2)

        def mk(drift):
            c = [100.0]
            for _ in range(120):
                c.append(max(0.1, c[-1] * (1 + drift) + random.uniform(-0.2, 0.2)))
            return [{"time": i, "open": x, "high": x + 0.6, "low": x - 0.6,
                     "close": x, "volume": 1.0} for i, x in enumerate(c)]

        bars = {"A": mk(0.02), "B": mk(0.02), "C": mk(0.02)}
        labels = backtest._breadth_regimes(["A", "B", "C"], bars, s, "A")
        self.assertEqual(len(labels), len(bars["A"]))
        self.assertTrue(all(l == "trend" for l in labels[40:]))

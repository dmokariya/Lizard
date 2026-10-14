import json
import os
import tempfile
import unittest

from lizard.paper import Fill, Position
from lizard.store import Store


def fill(strategy="MomentumRider", symbol="BTCUSD", entry=100.0, exit_=101.0,
         qty=1, pnl=1.0, client_id="c1"):
    return Fill(symbol=symbol, strategy=strategy, side="long", qty=qty,
                entry_price=entry, exit_price=exit_, stop_price=99.0,
                target_price=102.0, pnl=pnl, reason="target",
                opened_at="2024-01-01T00:00:00+00:00",
                closed_at="2024-01-01T01:00:00+00:00",
                entry_fee=0.1, exit_fee=0.1, notional=100.0, client_id=client_id)


class LearningVerificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.store = Store(self.path)

    def tearDown(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001 - already closed by a test
            pass

    def test_complete_trade_is_verified_and_counted(self):
        self.store.record_trade(fill())
        stats = self.store.strategy_stats()
        self.assertIn("MomentumRider", stats)
        self.assertEqual(stats["MomentumRider"]["trades"], 1)

    def test_missing_exit_price_is_excluded(self):
        self.store.record_trade(fill(exit_=0.0))
        self.assertEqual(self.store.strategy_stats(), {})
        self.assertEqual(self.store.cost_summary()["trades"], 0)

    def test_mirrored_live_strategy_is_excluded(self):
        self.store.record_trade(fill(strategy="live"))
        self.store.record_trade(fill(strategy="external"))
        self.assertEqual(self.store.strategy_stats(), {})

    def test_learning_only_sees_verified_rows(self):
        self.store.record_trade(fill(client_id="good"))
        self.store.record_trade(fill(exit_=0.0, client_id="bad"))
        self.store.record_trade(fill(strategy="external", client_id="mirror"))
        stats = self.store.strategy_stats()
        self.assertEqual(stats["MomentumRider"]["trades"], 1)
        self.assertEqual(self.store.excursion_summary()["trades"], 1)
        self.assertEqual(self.store.exit_reason_counts().get("target"), 1)

    def test_capture_is_robust_to_tiny_mfe(self):
        tiny = fill(client_id="a")
        tiny.mfe, tiny.pnl = 0.001, -50.0        # ratio would be -50000
        big = fill(client_id="b")
        big.mfe, big.pnl = 100.0, 100.0
        self.store.record_trade(tiny)
        self.store.record_trade(big)
        cap = self.store.strategy_stats()["MomentumRider"]["avg_capture"]
        self.assertLess(abs(cap), 10.0)          # sane aggregate, not -2e12
        self.assertAlmostEqual(cap, (100.0 - 50.0) / 100.001, places=4)

    def test_funding_scale_correction_runs_once(self):
        self.store.record_trade(fill())
        # Simulate a legacy row recorded with 100x-inflated funding.
        self.store.conn.execute("UPDATE trades SET funding = 60.0, pnl = -50.0")
        self.store.conn.execute("DELETE FROM meta WHERE key='funding_scale_fixed'")
        self.store.conn.commit()
        self.store.close()

        reopened = Store(self.path)
        row = reopened.list_trades()[0]
        self.assertAlmostEqual(row["funding"], 0.6)               # 60 -> 0.6
        self.assertAlmostEqual(row["pnl"], -50.0 + 0.99 * 60.0)   # 9.4
        reopened.close()

        again = Store(self.path)
        self.assertAlmostEqual(again.list_trades()[0]["funding"], 0.6)  # not double-corrected
        again.close()

    def test_record_trade_can_delete_position_atomically(self):
        pos = Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                       entry_price=100.0, stop_price=95.0, target_price=110.0,
                       contract_value=1.0, notional=100.0, entry_fee=0.2,
                       opened_at="2024-01-01T00:00:00+00:00", reason="r",
                       client_id="c1")
        self.store.save_position(pos)
        self.store.record_trade(fill(client_id="c1"), delete_position="c1")
        self.assertEqual(self.store.load_positions(), [])       # deleted in same commit
        self.assertEqual(self.store.count_trades(), 1)
        # Without the flag the position row is left untouched.
        self.store.save_position(pos)
        self.store.record_trade(fill(client_id="c1"))
        self.assertEqual(len(self.store.load_positions()), 1)

    def test_pnl_breakdown_ignores_unverified(self):
        self.store.record_trade(fill(client_id="good"))
        self.store.record_trade(fill(exit_=0.0, client_id="bad"))
        self.assertEqual(self.store.pnl_breakdown()["all"]["trades"], 1)


class PnlCashVsLearningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "pnl.db")

    def test_pnl_breakdown_includes_exploration(self):
        # Cash PnL must count exploration fills; the learning sample must not.
        s = Store(self.path)
        expl = fill(client_id="e1")
        expl.kind = "EXPLORATION"
        s.record_trade(expl)
        s.record_trade(fill(client_id="n1"))
        self.assertEqual(s.pnl_breakdown()["all"]["trades"], 2)
        self.assertEqual(s.strategy_stats()["MomentumRider"]["trades"], 1)
        s.close()

    def test_lifetime_reconciles_with_breakdown_all(self):
        s = Store(self.path)
        s.record_trade(fill(client_id="a", pnl=3.0))
        s.record_trade(fill(client_id="b", pnl=-7.0))
        self.assertAlmostEqual(s.realized_pnl(), s.pnl_breakdown()["all"]["net_pnl"])
        self.assertAlmostEqual(s.realized_pnl(), -4.0)
        s.close()

    def test_realized_pnl_is_scoped_to_one_model(self):
        s = Store(self.path, execution_model="taker_sim")
        taker = fill(client_id="t1", pnl=5.0)
        taker.execution_model = "taker_sim"
        maker = fill(client_id="m1", pnl=-3.0)
        maker.execution_model = "maker_sim"
        s.record_trade(taker)
        s.record_trade(maker)
        self.assertAlmostEqual(s.realized_pnl(), 5.0)                  # store's model
        self.assertAlmostEqual(s.realized_pnl("maker_sim"), -3.0)
        self.assertAlmostEqual(s.pnl_breakdown()["all"]["net_pnl"], 5.0)
        s.close()

    def test_realized_cash_summary_reconciles_with_realized_pnl(self):
        s = Store(self.path)
        s.record_trade(fill(client_id="a", pnl=3.0))
        s.record_trade(fill(client_id="b", pnl=-7.0))
        cash = s.realized_cash_summary()
        self.assertEqual(cash["trades"], 2)
        self.assertAlmostEqual(cash["net_pnl"], s.realized_pnl())
        self.assertAlmostEqual(cash["net_pnl"], -4.0)
        s.close()

    def test_evidence_reads_honor_model_override(self):
        # The go-live gate reads the paper model while live is stamped exchange.
        s = Store(self.path, execution_model="exchange")
        taker = fill(client_id="t1", pnl=5.0)
        taker.execution_model = "taker_sim"
        s.record_trade(taker)
        self.assertEqual(s.learning_sample()["trades"], 0)
        self.assertEqual(s.learning_sample("taker_sim")["trades"], 1)
        self.assertEqual(s.strategy_stats(), {})
        self.assertEqual(s.strategy_stats("taker_sim")["MomentumRider"]["trades"], 1)
        s.close()


class AuditRetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "ret.db")

    def test_order_events_are_pruned_to_the_limit(self):
        s = Store(self.path)
        for i in range(5):
            s.log_event(f"c{i}", "OPEN", limit=3)
        ev = s.order_events(limit=100)
        self.assertEqual(len(ev), 3)
        self.assertEqual(ev[0]["client_id"], "c4")  # newest first
        s.close()

    def test_edge_state_history_is_pruned_per_strategy(self):
        s = Store(self.path)
        for i in range(5):
            s.save_edge_state("S", {"state": "learning", "samples": i}, 1.0, limit=3)
        self.assertEqual(len(s.edge_state_history("S", limit=100)), 3)
        s.close()

    def test_legacy_candidate_specs_are_compacted(self):
        s = Store(self.path)
        legacy = json.dumps({
            "version": "execution_v2", "model": "taker_sim", "timeframe": "15m",
            "settings": {"exit_resolution": "5m", "max_holding_hours": 8,
                         "funding_holding_hours": 12, "funding_interval_hours": 8,
                         "trail_trigger_r": 0.0, "trail_distance_r": 0.0,
                         "api_key": "SECRET", "api_secret": "SECRET"}})
        s.record_candidates([{"at": "2024-01-01T00:00:00+00:00", "strategy": "S",
                              "symbol": "BTCUSD", "side": "long", "execution_spec": legacy}])
        s.set_meta("candidate_spec_compacted", "0")
        s._compact_candidate_specs()
        raw = s.conn.execute("SELECT execution_spec FROM candidates").fetchone()["execution_spec"]
        spec = json.loads(raw)
        self.assertNotIn("settings", spec)
        self.assertNotIn("SECRET", raw)
        self.assertEqual(spec["exit_resolution"], "5m")
        self.assertEqual(spec["max_holding_hours"], 8)
        s.close()


class HypothesisRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "h.db")

    def test_register_is_idempotent_and_not_overwritten(self):
        s = Store(self.path)
        s.register_hypothesis("h1", "claim A", "pred A", "test A")
        s.register_hypothesis("h1", "REWORDED", "x", "y")  # must not overwrite
        h = s.hypothesis("h1")
        self.assertEqual(h["statement"], "claim A")
        self.assertEqual(h["status"], "registered")
        s.close()

    def test_record_writes_verdict(self):
        s = Store(self.path)
        s.register_hypothesis("h1", "claim")
        s.record_hypothesis("h1", "supported", verdict="DSR 0.97", detail="d")
        h = s.hypothesis("h1")
        self.assertEqual(h["status"], "supported")
        self.assertEqual(h["verdict"], "DSR 0.97")
        self.assertIsNotNone(h["resolved_at"])
        s.close()

    def test_reset_learning_keeps_hypotheses(self):
        s = Store(self.path)
        s.register_hypothesis("h1", "claim")
        s.reset_learning()
        self.assertEqual(len(s.hypotheses()), 1)
        s.close()

    def test_seed_registers_standing_claims(self):
        from lizard import hypotheses
        s = Store(self.path)
        hypotheses.seed(s)
        names = {h["name"] for h in s.hypotheses()}
        self.assertIn("funding_carry_edge", names)
        self.assertIn("maker_beats_taker", names)
        s.close()


class EvidenceModelPinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "m.db")

    def test_pins_current_model_with_no_drift(self):
        s = Store(self.path, execution_model="taker_sim")
        self.assertEqual(s.learning_model(), "taker_sim")
        self.assertIsNone(s.model_drift())
        s.close()

    def test_detects_a_model_change_as_drift(self):
        Store(self.path, execution_model="taker_sim").close()
        s = Store(self.path, execution_model="maker_sim")
        self.assertEqual(s.learning_model(), "taker_sim")
        self.assertEqual(s.model_drift(), "taker_sim")
        s.close()

    def test_reset_repins_the_current_model(self):
        Store(self.path, execution_model="taker_sim").close()
        s = Store(self.path, execution_model="maker_sim")
        s.reset_learning()
        self.assertEqual(s.learning_model(), "maker_sim")
        self.assertIsNone(s.model_drift())
        s.close()

    def test_same_model_after_restart_is_not_drift(self):
        Store(self.path, execution_model="taker_sim").close()
        s = Store(self.path, execution_model="taker_sim")
        self.assertIsNone(s.model_drift())
        s.close()


if __name__ == "__main__":
    unittest.main()

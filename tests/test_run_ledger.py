import dataclasses
import json
import os
import tempfile
import unittest

from lizard import research
from lizard.config import load_settings
from lizard.engine import Engine
from lizard.paper import Fill
from lizard.store import Store


def fill(strategy="MomentumRider", symbol="BTCUSD", pnl=2.4, gross=3.0,
         notional=1000.0, timeframe="30m", fees=0.2, slippage=0.3,
         spread=0.1, funding=0.0, opened="2026-01-01T00:00:00+00:00",
         closed="2026-01-01T01:00:00+00:00", client_id="c1"):
    return Fill(symbol=symbol, strategy=strategy, side="long", qty=1,
                entry_price=100.0, exit_price=101.0, stop_price=95.0,
                target_price=105.0, pnl=pnl, reason="target",
                opened_at=opened, closed_at=closed, timeframe=timeframe,
                gross_pnl=gross, notional=notional, entry_fee=fees / 2.0,
                exit_fee=fees / 2.0, slippage_cost=slippage, spread_cost=spread,
                funding=funding, client_id=client_id, kind="LEARNING",
                execution_model="paper_sim")


class RunLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "lizard.db"),
                           execution_model="paper_sim")

    def tearDown(self):
        self.store.close()

    def test_ledger_reconciles_and_splits_by_strategy_and_timeframe(self):
        self.store.record_trade(fill(client_id="a"))
        self.store.record_trade(fill(strategy="GoldenCross", timeframe="1h", pnl=-0.95,
                                     gross=-0.5, notional=500.0, fees=0.1,
                                     slippage=0.2, spread=0.1, funding=0.05,
                                     client_id="b"))
        ledger = self.store.run_ledger("2025-12-31T00:00:00+00:00", "paper_sim")
        overall = ledger["overall"]
        self.assertEqual(overall["trades"], 2)
        self.assertAlmostEqual(overall["gross_pnl"], 2.5)
        self.assertAlmostEqual(overall["fees"], 0.3)
        self.assertAlmostEqual(overall["execution_cost"], 0.7)
        self.assertAlmostEqual(overall["funding"], 0.05)
        self.assertAlmostEqual(overall["total_cost"], 1.05)
        self.assertAlmostEqual(overall["net_pnl"], 1.45)
        self.assertAlmostEqual(overall["net_pnl"],
                               overall["gross_pnl"] - overall["total_cost"])
        names = [row["strategy"] for row in ledger["by_strategy"]]
        self.assertEqual(names, ["MomentumRider", "GoldenCross"])
        self.assertAlmostEqual(ledger["by_strategy"][0]["net_pnl"], 2.4)
        self.assertAlmostEqual(ledger["by_timeframe"][0]["net_pnl"], 2.4)

    def test_ledger_excludes_trades_opened_before_the_run(self):
        self.store.record_trade(fill(client_id="old",
                                     opened="2025-01-01T00:00:00+00:00",
                                     closed="2025-01-01T01:00:00+00:00"))
        ledger = self.store.run_ledger("2025-12-31T00:00:00+00:00", "paper_sim")
        self.assertEqual(ledger["overall"]["trades"], 0)
        self.assertEqual(ledger["by_strategy"], [])

    def test_strategy_stats_exposes_fractional_return_expectancy(self):
        self.store.record_trade(fill(client_id="a"))
        stats = self.store.strategy_stats("paper_sim")["MomentumRider"]
        self.assertAlmostEqual(stats["expectancy"], 2.4)
        self.assertAlmostEqual(stats["return_expectancy"], 2.4 / 1000.0)


class RealizedExpectancyUnitTests(unittest.TestCase):
    def setUp(self):
        self.s = dataclasses.replace(
            load_settings(), edge_min_sample=20, edge_min_days=2)

    def rows(self, n=40, mean=0.01):
        return [{"strategy": "MomentumRider", "hyp_net": mean,
                 "active_day": f"2026-01-{i % 4 + 1:02d}",
                 "families": json.dumps(["price"])} for i in range(n)]

    def test_uses_fractional_return_expectancy_over_dollars(self):
        res = research.classify(
            "MomentumRider", self.rows(), {"expectancy": 50.0, "return_expectancy": 0.01,
                                           "avg_notional": 1000.0, "trades": 40}, self.s)
        self.assertEqual(res["realized_expectancy"], 0.01)
        self.assertEqual(res["realized_expectancy_usd"], 50.0)

    def test_falls_back_to_expectancy_when_only_a_fraction_is_supplied(self):
        res = research.classify("MomentumRider", self.rows(), {"expectancy": 0.02}, self.s)
        self.assertEqual(res["realized_expectancy"], 0.02)


class StartRunTests(unittest.TestCase):
    def test_start_run_stamps_a_durable_preregistered_record(self):
        tmp = tempfile.mkdtemp()
        s = dataclasses.replace(load_settings(),
                                db_path=os.path.join(tmp, "lizard.db"),
                                feed_enabled=False, live_trading=False)
        engine = Engine(s)
        try:
            started = engine.start_run(days=10)
            view = engine.run_view()
            self.assertTrue(started["ok"])
            self.assertTrue(view["started"])
            self.assertEqual(view["days"], 10)
            self.assertEqual(view["criteria"]["days"], 10)
            self.assertEqual(view["config"]["fingerprint"], started["fingerprint"])
            self.assertIn("checks", view)
            self.assertFalse(view["complete"])
            self.assertEqual(engine.store.get_meta("run_days"), "10")
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()

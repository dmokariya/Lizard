import dataclasses
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from lizard.config import load_settings
from lizard.engine import Engine
from lizard.live import LiveBroker
from lizard.strategies import Signal
from tests.test_live_broker import FakeDesk, mark_live_ready

BASE = 1_700_000_000.0


def settings_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


class EngineRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = settings_for(self.tmp)

    def test_restart_recovers_position_and_equity_without_duplicating(self):
        e1 = Engine(self.settings)
        pos = e1.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0,
                             110.0, 1.0, "test", half_spread=0.05, client_id="persist-1")
        e1._journal(pos, "opened")
        equity_before = e1.broker.equity
        self.assertGreater(equity_before, 0)
        e1.close()

        e2 = Engine(self.settings)
        self.assertIn("BTCUSD", e2.broker.positions)
        recovered = e2.broker.positions["BTCUSD"]
        self.assertEqual(recovered.client_id, "persist-1")
        self.assertAlmostEqual(e2.broker.equity, equity_before, places=6)
        self.assertEqual(len(e2.store.load_positions()), 1)  # no duplicate row
        e2.close()

    def test_reconcile_closes_once_and_does_not_resurrect(self):
        e = Engine(self.settings)
        pos = e.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0,
                            110.0, 1.0, "test", client_id="close-1")
        base_iso = datetime.fromtimestamp(BASE, tz=timezone.utc).isoformat()
        pos.opened_at = base_iso
        e._journal(pos, "opened")

        bars = [{"time": BASE + 60, "open": 100.0, "high": 111.0, "low": 99.0,
                 "close": 110.5}]
        e.market.candles_since = lambda symbols, res, start, end: {"BTCUSD": bars}

        e.reconcile()
        e.reconcile()  # idempotent: nothing left to close
        self.assertEqual(e.store.count_trades(), 1)
        trades = e.store.list_trades()
        self.assertEqual(trades[0]["strategy"], "MomentumRider")
        self.assertEqual(trades[0]["reason"], "target")
        # The close is stamped at the detected event bar, not processing time.
        self.assertEqual(trades[0]["closed_at"],
                         datetime.fromtimestamp(BASE + 60, tz=timezone.utc).isoformat())
        self.assertNotIn("BTCUSD", e.broker.positions)
        e.close()

    def test_one_symbol_exit_failure_does_not_stop_others(self):
        e = Engine(self.settings)
        for sym in ("AAAUSD", "BBBUSD"):
            pos = e.broker.open(sym, "MomentumRider", "long", 1, 100.0, 95.0,
                                110.0, 1.0, "test", client_id=f"c-{sym}")
            pos.opened_at = datetime.fromtimestamp(BASE, tz=timezone.utc).isoformat()
            e._journal(pos, "opened")
        bars = [{"time": BASE + 60, "open": 100.0, "high": 111.0, "low": 99.0, "close": 110.5}]
        e.market.candles_since = lambda symbols, res, start, end: {s: bars for s in symbols}
        original = e._exit_funding_cost

        def flaky(pos, ts):
            if pos.symbol == "AAAUSD":
                raise RuntimeError("funding series unavailable")
            return original(pos, ts)

        e._exit_funding_cost = flaky
        e.reconcile()
        self.assertNotIn("BBBUSD", e.broker.positions)   # healthy symbol still exits
        self.assertIn("AAAUSD", e.broker.positions)      # failed symbol stays owned
        self.assertIn("AAAUSD", e._exit_status["errors"])
        e.close()

    def test_same_core_entry_path_drives_the_live_adapter(self):
        e = Engine(self.settings)
        desk = FakeDesk()
        e.broker = LiveBroker(desk, self.settings)
        e.broker.equity = 10_000.0
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "momentum")
        ok = e._open("BTCUSD", "MomentumRider", sig, {"best_bid": 99.9, "best_ask": 100.1},
                     1.0, 1.0, regime="trend")
        self.assertTrue(ok)
        self.assertEqual(len(desk.placed), 1)
        self.assertEqual(desk.placed[0]["side"], "buy")
        states = e.store.position_states()
        self.assertEqual(list(states.values()), ["ACKNOWLEDGED"])
        self.assertEqual(e.broker.positions["BTCUSD"].state, "ACKNOWLEDGED")
        e.close()

    def test_paper_lifecycle_is_fully_journaled(self):
        e = Engine(self.settings)
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "momentum")
        e._open("BTCUSD", "MomentumRider", sig, {"best_bid": 99.9, "best_ask": 100.1},
                1.0, 1.0, regime="trend")
        cid = next(iter(e.store.position_states()))
        trail = [ev["state"] for ev in reversed(e.store.order_events(cid))]
        self.assertEqual(trail, ["INTENT", "SUBMITTED", "ACKNOWLEDGED", "FILLED", "OPEN"])
        e.close()

    def test_live_engine_exit_submitted_then_confirmed_once(self):
        e = Engine(settings_for(self.tmp, live_trading=True))
        desk = FakeDesk()
        e.broker = LiveBroker(desk, e.s)
        e.broker.equity = 10_000.0
        mark_live_ready(e, "BTCUSD")
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "momentum")
        e._open("BTCUSD", "MomentumRider", sig, {"best_bid": 99.9, "best_ask": 100.1},
                1.0, 1.0, regime="trend")
        pos = e.broker.positions["BTCUSD"]
        desk.fill(pos.exchange_order_id, price=100.0)
        e._confirm_fills()
        self.assertEqual(pos.state, "OPEN")

        pos.opened_at = datetime.fromtimestamp(BASE, tz=timezone.utc).isoformat()
        e._last_tickers = {"BTCUSD": {"best_bid": 110.9, "best_ask": 111.1}}
        e.market.candles_since = lambda symbols, res, start, end: {
            "BTCUSD": [{"time": BASE + 60, "open": 100.0, "high": 111.0,
                        "low": 99.0, "close": 110.5}]}
        e.reconcile()
        self.assertEqual(pos.state, "EXIT_SUBMITTED")   # submitted, not assumed filled
        self.assertTrue(pos.exit_order_id)

        desk.fill(pos.exit_order_id, price=110.0)
        e._confirm_fills()
        self.assertEqual(pos.state, "CLOSED")
        self.assertEqual(e.store.count_trades(), 1)
        self.assertNotIn("BTCUSD", e.broker.positions)
        e.close()

    def test_live_fill_confirmation_archives_trade_exactly_once(self):
        e = Engine(self.settings)
        desk = FakeDesk()
        e.broker = LiveBroker(desk, self.settings)
        e.broker.equity = 10_000.0
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "momentum")
        e._open("BTCUSD", "MomentumRider", sig, {"best_bid": 99.9, "best_ask": 100.1},
                1.0, 1.0, regime="trend")
        pos = e.broker.positions["BTCUSD"]
        desk.fill(pos.exchange_order_id, price=100.0, commission=0.01)
        e._confirm_fills()
        self.assertEqual(pos.state, "OPEN")
        e.broker.close("BTCUSD", 105.0, "target")
        desk.fill(pos.exit_order_id, price=105.0, commission=0.02)
        e._confirm_fills()
        e._confirm_fills()  # idempotent
        self.assertEqual(e.store.count_trades(), 1)
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(e.store.load_positions(), [])
        e.close()


if __name__ == "__main__":
    unittest.main()

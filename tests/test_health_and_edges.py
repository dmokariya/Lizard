import dataclasses
import os
import tempfile
import unittest
from datetime import datetime, timezone

from lizard import lifecycle as lc
from lizard.config import load_settings
from lizard.engine import Engine
from lizard.live import LiveBroker
from lizard.paper import Position
from lizard.store import Store
from lizard.strategies import Signal
from tests.test_live_broker import FakeDesk


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def engine_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return Engine(dataclasses.replace(s, **kwargs))


def live_pos(client_id="sub-1", state=lc.SUBMITTED, exit_ref=0.0, opened_at="2024-01-01T00:00:00+00:00",
             venue="live"):
    return Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                    entry_price=100.0, stop_price=95.0, target_price=110.0,
                    contract_value=1.0, notional=100.0, entry_fee=0.0,
                    opened_at=opened_at, reason="r", updated_at=opened_at,
                    client_id=client_id, state=state, venue=venue, exit_ref=exit_ref)


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_health_payload_shape(self):
        e = engine_for(self.tmp)
        h = e.health()
        for key in ("venue", "trading", "db", "feed", "delta", "universe",
                    "open_positions", "pending_orders", "unknown_orders",
                    "equity", "peak_equity", "drawdown_headroom", "catastrophic_breach"):
            self.assertIn(key, h)
        self.assertEqual(h["venue"], "PAPER")
        self.assertFalse(h["catastrophic_breach"])
        e.close()

    def test_rebase_risk_baseline_clears_breach(self):
        e = engine_for(self.tmp)
        e._peak_equity = e.broker.equity * 2  # simulated old lifetime high-water mark
        e.store.set_meta(e._peak_key(), str(e._peak_equity))
        before_breach, _ = e._catastrophic_state()
        self.assertTrue(before_breach)
        out = e.rebase_risk_baseline()
        self.assertTrue(out["ok"])
        self.assertAlmostEqual(e._peak_equity, e.broker.equity, places=2)
        self.assertEqual(e.store.get_meta(e._peak_key()), str(round(e.broker.equity, 2)))
        after_breach, _ = e._catastrophic_state()
        self.assertFalse(after_breach)
        e.close()

    def test_maker_evidence_without_archive(self):
        e = engine_for(self.tmp)
        out = e.maker_evidence()
        self.assertFalse(out["ok"])
        e.close()

    def test_snapshot_is_read_only_browser_refresh_safe(self):
        e = engine_for(self.tmp)
        e._open("BTCUSD", "MomentumRider",
                Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m"),
                {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0)
        before = len(e.broker.positions)
        first = e.snapshot()
        second = e.snapshot()
        self.assertEqual(len(e.broker.positions), before)
        self.assertEqual({p["client_id"] for p in first["positions"]},
                         {p["client_id"] for p in second["positions"]})
        self.assertIn("funnel", second)
        self.assertIn("health", second)
        e.close()


class RestartEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = dataclasses.replace(
            load_settings(), db_path=os.path.join(self.tmp, "lizard.db"),
            live_trading=False, feed_enabled=False, starting_equity=10_000.0)

    def test_restart_during_intent_rolls_back_without_ghost(self):
        store = Store(self.settings.db_path)
        store.save_position(live_pos(state=lc.INTENT, client_id="intent-1", venue="paper"))
        store.close()
        e = Engine(self.settings)
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(e.store.load_positions(), [])
        e.close()

    def test_restart_after_submission_before_ack_adopts_exchange_order(self):
        desk = FakeDesk()
        desk.orders["1"] = {"id": "1", "client_order_id": "sub-1", "product_symbol": "BTCUSD",
                            "side": "buy", "size": 1, "state": "open",
                            "average_fill_price": None, "paid_commission": 0.0}
        b = LiveBroker(desk, dataclasses.replace(self.settings, live_trading=True))
        b.positions["BTCUSD"] = live_pos(state=lc.SUBMITTED)
        b.poll_fills()
        self.assertEqual(b.positions["BTCUSD"].state, lc.SUBMITTED)  # unresolved, not guessed
        desk.fill("1", 100.0)
        b.poll_fills()
        self.assertEqual(b.positions["BTCUSD"].state, lc.OPEN)

    def test_submission_within_confirm_timeout_stays_pending(self):
        # Not enough time has passed to ask the exchange whether the order
        # exists: absence here means nothing yet.
        b = LiveBroker(FakeDesk(), dataclasses.replace(
            self.settings, live_trading=True, order_confirm_timeout_seconds=300))
        b.positions["BTCUSD"] = live_pos(state=lc.SUBMITTED, opened_at=_now())
        b.poll_fills()
        self.assertEqual(b.positions["BTCUSD"].state, lc.SUBMITTED)

    def test_aged_submission_proven_absent_is_rejected(self):
        # Delta answered for this exact client id and the order list read also
        # succeeded: "never submitted" is now a fact, not a guess.
        b = LiveBroker(FakeDesk(), dataclasses.replace(
            self.settings, live_trading=True, order_confirm_timeout_seconds=300))
        b.positions["BTCUSD"] = live_pos(state=lc.SUBMITTED)
        b.poll_fills()
        self.assertEqual(b.positions["BTCUSD"].state, lc.REJECTED)

    def test_aged_submission_with_unreadable_exchange_stays_pending(self):
        # No proof either way: the position keeps being owned rather than being
        # discarded as rejected.
        desk = FakeDesk()
        desk.fail_lookup = True
        b = LiveBroker(desk, dataclasses.replace(
            self.settings, live_trading=True, order_confirm_timeout_seconds=300))
        b.positions["BTCUSD"] = live_pos(state=lc.SUBMITTED)
        b.poll_fills()
        self.assertEqual(b.positions["BTCUSD"].state, lc.SUBMITTED)

    def test_unknown_exit_phase_is_not_resurrected(self):
        desk = FakeDesk()
        b = LiveBroker(desk, dataclasses.replace(self.settings, live_trading=True))
        pos = live_pos(state=lc.UNKNOWN, exit_ref=100.0)
        b.positions["BTCUSD"] = pos
        b.poll_fills()
        self.assertEqual(pos.state, lc.UNKNOWN)

    def test_restart_recovery_is_idempotent(self):
        e1 = engine_for(self.tmp)
        e1.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t",
                       client_id="persist-1")
        e1._journal(e1.broker.positions["BTCUSD"], "opened")
        e1.close()
        e2 = Engine(self.settings)
        e2.recover_state()  # explicit second recovery in the same process
        self.assertEqual(len([r for r in e2.store.load_positions()]), 1)
        self.assertEqual(len(e2.broker.positions), 1)
        e2.close()


if __name__ == "__main__":
    unittest.main()

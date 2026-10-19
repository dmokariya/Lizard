"""Offline protection and the operator Flatten & Halt action.

These lock in the safety properties that matter when nobody is watching:
exchange-side stops exist without the process, an exchange stop fill is a
normal recorded exit, and flattening halts while proving what actually landed.
"""
import dataclasses
import os
import tempfile
import unittest

from lizard import lifecycle as lc
from lizard.config import Settings, load_settings
from lizard.engine import Engine
from lizard.live import LiveBroker
from lizard.paper import Position
from tests.test_live_broker import FakeDesk, mark_live_ready
from tests.test_live_safety import boot, live_settings, order, pos


class ExchangeStopTests(unittest.TestCase):
    def setUp(self):
        self.desk = FakeDesk()
        self.broker = LiveBroker(self.desk, Settings(live_trading=True))

    def open_confirmed(self, qty=2):
        p = self.broker.open("BTCUSD", "MomentumRider", "long", qty, 100.0,
                             95.0, 110.0, 1.0, "test")
        self.desk.fill(p.exchange_order_id, price=100.0)
        self.broker.poll_fills()
        self.assertEqual(p.state, lc.OPEN)
        return p

    def test_ensure_protection_places_reduce_only_stop(self):
        p = self.open_confirmed(qty=2)
        self.broker.ensure_protection()
        self.assertIsNotNone(p.stop_order_id)
        body = next(b for b in self.desk.placed if b.get("stop_order_type"))
        self.assertEqual(body["order_type"], "market_order")
        self.assertEqual(body["stop_order_type"], "stop_loss_order")
        self.assertEqual(body["stop_price"], "95.0")
        self.assertEqual(body["side"], "sell")
        self.assertEqual(body["size"], 2)
        self.assertTrue(body["reduce_only"])

    def test_ensure_protection_is_idempotent(self):
        p = self.open_confirmed()
        self.broker.ensure_protection()
        first = p.stop_order_id
        self.broker.ensure_protection()
        self.assertEqual(p.stop_order_id, first)
        self.assertEqual(sum(1 for b in self.desk.placed if b.get("stop_order_type")), 1)

    def test_exchange_stop_fill_is_recorded_as_a_stop_exit(self):
        p = self.open_confirmed(qty=2)
        self.broker.ensure_protection()
        self.desk.fill(p.stop_order_id, price=95.0)
        fills = self.broker.poll_fills()
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].reason, "stop")
        self.assertEqual(p.state, lc.CLOSED)
        self.assertIsNone(p.stop_order_id)
        self.assertAlmostEqual(fills[0].pnl, (95.0 - 100.0) * 2)

    def test_submitting_an_exit_cancels_the_resting_stop(self):
        p = self.open_confirmed()
        self.broker.ensure_protection()
        self.broker.close("BTCUSD", 105.0, "target")
        body = next(b for b in self.desk.placed
                    if b.get("reduce_only") and not b.get("stop_order_type"))
        self.assertTrue(body["cancel_orders_accepted"])
        self.assertIsNone(p.stop_order_id)
        self.assertIsNone(p.stop_client_id)

    def test_stop_survives_restart_and_is_confirmed_from_exchange_fill(self):
        tmp = tempfile.mkdtemp()
        settings = live_settings(tmp)
        desk = FakeDesk()
        p = pos(client_id="stop-1", state=lc.OPEN, qty=1)
        p.stop_order_id = "42"
        p.stop_client_id = "stop-cid"
        p.stop_order_price = 95.0
        p.stop_protected_qty = 1
        order(desk, "42", "stop-cid", side="sell")
        e, _ = boot(settings, seed=[p], desk=desk)
        desk.fill("42", price=95.0)
        e._confirm_fills()
        self.assertEqual(e.store.count_trades(), 1)
        self.assertEqual(e.store.list_trades(1)[0]["reason"], "stop")
        self.assertEqual(e.store.list_trades(1)[0]["client_id"], "stop-1")
        e.close()

    def test_cancelled_stop_is_replaced_on_the_next_pass(self):
        p = self.open_confirmed()
        self.broker.ensure_protection()
        old = p.stop_order_id
        self.desk.orders[old]["state"] = "cancelled"
        self.broker.ensure_protection()  # poll_fills clears it first in the engine
        self.assertEqual(p.stop_order_id, old)  # still journaled until poll runs
        self.broker.poll_fills()
        self.broker.ensure_protection()
        self.assertNotEqual(p.stop_order_id, old)
        self.assertEqual(sum(1 for b in self.desk.placed if b.get("stop_order_type")), 2)


class FlattenAndHaltTests(unittest.TestCase):
    def test_flatten_closes_paper_book_and_halts(self):
        tmp = tempfile.mkdtemp()
        s = dataclasses.replace(load_settings(), db_path=os.path.join(tmp, "lizard.db"),
                                feed_enabled=False)
        e = Engine(s)
        e.trading_enabled = True
        p = Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                     entry_price=100.0, stop_price=95.0, target_price=110.0,
                     contract_value=1.0, notional=100.0, entry_fee=0.0,
                     opened_at="2024-01-01T00:00:00+00:00", reason="r",
                     client_id="flat-1", state=lc.OPEN, venue="paper",
                     execution_model=e.execution_model)
        e.broker.positions["BTCUSD"] = p
        e._last_tickers["BTCUSD"] = {"best_bid": 99.9, "best_ask": 100.1}
        action = {"id": 1, "kind": "flatten", "status": "queued", "params": {},
                  "at": "", "result": None, "error": None}
        e._apply_action(action)
        self.assertEqual(action["status"], "applied")
        self.assertEqual(e.broker.positions, {})
        self.assertFalse(e.trading_enabled)
        self.assertEqual(action["result"]["confirmed"], 1)
        e.close()

    def test_live_flatten_cancels_unfilled_entries_before_closing_positions(self):
        tmp = tempfile.mkdtemp()
        settings = live_settings(tmp)
        e, desk = boot(settings)
        mark_live_ready(e, "BTCUSD")
        pending = pos(client_id="entry-1", state=lc.ACKNOWLEDGED)
        pending.entry_pending = True
        pending.exchange_order_id = "99"
        desk.orders["99"] = {"id": "99", "client_order_id": "entry-1",
                             "product_symbol": "BTCUSD", "side": "buy", "size": 1,
                             "state": "open", "average_fill_price": None,
                             "paid_commission": 0.0}
        e.broker.positions["BTCUSD"] = pending
        result = e._flatten("operator")
        self.assertEqual(result["cancelled_entries"], 1)
        self.assertEqual(pending.state, lc.REJECTED)
        self.assertEqual(len(desk.cancelled), 1)
        e.close()


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_heartbeat_arms_only_for_resting_entries_and_disables_when_idle(self):
        e, desk = boot(live_settings(self.tmp))
        e.desk = desk
        # A partially filled entry is OPEN with entry_pending=True: the filled
        # part has no stop yet, so the deadman must still guard the resting
        # remainder.
        p = pos(client_id="entry-hb", state=lc.OPEN)
        p.entry_pending = True
        e.broker.positions["BTCUSD"] = p
        e._manage_heartbeat()
        body = desk.heartbeats[e.s.heartbeat_id]
        self.assertEqual(body["impact"], "products")
        self.assertEqual(body["product_symbols"], ["BTCUSD"])
        self.assertEqual(body["config"][0]["action"], "cancel_orders")
        self.assertEqual(desk.heartbeat_acks[-1]["ttl"], e.s.heartbeat_ttl_ms)
        self.assertTrue(e._heartbeat_status["armed"])

        p.entry_pending = False
        e._manage_heartbeat()
        self.assertEqual(desk.heartbeat_acks[-1]["ttl"], 0)
        self.assertFalse(e._heartbeat_status["armed"])
        e.close()

    def test_heartbeat_can_be_disabled(self):
        e, desk = boot(live_settings(self.tmp, heartbeat_enabled=False))
        e.desk = desk
        p = pos(client_id="entry-hb2", state=lc.ACKNOWLEDGED)
        p.entry_pending = True
        e.broker.positions["BTCUSD"] = p
        e._manage_heartbeat()
        self.assertFalse(e._heartbeat_status["enabled"])
        self.assertEqual(desk.heartbeats, {})
        e.close()


if __name__ == "__main__":
    unittest.main()

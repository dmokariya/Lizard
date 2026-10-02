import unittest

from lizard import lifecycle as lc
from lizard.config import Settings
from lizard.live import LiveBroker
from lizard.paper import Position


class FakeDesk:
    """Minimal stand-in for DeltaDesk: records orders, serves order/fill reads.
    Nothing is ever filled unless a test explicitly says the exchange did."""

    def __init__(self):
        self.orders = {}
        self.fills = []
        self.placed = []
        self.fail = False
        self.write_then_fail = False
        self._id = 0

    def _record(self, body):
        self._id += 1
        oid = str(self._id)
        self.orders[oid] = {
            "id": oid, "client_order_id": body.get("client_order_id"),
            "product_symbol": body.get("product_symbol"), "side": body.get("side"),
            "size": body.get("size"), "state": "open",
            "average_fill_price": None, "paid_commission": 0.0,
        }
        self.placed.append(body)
        return oid

    def write(self, key, path_params=None, query=None, body=None):
        if key != "place_order":
            raise AssertionError(f"unexpected write: {key}")
        if self.fail:
            raise RuntimeError("exchange unreachable")
        oid = self._record(body)
        if self.write_then_fail:
            # Exchange accepted the order but the response was lost.
            self.write_then_fail = False
            raise RuntimeError("response lost")
        return {"id": oid}

    def read(self, key, path_params=None, query=None):
        if key == "orders":
            return list(self.orders.values())
        if key == "fills":
            return list(self.fills)
        if key == "order_by_client_id":
            cid = (path_params or {}).get("client_oid")
            for o in self.orders.values():
                if o["client_order_id"] == cid:
                    return o
            return {}
        return []

    def fill(self, oid, price, commission=0.0):
        o = self.orders[str(oid)]
        o["state"] = "closed"
        o["average_fill_price"] = price
        o["paid_commission"] = commission


class LiveBrokerTests(unittest.TestCase):
    def setUp(self):
        self.desk = FakeDesk()
        self.s = Settings(live_trading=True)
        self.broker = LiveBroker(self.desk, self.s)

    def open(self):
        return self.broker.open("BTCUSD", "MomentumRider", "long", 2, 100.0, 95.0,
                                110.0, 1.0, "test")

    def test_open_is_acknowledged_not_filled(self):
        pos = self.open()
        self.assertEqual(pos.state, lc.ACKNOWLEDGED)
        self.assertNotEqual(pos.state, lc.OPEN)
        self.assertEqual(pos.venue, "live")
        self.assertTrue(pos.exchange_order_id)

    def test_no_fill_without_exchange_record(self):
        pos = self.open()
        self.assertEqual(self.broker.poll_fills(), [])
        self.assertEqual(pos.state, lc.ACKNOWLEDGED)  # never assumed from LTP

    def test_exchange_fill_advances_to_open(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, price=100.5, commission=0.02)
        self.assertEqual(self.broker.poll_fills(), [])
        self.assertEqual(pos.state, lc.OPEN)
        self.assertAlmostEqual(pos.entry_price, 100.5)
        self.assertAlmostEqual(pos.entry_fee, 0.02)

    def test_exit_is_async_then_confirmed(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, price=100.0, commission=0.01)
        self.broker.poll_fills()
        result = self.broker.close("BTCUSD", 105.0, "target")
        self.assertIsNone(result)  # async: not filled on submit
        self.assertEqual(pos.state, lc.EXIT_SUBMITTED)
        self.desk.fill(pos.exit_order_id, price=105.0, commission=0.02)
        fills = self.broker.poll_fills()
        self.assertEqual(len(fills), 1)
        self.assertEqual(pos.state, lc.CLOSED)
        self.assertAlmostEqual(fills[0].pnl, 2 * (105.0 - 100.0) - 0.01 - 0.02)

    def test_exit_funding_from_engine_is_included_in_pnl(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, price=100.0)
        self.broker.poll_fills()
        self.broker.close("BTCUSD", 105.0, "target", funding_cost=3.0)
        self.desk.fill(pos.exit_order_id, price=105.0)
        fills = self.broker.poll_fills()
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0].funding, 3.0)
        self.assertAlmostEqual(fills[0].pnl, 2 * (105.0 - 100.0) - 3.0)

    def test_rejection_is_explicit(self):
        self.desk.fail = True
        pos = self.open()
        self.assertEqual(pos.state, lc.REJECTED)

    def test_exit_only_for_live_positions(self):
        pos = self.open()
        self.assertIsNone(self.broker.close("BTCUSD", 105.0, "target"))  # still ACKNOWLEDGED

    def intent(self, client_id="crash-1"):
        return Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                        entry_price=100.0, stop_price=95.0, target_price=110.0,
                        contract_value=1.0, notional=100.0, entry_fee=0.0,
                        opened_at="2024-01-01T00:00:00+00:00", reason="r",
                        client_id=client_id, state=lc.INTENT, venue="live")

    def test_journaled_intent_without_order_is_rolled_back(self):
        pos = self.intent()
        self.broker.positions["BTCUSD"] = pos
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.REJECTED)

    def test_journaled_intent_with_landed_order_is_adopted(self):
        pos = self.intent()
        self.broker.positions["BTCUSD"] = pos
        self.desk.orders["1"] = {"id": "1", "client_order_id": "crash-1",
                                 "product_symbol": "BTCUSD", "side": "buy", "size": 1,
                                 "state": "open", "average_fill_price": None,
                                 "paid_commission": 0.0}
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.INTENT)  # still pending, not lost
        self.desk.fill("1", 100.0)
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.OPEN)

    def test_lost_exit_response_is_adopted_not_duplicated(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, 100.0)
        self.broker.poll_fills()
        self.desk.write_then_fail = True
        self.broker.close("BTCUSD", 105.0, "target")
        self.assertEqual(pos.state, lc.OPEN)  # retryable, not lost
        # Next pass: the same exit client id is found on the exchange; no resubmit.
        self.broker.close("BTCUSD", 105.0, "target")
        self.assertEqual(pos.state, lc.EXIT_SUBMITTED)
        self.assertEqual(sum(1 for b in self.desk.placed if b.get("reduce_only")), 1)
        self.desk.fill(pos.exit_order_id, 105.0)
        fills = self.broker.poll_fills()
        self.assertEqual(len(fills), 1)

    def test_sync_account_flags_missing_position_unknown(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, price=100.0)
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.OPEN)
        self.broker.sync_account(5_000.0, [])  # exchange no longer holds it
        self.assertEqual(pos.state, lc.UNKNOWN)
        self.assertEqual(self.broker.equity, 5_000.0)


if __name__ == "__main__":
    unittest.main()

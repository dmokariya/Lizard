import dataclasses
import unittest
from datetime import datetime, timezone

from lizard import lifecycle as lc
from lizard.config import Settings
from lizard.delta_client import DeltaError
from lizard.live import LiveBroker
from lizard.paper import Position


def mark_live_ready(engine, symbol: str | None = None, bid: float = 99.9,
                    ask: float = 100.1):
    """Satisfy every live preflight check so a test exercises the code path it
    is actually about: credentials, a healthy Delta account read, a completed
    reconcile, a finite book and usable market data for the symbol."""
    engine.s = dataclasses.replace(engine.s, api_key="test-key", api_secret="test-secret")
    if hasattr(engine, "broker") and hasattr(engine.broker, "s"):
        engine.broker.s = engine.s
    engine.trading_enabled = True
    now = datetime.now(timezone.utc)
    engine.last_pass_at = now
    engine._reconcile_status = {
        "enabled": True, "ok": True, "at": now.isoformat(), "error": None,
        "drift": 0.0, "conflicts": 0, "unknown": 0, "balance": 10_000.0,
        "positions": 0, "external": 0, "paper_balance": 10_000.0,
    }
    engine.desk._cache = {"at": now.isoformat(), "sections": {
        "wallet_balances": {"ok": True, "error": None, "data": []},
        "positions": {"ok": True, "error": None, "data": []},
    }}
    if getattr(engine.broker, "conflicts", None) is not None:
        engine.broker.conflicts = {}
    if symbol:
        engine._last_tickers[symbol] = {"best_bid": bid, "best_ask": ask}
        engine._quote_at[symbol] = now
    return engine


class FakeDesk:
    """Minimal stand-in for DeltaDesk: records orders, serves order/fill reads.
    Nothing is ever filled unless a test explicitly says the exchange did."""

    def __init__(self):
        self.orders = {}
        self.fills = []
        self.placed = []
        self.cancelled = []
        self.edits = []
        self.heartbeats = {}
        self.heartbeat_acks = []
        self.fail = False
        self.fail_reject = False
        self.write_then_fail = False
        self.record_on_fail = True
        self.fail_lookup = False
        self._id = 0

    def _record(self, body):
        self._id += 1
        oid = str(self._id)
        self.orders[oid] = {
            "id": oid, "client_order_id": body.get("client_order_id"),
            "product_symbol": body.get("product_symbol"), "side": body.get("side"),
            "size": body.get("size"), "state": "open",
            "order_type": body.get("order_type"),
            "stop_order_type": body.get("stop_order_type"),
            "stop_price": body.get("stop_price"),
            "reduce_only": body.get("reduce_only"),
            "average_fill_price": None, "paid_commission": 0.0,
        }
        self.placed.append(body)
        return oid

    def write(self, key, path_params=None, query=None, body=None):
        if key == "cancel_order":
            body = body or {}
            target = None
            for o in self.orders.values():
                if str(o.get("id")) == str(body.get("id")) or (
                        body.get("client_order_id")
                        and o.get("client_order_id") == body["client_order_id"]):
                    target = o
                    break
            if target is None:
                raise DeltaError("order not found", 404, "order_not_found")
            target["state"] = "cancelled"
            self.cancelled.append(body)
            return {"id": target["id"]}
        if key == "edit_order":
            body = body or {}
            o = self.orders.get(str(body.get("id")))
            if o is None:
                raise DeltaError("order not found", 404, "order_not_found")
            if body.get("stop_price") is not None:
                o["stop_price"] = body["stop_price"]
            if body.get("size") is not None:
                o["size"] = body["size"]
            self.edits.append(body)
            return {"id": o["id"]}
        if key == "heartbeat_create":
            body = body or {}
            self.heartbeats[body.get("heartbeat_id")] = body
            return {"heartbeat_id": body.get("heartbeat_id")}
        if key == "heartbeat_ack":
            self.heartbeat_acks.append(body or {})
            return {"heartbeat_timestamp": "9999999999999", "process_enabled": True}
        if key != "place_order":
            raise AssertionError(f"unexpected write: {key}")
        if self.fail_reject:
            raise DeltaError("size must be positive", 400, "invalid_size")
        if self.fail:
            raise RuntimeError("exchange unreachable")
        if self.write_then_fail and not self.record_on_fail:
            # The request never reached Delta: nothing was recorded.
            self.write_then_fail = False
            self.placed.append(body)
            raise RuntimeError("response lost")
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
            if self.fail_lookup:
                raise RuntimeError("order lookup unreachable")
            cid = (path_params or {}).get("client_oid")
            for o in self.orders.values():
                if o["client_order_id"] == cid:
                    return o
            return {}
        return []

    def fill(self, oid, price, commission=0.0, size=None):
        o = self.orders[str(oid)]
        o["state"] = "closed"
        o["average_fill_price"] = price
        o["paid_commission"] = commission
        if size is not None:
            o["filled_size"] = size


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

    def test_unreachable_exchange_is_uncertain_not_rejected(self):
        # A lost connection may have left the order on Delta: the position must
        # keep being owned so it can be reconciled by client id.
        self.desk.fail = True
        pos = self.open()
        self.assertEqual(pos.state, lc.UNKNOWN)
        self.assertIsNotNone(pos.client_id)

    def test_proven_rejection_is_rejected(self):
        self.desk.fail_reject = True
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
        # Whether the reduce-only exit landed is unknown: no blind retry.
        self.assertEqual(pos.state, lc.UNKNOWN)
        self.assertEqual(sum(1 for b in self.desk.placed if b.get("reduce_only")), 1)
        # Next pass finds the same exit client id on the exchange and adopts it.
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.EXIT_SUBMITTED)
        self.assertEqual(sum(1 for b in self.desk.placed if b.get("reduce_only")), 1)
        self.desk.fill(pos.exit_order_id, 105.0)
        fills = self.broker.poll_fills()
        self.assertEqual(len(fills), 1)

    def test_lost_exit_response_that_never_landed_resumes_exit(self):
        pos = self.open()
        self.desk.fill(pos.exchange_order_id, 100.0)
        self.broker.poll_fills()
        self.desk.write_then_fail = True
        self.desk.record_on_fail = False
        self.broker.close("BTCUSD", 105.0, "target")
        self.assertEqual(pos.state, lc.UNKNOWN)
        # The exchange proves no exit exists for the id we own: resume rather
        # than leaving the position unresolved forever.
        self.broker.poll_fills()
        self.assertEqual(pos.state, lc.OPEN)
        self.assertIsNone(pos.exit_client_id)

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

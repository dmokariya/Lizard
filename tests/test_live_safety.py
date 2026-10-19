"""Live-safety audit tests: submission ambiguity, reconciliation provenance,
fail-closed preflight, partial fills, non-finite risk inputs and the restart
matrix. Paper behaviour is unchanged; these lock in what happens when the
exchange and the journal disagree."""
import dataclasses
import os
import tempfile
import unittest
from datetime import timedelta

from lizard import lifecycle as lc
from lizard.config import load_settings
from lizard.delta_client import DeltaError
from lizard.engine import Engine
from lizard.live import LiveBroker, submission_outcome
from lizard.paper import Position
from lizard.reconcile import parse_positions, total_balance
from lizard.risk import drawdown_breach, pretrade_check, size_contracts
from lizard.strategies import Signal
from tests.test_live_broker import FakeDesk, mark_live_ready


def live_settings(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=True,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


def broker_for():
    return LiveBroker(FakeDesk(), load_settings())


def pos(client_id="p1", state=lc.OPEN, qty=1, side="long", entry=100.0,
        exit_ref=0.0, exit_client_id=None, exchange_order_id=None,
        execution_model="exchange"):
    return Position(symbol="BTCUSD", strategy="MomentumRider", side=side, qty=qty,
                    entry_price=entry, stop_price=95.0, target_price=110.0,
                    contract_value=1.0, notional=entry * qty, entry_fee=0.0,
                    opened_at="2024-01-01T00:00:00+00:00", reason="r",
                    updated_at="2024-01-01T00:00:00+00:00", client_id=client_id,
                    state=state, venue="live", exit_ref=exit_ref,
                    exit_client_id=exit_client_id, exchange_order_id=exchange_order_id,
                    execution_model=execution_model,
                    original_qty=qty, requested_qty=qty, filled_qty=qty,
                    original_notional=entry * qty)


def order(desk, oid, cid, state="open", price=None, size=None, side="buy"):
    desk.orders[str(oid)] = {
        "id": str(oid), "client_order_id": cid, "product_symbol": "BTCUSD",
        "side": side, "size": size or 1, "state": state,
        "average_fill_price": price, "paid_commission": 0.0,
    }


def boot(settings, seed=(), desk=None):
    """Start an engine the way a restart does: build it, attach the fake
    exchange, seed the durable journal, then recover."""
    engine = Engine(settings)
    fake = desk if desk is not None else FakeDesk()
    engine.broker = LiveBroker(fake, engine.s)
    for p in seed:
        engine.store.save_position(p)
    engine.recover_state()
    engine.broker.equity = 10_000.0
    return engine, fake


# ---------------------------------------------------------------- section 1

class SubmissionOutcomeTests(unittest.TestCase):
    def test_proven_refusals_are_rejected(self):
        self.assertEqual(submission_outcome(DeltaError("bad size", 400, "invalid_size")),
                         "rejected")
        self.assertEqual(submission_outcome(DeltaError("not signed", code="not_signed")),
                         "rejected")
        self.assertEqual(submission_outcome(DeltaError("disabled", code="live_trading_disabled")),
                         "rejected")
        self.assertEqual(submission_outcome(DeltaError("unauthorized", 401)), "rejected")

    def test_ambiguous_failures_are_uncertain(self):
        for exc in (RuntimeError("network down"),
                    DeltaError("server error", 500),
                    DeltaError("rate limited", 429),
                    DeltaError("timeout", 408),
                    DeltaError("network", 0, "network_error"),
                    DeltaError("malformed", 200, "malformed_response"),
                    DeltaError("success false", 200)):
            self.assertEqual(submission_outcome(exc), "uncertain", msg=repr(exc))


class AmbiguousEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = live_settings(self.tmp)
        self.sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")

    def test_uncertain_entry_is_kept_not_deleted(self):
        e, desk = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        desk.fail = True  # connection lost: the order may still be on Delta
        ok = e._open("BTCUSD", "MomentumRider", self.sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertIn("BTCUSD", e.broker.positions)
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.UNKNOWN)
        rows = e.store.load_positions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], lc.UNKNOWN)
        self.assertGreaterEqual(e._funnel.get("submission_uncertain", 0), 1)
        e.close()

    def test_proven_rejection_is_rolled_back(self):
        e, desk = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        desk.fail_reject = True
        ok = e._open("BTCUSD", "MomentumRider", self.sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(e.store.load_positions(), [])
        e.close()

    def test_rejected_position_is_not_resubmitted_automatically(self):
        # An UNKNOWN entry whose order Delta proves absent becomes REJECTED and
        # is reaped; it is never retried as a new order.
        e, desk = boot(self.settings, seed=[pos(state=lc.UNKNOWN, exit_ref=0.0)])
        mark_live_ready(e, "BTCUSD")
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.REJECTED)
        e._reap_rejected()
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(desk.placed, [])
        e.close()


# ---------------------------------------------------------------- section 3

class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = live_settings(self.tmp)
        self.sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")

    def test_not_applicable_in_paper(self):
        e = Engine(dataclasses.replace(self.settings, live_trading=False))
        pre = e.live_preflight()
        self.assertFalse(pre["applicable"])
        e.close()

    def test_unconfigured_live_is_not_ready_and_blocks_open(self):
        e, _ = boot(self.settings)
        pre = e.live_preflight()
        self.assertTrue(pre["applicable"])
        self.assertFalse(pre["ready"])
        self.assertTrue(pre["reasons"])
        ok = e._open("BTCUSD", "MomentumRider", self.sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertIn("preflight_rejected", e.store.rejection_counts())
        e.close()

    def test_ready_live_allows_open(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        self.assertTrue(e.live_preflight("BTCUSD").get("ready"))
        ok = e._open("BTCUSD", "MomentumRider", self.sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertTrue(ok)
        e.close()

    def test_unknown_position_blocks(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e.broker.positions["ETHUSD"] = pos(client_id="u1", state=lc.UNKNOWN)
        pre = e.live_preflight("BTCUSD")
        self.assertFalse(pre["ready"])
        self.assertTrue(any("UNKNOWN" in r for r in pre["reasons"]))
        e.close()

    def test_conflict_blocks(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e.broker.conflicts = {"ETHUSD": "exchange holds short but Lizard owns long"}
        pre = e.live_preflight("BTCUSD")
        self.assertFalse(pre["ready"])
        self.assertTrue(any("conflict" in r for r in pre["reasons"]))
        e.close()

    def test_catastrophic_breach_blocks(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e._peak_equity = e.broker.equity * 4
        self.assertFalse(e.live_preflight("BTCUSD")["ready"])
        e.close()

    def test_stale_market_data_blocks(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e.last_pass_at = e.last_pass_at - timedelta(hours=1)
        pre = e.live_preflight("BTCUSD")
        self.assertFalse(pre["ready"])
        self.assertTrue(any("stale" in r for r in pre["reasons"]))
        e.close()

    def test_missing_ticker_blocks_symbol(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e._last_tickers.pop("BTCUSD", None)
        self.assertFalse(e.live_preflight("BTCUSD")["ready"])
        e.close()

    def test_external_exposure_blocks_symbol(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e.broker.external = [{"symbol": "BTCUSD", "side": "long", "size": 1,
                              "entry_price": 100.0}]
        self.assertFalse(e.live_preflight("BTCUSD")["ready"])
        e.close()

    def test_non_finite_equity_blocks(self):
        e, _ = boot(self.settings)
        mark_live_ready(e, "BTCUSD")
        e.broker.equity = float("nan")
        self.assertFalse(e.live_preflight("BTCUSD")["ready"])
        e.close()


# ---------------------------------------------------------------- section 2

class SyncAccountProvenanceTests(unittest.TestCase):
    def _lp(self, side="long", size=1, entry=100.0):
        return {"symbol": "BTCUSD", "side": side, "size": size, "entry_price": entry,
                "unrealised_pnl": 0.0}

    def test_side_mismatch_is_a_conflict_not_an_overwrite(self):
        b = broker_for()
        p = pos(qty=1, side="long")
        b.positions["BTCUSD"] = p
        b.sync_account(10_000.0, [self._lp(side="short", size=1)])
        self.assertEqual(p.state, lc.UNKNOWN)
        self.assertEqual(p.qty, 1)
        self.assertIn("BTCUSD", b.conflicts)

    def test_larger_exchange_size_is_a_conflict(self):
        b = broker_for()
        b.positions["BTCUSD"] = pos(qty=1)
        b.sync_account(10_000.0, [self._lp(size=3)])
        self.assertEqual(b.positions["BTCUSD"].state, lc.UNKNOWN)
        self.assertIn("BTCUSD", b.conflicts)

    def test_smaller_exchange_size_is_a_conflict_not_silently_adopted(self):
        # Shrinking ownership on a reconcile read would hide a missing exit fill;
        # the position is parked UNKNOWN until confirmed fills reconcile it.
        b = broker_for()
        p = pos(qty=2)
        b.positions["BTCUSD"] = p
        b.sync_account(10_000.0, [self._lp(size=1)])
        self.assertEqual(p.state, lc.UNKNOWN)
        self.assertIn("BTCUSD", b.conflicts)

    def test_entry_price_drift_is_a_conflict(self):
        b = broker_for()
        b.positions["BTCUSD"] = pos(qty=1, entry=100.0)
        b.sync_account(10_000.0, [self._lp(size=1, entry=200.0)])
        self.assertEqual(b.positions["BTCUSD"].state, lc.UNKNOWN)
        self.assertIn("BTCUSD", b.conflicts)

    def test_unowned_position_is_external_never_managed(self):
        b = broker_for()
        b.sync_account(10_000.0, [self._lp(size=1)])
        self.assertEqual(b.positions, {})
        self.assertEqual(len(b.external), 1)
        self.assertIn("BTCUSD", b.exposed_symbols())

    def test_non_finite_balance_is_ignored(self):
        b = broker_for()
        b.equity = 5_000.0
        b.sync_account(float("nan"), [])
        self.assertEqual(b.equity, 5_000.0)


# ---------------------------------------------------------------- section 6

class PartialExitTests(unittest.TestCase):
    def _open_confirmed(self, broker, desk, qty=2, price=100.0):
        p = broker.open("BTCUSD", "MomentumRider", "long", qty, price, 95.0, 110.0,
                        1.0, "test")
        desk.fill(p.exchange_order_id, price=price)
        broker.poll_fills()
        self.assertEqual(p.state, lc.OPEN)
        return p

    def test_partial_exit_reduces_size_and_stays_open(self):
        desk = FakeDesk()
        b = LiveBroker(desk, load_settings())
        p = self._open_confirmed(b, desk, qty=2)
        b.close("BTCUSD", 105.0, "target")
        desk.fill(p.exit_order_id, price=105.0, size=1)
        confirmed = b.poll_fills()
        self.assertEqual(confirmed, [])                 # not a full close
        self.assertEqual(p.state, lc.OPEN)
        self.assertEqual(p.qty, 1)
        self.assertAlmostEqual(p.partial_exit_pnl, 5.0)
        self.assertIsNone(p.exit_client_id)             # exit retried fresh

    def test_partial_then_final_records_one_trade_with_both_legs(self):
        desk = FakeDesk()
        b = LiveBroker(desk, load_settings())
        p = self._open_confirmed(b, desk, qty=2)
        b.close("BTCUSD", 105.0, "target")
        desk.fill(p.exit_order_id, price=105.0, size=1)
        b.poll_fills()
        b.close("BTCUSD", 106.0, "target")
        desk.fill(p.exit_order_id, price=106.0)
        fills = b.poll_fills()
        self.assertEqual(len(fills), 1)
        self.assertEqual(p.state, lc.CLOSED)
        # (105-100)*1 + (106-100)*1 = 11
        self.assertAlmostEqual(fills[0].pnl, 11.0)
        self.assertAlmostEqual(fills[0].gross_pnl, 11.0)

    def test_dead_exit_order_returns_to_open_for_a_fresh_retry(self):
        # A refused exit is still held; it must not be parked UNKNOWN forever
        # (that left the position without a stop and blocked new entries).
        desk = FakeDesk()
        b = LiveBroker(desk, load_settings())
        p = self._open_confirmed(b, desk, qty=1)
        b.close("BTCUSD", 105.0, "target")
        desk.orders[str(p.exit_order_id)]["state"] = "rejected"
        self.assertEqual(b.poll_fills(), [])
        self.assertEqual(p.state, lc.OPEN)
        self.assertIsNone(p.exit_client_id)
        self.assertIsNone(p.exit_order_id)

    def test_cancelled_exit_with_a_price_is_not_a_false_close(self):
        # A cancelled exit that still carries a fill price must never be read as
        # a confirmed close without a confirmable filled quantity.
        desk = FakeDesk()
        b = LiveBroker(desk, load_settings())
        p = self._open_confirmed(b, desk, qty=1)
        b.close("BTCUSD", 105.0, "target")
        order = desk.orders[str(p.exit_order_id)]
        order["state"] = "cancelled"
        order["average_fill_price"] = 105.0
        self.assertEqual(b.poll_fills(), [])
        self.assertEqual(p.state, lc.OPEN)
        self.assertIsNone(p.exit_client_id)


# ---------------------------------------------------------------- section 7

class BrokerTruthTests(unittest.TestCase):
    def test_ltp_never_manufactures_a_fill(self):
        desk = FakeDesk()
        b = LiveBroker(desk, load_settings())
        p = b.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0, 1.0, "t")
        p.entry_ref = 130.0  # a huge mark would "profit" if LTP were trusted
        self.assertEqual(b.poll_fills(), [])
        self.assertEqual(p.state, lc.ACKNOWLEDGED)


# ---------------------------------------------------------------- section 8

class NonFiniteRiskTests(unittest.TestCase):
    def setUp(self):
        self.s = load_settings()

    def test_size_contracts_rejects_non_finite(self):
        self.assertEqual(size_contracts(float("nan"), 100.0, 95.0, 1.0, 0.01, self.s), 0)
        self.assertEqual(size_contracts(10_000.0, float("inf"), 95.0, 1.0, 0.01, self.s), 0)

    def test_pretrade_check_rejects_non_finite_equity(self):
        ok, why = pretrade_check("BTCUSD", "long", 1, 100.0, 95.0, 1.0, {},
                                 float("nan"), self.s)
        self.assertFalse(ok)
        self.assertIn("non-finite", why)

    def test_pretrade_check_rejects_non_finite_book(self):
        book = {"BTCUSD": pos(qty=1)}
        book["BTCUSD"].notional = float("nan")
        ok, why = pretrade_check("ETHUSD", "long", 1, 100.0, 95.0, 1.0, book,
                                 10_000.0, self.s)
        self.assertFalse(ok)
        self.assertIn("non-finite", why)

    def test_drawdown_breach_fails_closed_on_nan(self):
        self.assertTrue(drawdown_breach(float("nan"), 10_000.0, 10_000.0, self.s)[0])
        self.assertTrue(drawdown_breach(10_000.0, float("nan"), 10_000.0, self.s)[0])
        self.assertTrue(drawdown_breach(10_000.0, 10_000.0, float("nan"), self.s)[0])

    def test_reconcile_drops_non_finite_values(self):
        self.assertIsNone(total_balance([{"asset_symbol": "USDT", "balance": "NaN"}]))
        self.assertEqual(parse_positions([{"product_symbol": "BTCUSD", "size": "NaN"}]), [])


# ------------------------------------------------------- sections 9 & 10

class ExternalExposureTests(unittest.TestCase):
    def test_external_position_blocks_new_entry_on_that_symbol(self):
        tmp = tempfile.mkdtemp()
        settings = live_settings(tmp)
        e, _ = boot(settings)
        mark_live_ready(e, "BTCUSD")
        e.broker.external = [{"symbol": "BTCUSD", "side": "long", "size": 2,
                              "entry_price": 100.0}]
        self.assertFalse(e.live_preflight("BTCUSD")["ready"])
        sig = Signal("MomentumRider", "BTCUSD", "long", 100.0, 95.0, 110.0, "m")
        ok = e._open("BTCUSD", "MomentumRider", sig,
                     {"best_bid": 99.9, "best_ask": 100.1}, 1.0, 1.0, regime="trend")
        self.assertFalse(ok)
        self.assertNotIn("BTCUSD", e.broker.positions)
        e.close()


class RestartMatrixTests(unittest.TestCase):
    """A–J: every crash point between a decision and its confirmation."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = live_settings(self.tmp)

    def test_A_acknowledged_entry_recovered_and_confirmed(self):
        desk = FakeDesk()
        order(desk, "1", "cid-a")
        e, _ = boot(self.settings,
                    seed=[pos(client_id="cid-a", state=lc.ACKNOWLEDGED,
                              exchange_order_id="1")],
                    desk=desk)
        self.assertIn("BTCUSD", e.broker.positions)
        desk.fill("1", price=100.5)
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.OPEN)
        self.assertEqual(desk.placed, [])  # adopted, never re-placed
        e.close()

    def test_B_intent_without_order_is_reaped(self):
        e, desk = boot(self.settings, seed=[pos(client_id="cid-b", state=lc.INTENT)])
        e._confirm_fills()
        e._reap_rejected()
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(e.store.load_positions(), [])
        self.assertEqual(desk.placed, [])
        e.close()

    def test_C_intent_with_landed_order_is_adopted(self):
        desk = FakeDesk()
        order(desk, "2", "cid-c")
        e, _ = boot(self.settings,
                    seed=[pos(client_id="cid-c", state=lc.INTENT, exchange_order_id="2")],
                    desk=desk)
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.INTENT)  # still pending
        desk.fill("2", price=100.0)
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.OPEN)
        self.assertEqual(desk.placed, [])
        e.close()

    def test_D_ambiguous_entry_landed_is_adopted(self):
        desk = FakeDesk()
        order(desk, "3", "cid-d")
        desk.fill("3", price=100.0)
        e, _ = boot(self.settings,
                    seed=[pos(client_id="cid-d", state=lc.UNKNOWN, exit_ref=0.0,
                              exchange_order_id="3")],
                    desk=desk)
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.OPEN)
        self.assertEqual(desk.placed, [])
        e.close()

    def test_E_ambiguous_entry_never_landed_is_reaped(self):
        e, desk = boot(self.settings,
                       seed=[pos(client_id="cid-e", state=lc.UNKNOWN, exit_ref=0.0)])
        e._confirm_fills()
        e._reap_rejected()
        self.assertNotIn("BTCUSD", e.broker.positions)
        self.assertEqual(desk.placed, [])
        e.close()

    def test_F_ambiguous_exit_landed_is_adopted_once(self):
        desk = FakeDesk()
        order(desk, "4", "cid-f-exit", side="sell")
        e, _ = boot(self.settings,
                    seed=[pos(client_id="cid-f", state=lc.UNKNOWN, exit_ref=105.0,
                              exit_client_id="cid-f-exit")],
                    desk=desk)
        p = e.broker.positions["BTCUSD"]
        e._confirm_fills()
        self.assertEqual(p.state, lc.EXIT_SUBMITTED)
        desk.fill("4", price=105.0)
        e._confirm_fills()
        self.assertEqual(p.state, lc.CLOSED)
        self.assertEqual(e.store.count_trades(), 1)
        e.close()

    def test_G_ambiguous_exit_never_landed_resumes(self):
        e, desk = boot(self.settings,
                       seed=[pos(client_id="cid-g", state=lc.UNKNOWN, exit_ref=105.0,
                                 exit_client_id="cid-g-exit")])
        e._confirm_fills()
        self.assertEqual(e.broker.positions["BTCUSD"].state, lc.OPEN)
        self.assertEqual(desk.placed, [])
        e.close()

    def test_H_vanished_position_is_unknown_and_not_resurrected(self):
        b = broker_for()
        p = pos(qty=1)
        b.positions["BTCUSD"] = p
        b.sync_account(10_000.0, [])
        self.assertEqual(p.state, lc.UNKNOWN)
        self.assertGreater(p.exit_ref, 0)                 # past the entry phase
        b.poll_fills()
        self.assertEqual(p.state, lc.UNKNOWN)             # no entry resurrection

    def test_I_partial_exit_survives_restart(self):
        tmp = tempfile.mkdtemp()
        settings = live_settings(tmp)
        partial = pos(client_id="cid-i", state=lc.OPEN, qty=1)
        partial.partial_exit_pnl = 5.0
        e, desk = boot(settings, seed=[partial])
        p = e.broker.positions["BTCUSD"]
        self.assertEqual(p.qty, 1)
        self.assertAlmostEqual(p.partial_exit_pnl, 5.0)
        e.broker.close("BTCUSD", 106.0, "target")
        desk.fill(p.exit_order_id, price=106.0)
        fills = e.broker.poll_fills()
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0].pnl, 11.0)        # 5 banked + 6 new
        e.close()

    def test_J_conflict_blocks_symbol_after_restart(self):
        b = broker_for()
        p = pos(qty=1, side="long")
        b.positions["BTCUSD"] = p
        b.sync_account(10_000.0, [{"symbol": "BTCUSD", "side": "short", "size": 1,
                                   "entry_price": 100.0}])
        self.assertEqual(p.state, lc.UNKNOWN)
        self.assertIn("BTCUSD", b.conflicts)


if __name__ == "__main__":
    unittest.main()

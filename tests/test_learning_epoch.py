import dataclasses
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from lizard.config import load_settings
from lizard.engine import Engine
from lizard.paper import Fill, Position
from lizard.store import Store, verify_fill


def fill(closed_at, strategy="MomentumRider", pnl=1.0, opened_at=None):
    return Fill(symbol="BTCUSD", strategy=strategy, side="long", qty=1,
                entry_price=100.0, exit_price=101.0, stop_price=99.0,
                target_price=102.0, pnl=pnl, reason="target",
                opened_at=opened_at or closed_at, closed_at=closed_at,
                notional=100.0)


def position(client_id="p1"):
    return Position(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                    entry_price=100.0, stop_price=95.0, target_price=110.0,
                    contract_value=1.0, notional=100.0, entry_fee=0.2,
                    opened_at="2024-01-01T00:00:00+00:00", reason="r",
                    client_id=client_id, state="OPEN", venue="paper")


class LearningEpochStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.store = Store(self.path)
        self.old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()

    def tearDown(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001 - already closed by a test
            pass

    def test_reset_preserves_operational_state(self):
        self.store.record_trade(fill(self.old))
        self.store.save_position(position())
        self.store.log_event("p1", "OPEN")
        self.store.wallet_deposit(500.0)
        self.store.record_funnel({"universe": 5})
        self.store.record_rejection(strategy="S", symbol="BTCUSD", side="long",
                                    entry_ref=1.0, stop_price=0.9, target_price=1.1,
                                    reason="cost_rejected")
        self.store.save_backtest({"at": "x", "strategies": {}}, {"days": 1})

        before_realized = self.store.realized_pnl()
        info = self.store.reset_learning()

        self.assertEqual(len(self.store.list_trades()), 1)        # audit retained
        self.assertEqual(self.store.count_trades(), 1)
        self.assertEqual(self.store.list_trades()[0]["learning_eligible"], 0)  # pre-epoch trade flagged
        self.assertEqual(len(self.store.load_positions()), 1)     # position preserved
        self.assertEqual(self.store.load_positions()[0]["learning_eligible"], 0)  # marked pre-epoch
        self.assertEqual(info["positions_marked_pre_epoch"], 1)
        self.assertEqual(len(self.store.order_events()), 1)       # journal preserved
        self.assertEqual(len(self.store.wallet_transactions()), 1)
        self.assertEqual(self.store.realized_pnl(), before_realized)  # wallet untouched
        self.assertIsNone(self.store.backtest_latest())
        self.assertEqual(self.store.funnel_history(), [])
        self.assertEqual(self.store.rejection_counts(), {})
        self.assertEqual(self.store.get_meta("funnel_lifetime"), None)
        self.assertEqual(self.store.learning_epoch(), info["epoch"])

    def test_epoch_excludes_pre_reset_trades_from_learning(self):
        self.store.record_trade(fill(self.old, pnl=50.0))
        self.store.record_trade(fill(self.old, strategy="RSISwing", pnl=-20.0))
        self.store.reset_learning()
        self.assertEqual(self.store.strategy_stats(), {})
        self.assertEqual(self.store.regime_stats(), {})
        self.assertEqual(self.store.excursion_summary()["trades"], 0)
        self.assertEqual(self.store.cost_summary()["trades"], 0)
        self.assertEqual(self.store.exit_reason_counts(), {})

    def test_post_epoch_trades_count_again(self):
        self.store.record_trade(fill(self.old, pnl=50.0))
        self.store.reset_learning()
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.store.record_trade(fill(future, pnl=3.0))
        stats = self.store.strategy_stats()
        self.assertEqual(stats["MomentumRider"]["trades"], 1)
        self.assertAlmostEqual(stats["MomentumRider"]["gross_pnl"], 3.0)

    def test_pnl_breakdown_separates_cash_from_since_reset(self):
        self.store.record_trade(fill(self.old, pnl=50.0))
        self.store.reset_learning()
        # Cash truth still counts the pre-epoch close; the since-reset learning
        # scope does not (that is the split the UI now shows).
        self.assertEqual(self.store.pnl_breakdown()["all"]["trades"], 1)
        self.assertEqual(self.store.pnl_breakdown()["since_reset"]["trades"], 0)

    def test_pre_epoch_position_close_is_audit_only(self):
        # A position that was open at reset must settle fully but not learn.
        self.store.save_position(position(client_id="pre-1"))
        self.store.reset_learning()
        self.assertEqual(self.store.load_positions()[0]["learning_eligible"], 0)
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        closed_pre = fill(future, pnl=42.0)
        closed_pre.learning_eligible = False
        self.store.record_trade(closed_pre)
        self.assertEqual(self.store.strategy_stats(), {})
        self.assertEqual(self.store.cost_summary()["net_pnl"], 0.0)
        self.assertEqual(self.store.count_trades(), 1)  # still in audit
        self.assertEqual(self.store.realized_pnl(), 42.0)  # wallet truth unchanged

    def test_reset_keeps_position_opened_after_epoch_eligible(self):
        now = datetime.now(timezone.utc)
        p = position(client_id="post-1")
        p.opened_at = now.isoformat()
        self.store.save_position(p)
        self.store.reset_learning(epoch=(now - timedelta(hours=1)).isoformat())
        self.assertEqual(self.store.load_positions()[0]["learning_eligible"], 1)

    def test_reset_marks_position_opened_before_epoch_ineligible(self):
        now = datetime.now(timezone.utc)
        self.store.save_position(position(client_id="pre-1"))  # opened 2024
        self.store.conn.execute("UPDATE positions SET learning_eligible = 1")
        self.store.conn.commit()
        self.store.reset_learning(epoch=now.isoformat())
        self.assertEqual(self.store.load_positions()[0]["learning_eligible"], 0)

    def test_backfill_marks_pre_epoch_positions_on_reopen(self):
        self.store.save_position(position(client_id="pre-1"))
        self.store.reset_learning()
        # Simulate a pre-flag database where every position defaulted to eligible.
        self.store.conn.execute("UPDATE positions SET learning_eligible = 1")
        self.store.conn.commit()
        self.store.close()
        reopened = Store(self.path)
        self.assertEqual(reopened.load_positions()[0]["learning_eligible"], 0)
        reopened.close()

    def test_post_epoch_open_position_remains_eligible_on_reopen(self):
        self.store.reset_learning()
        p = position("post-restart")
        p.opened_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.store.save_position(p)
        self.store.conn.execute("UPDATE positions SET learning_eligible = 0")
        self.store.conn.commit()
        wallet = self.store.wallet_summary(10000)
        self.store.close()
        reopened = Store(self.path)
        self.assertEqual(reopened.load_positions()[0]["learning_eligible"], 1)
        self.assertEqual(reopened.wallet_summary(10000), wallet)
        reopened.close()

    def test_first_learning_trade_needs_both_open_and_close_after_epoch(self):
        self.store.reset_learning()
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        # eligible flag true, but opened before the epoch -> still excluded
        stale = fill(future, pnl=9.0)
        stale.opened_at = self.old
        self.store.record_trade(stale)
        self.assertEqual(self.store.strategy_stats(), {})
        # both sides after the epoch -> counted
        fresh = fill(future, pnl=3.0)
        fresh.opened_at = future
        self.store.record_trade(fresh)
        self.assertEqual(self.store.strategy_stats()["MomentumRider"]["trades"], 1)


class LearningEpochEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = dataclasses.replace(
            load_settings(), db_path=os.path.join(self.tmp, "lizard.db"),
            live_trading=False, feed_enabled=False, starting_equity=10_000.0)

    def test_engine_reset_clears_learning_state_and_keeps_positions(self):
        e = Engine(self.settings)
        pos = e.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0, 110.0,
                            1.0, "t", client_id="keep-1")
        e._journal(pos, "opened")
        e.store.save_backtest({"at": "x", "strategies": {}}, {"days": 1})
        e._backtest_latest = e.store.backtest_latest()
        e._tuning = {"MomentumRider": {"atr_stop_mult": 2.0}}
        e._funnel_lifetime = {"signals": 99}

        out = e.reset_learning()

        self.assertTrue(out["ok"])
        self.assertIsNone(e._backtest_latest)
        self.assertEqual(e._tuning, {})
        self.assertEqual(e._funnel_lifetime["signals"], 0)
        self.assertIn("BTCUSD", e.broker.positions)               # position preserved
        self.assertFalse(e.broker.positions["BTCUSD"].learning_eligible)  # and marked pre-epoch
        self.assertEqual(len(e.store.load_positions()), 1)
        self.assertEqual(e.store.learning_epoch(), out["epoch"])
        e.close()


class MalformedTimestampTests(unittest.TestCase):
    """A malformed timestamp must never enter the learning sample: text
    comparison alone would rank 'xyz' above any epoch string."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.store = Store(self.path)
        self.store.reset_learning()

    def tearDown(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            pass

    def _insert(self, opened_at, closed_at, pnl=1.0):
        with self.store._lock:
            self.store.conn.execute(
                "INSERT INTO trades (strategy, symbol, side, qty, entry_price,"
                " exit_price, pnl, reason, opened_at, closed_at, verified,"
                " learning_eligible, kind)"
                " VALUES ('MomentumRider','BTCUSD','long',1,100,101,?,'target',?,?,1,1,'EDGE')",
                (pnl, opened_at, closed_at),
            )
            self.store.conn.commit()

    def test_malformed_timestamps_are_excluded(self):
        good = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self._insert("xyz", good)          # unparseable opened_at
        self._insert(good, "not-a-date")   # unparseable closed_at
        self._insert(good, good, pnl=3.0)  # the only usable row
        stats = self.store.strategy_stats()
        self.assertEqual(stats["MomentumRider"]["trades"], 1)
        self.assertAlmostEqual(stats["MomentumRider"]["gross_pnl"], 3.0)

    def test_reversed_timestamps_are_excluded(self):
        early = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        late = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self._insert(late, early)  # opened after closed: corrupt
        self.assertEqual(self.store.strategy_stats(), {})

    def test_learning_sample_counts_only_usable_post_epoch_rows(self):
        good = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self._insert("xyz", good)
        self._insert(good, good)
        sample = self.store.learning_sample()
        self.assertEqual(sample["trades"], 1)
        self.assertGreaterEqual(sample["days"], 1)

    def test_verify_fill_rejects_malformed_timestamps(self):
        f = fill((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
        self.assertTrue(verify_fill(f))
        f.opened_at = "xyz"
        self.assertFalse(verify_fill(f))
        f.opened_at = f.closed_at
        f.closed_at = ""
        self.assertFalse(verify_fill(f))


if __name__ == "__main__":
    unittest.main()

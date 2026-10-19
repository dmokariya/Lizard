import dataclasses
import json
import os
import random
import tempfile
import unittest
from datetime import datetime, timezone

from lizard import backtest, funnel
from lizard import indicators as ind
from lizard import lifecycle as lc
from lizard.config import Settings, load_settings
from lizard.engine import Engine
from lizard.execution import MODEL_VERSION
from lizard.exits import scan_bars
from lizard.feed import CHANNELS, DEFAULT_PRIVATE, DEFAULT_PUBLIC, DeltaFeed
from lizard.paper import Fill, Position
from lizard.regime import detect, detect_series
from lizard.risk import drawdown_pause
from lizard.store import Store


def exec_spec(**over):
    base = {"exit_resolution": "5m", "max_holding_hours": 4.0, "funding_holding_hours": 4.0,
            "trail_trigger_r": 2.5, "trail_distance_r": 1.5}
    base.update(over)
    return json.dumps({"version": MODEL_VERSION, "model": "taker_sim",
                       "timeframe": "15m", "settings": base})


def five_min_bars(start_ts, n=48, price=100.0, step=0.0):
    return [{"time": start_ts + 300 * (i + 1), "open": price + i * step,
             "high": price + i * step + 0.5, "low": price + i * step - 0.5,
             "close": price + i * step, "volume": 1.0} for i in range(n)]


def settings_for(tmp, **over):
    s = load_settings()
    kwargs = dict(db_path=os.path.join(tmp, "lizard.db"), live_trading=False,
                  feed_enabled=False, starting_equity=10_000.0)
    kwargs.update(over)
    return dataclasses.replace(s, **kwargs)


class BenchTests(unittest.TestCase):
    def test_null_prior_bench_is_populated(self):
        s = Settings()
        for name in ("RSISwing", "LiquiditySweep", "BreakoutBlitz", "VolumeProfile"):
            self.assertIn(name, s.bench_strategies)

    def test_benched_strategy_is_flagged_not_benched_is_not(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp))
        view = {x["name"]: x for x in e.strategy_view()}
        self.assertTrue(view["RSISwing"]["benched"])
        self.assertFalse(view["MomentumRider"]["benched"])
        self.assertIn("benched", view["RSISwing"]["reason"])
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
        self.row = {"at": self.at.isoformat(), "strategy": "MomentumRider", "symbol": "BTCUSD",
                    "side": "long", "entry_ref": 100.0,
                    "stop_price": 90.0, "target_price": 110.0, "cost_frac": 0.001,
                    "execution_spec": exec_spec()}

    def tearDown(self):
        self.engine.close()

    def _bars(self, step):
        return five_min_bars(self.base, price=100.0, step=step)

    def test_target_hit_first_scores_the_target(self):
        out, status = self.engine._forward_outcome(self.row, self._bars(0.5))
        self.assertEqual(status, "resolved")
        self.assertAlmostEqual(out["hyp_net"], 0.10 - 0.001, places=6)

    def test_stop_hit_first_scores_the_stop(self):
        out, status = self.engine._forward_outcome(self.row, self._bars(-0.5))
        self.assertEqual(status, "resolved")
        self.assertAlmostEqual(out["hyp_net"], -0.10 - 0.001, places=6)

    def test_waits_when_coverage_incomplete(self):
        out, status = self.engine._forward_outcome(self.row, five_min_bars(self.base, n=4))
        self.assertIsNone(out)
        self.assertEqual(status, "waiting")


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


class ActionQueueTests(unittest.TestCase):
    def test_actions_are_queued_then_applied_on_drain(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp))
        e.set_trading(True)
        a = e.queue_action("stop")
        self.assertEqual(a["status"], "queued")
        self.assertTrue(e.trading_enabled)          # not applied mid-request
        e.drain_actions()
        self.assertFalse(e.trading_enabled)
        view = {x["id"]: x for x in e.actions_view()}
        self.assertEqual(view[a["id"]]["status"], "applied")
        e.close()

    def test_trading_state_survives_restart(self):
        tmp = tempfile.mkdtemp()
        s = settings_for(tmp)
        e = Engine(s)
        e.set_trading(False)
        e.close()
        e2 = Engine(s)
        self.assertFalse(e2.trading_enabled)
        e2.close()

    def test_full_reset_refused_with_unmanaged_exposure(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp, live_trading=True))
        pos = Position(
            symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
            entry_price=100.0, stop_price=95.0, target_price=110.0, contract_value=1.0,
            notional=100.0, entry_fee=0.0, opened_at=datetime.now(timezone.utc).isoformat(),
            reason="r", client_id="u1", state=lc.UNKNOWN, venue="live",
            execution_model="exchange")
        e.broker.positions["BTCUSD"] = pos
        e.store.save_position(pos)   # the guard now scans the durable journal
        e.request_reset()
        e.drain_actions()
        self.assertIn("BTCUSD", e.broker.positions)   # wipe refused, exposure kept
        e.close()

    def test_refused_reset_action_is_reported_as_error_not_applied(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp, live_trading=True))
        pos = Position(
            symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
            entry_price=100.0, stop_price=95.0, target_price=110.0, contract_value=1.0,
            notional=100.0, entry_fee=0.0, opened_at=datetime.now(timezone.utc).isoformat(),
            reason="r", client_id="u1", state=lc.UNKNOWN, venue="live",
            execution_model="exchange")
        e.broker.positions["BTCUSD"] = pos
        e.store.save_position(pos)
        action = e.queue_action("reset")
        e.drain_actions()
        log = {x["id"]: x for x in e.actions_view()}
        self.assertEqual(log[action["id"]]["status"], "error")
        self.assertIn("BTCUSD", e.broker.positions)
        e.close()

    def test_repeated_recovery_does_not_deduct_entry_fees_twice(self):
        tmp = tempfile.mkdtemp()
        s = settings_for(tmp)
        e1 = Engine(s)
        pos = e1.broker.open("BTCUSD", "MomentumRider", "long", 1, 100.0, 95.0,
                             110.0, 1.0, "t", half_spread=0.05, client_id="p-1")
        e1._journal(pos, "opened")
        e1.close()
        e2 = Engine(s)                      # recovers and deducts the entry fee once
        equity = e2.broker.equity
        e2.recover_state()                  # second recovery must be a no-op on equity
        self.assertAlmostEqual(e2.broker.equity, equity, places=6)
        self.assertEqual(len(e2.broker.positions), 1)
        e2.close()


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
        self.assertTrue(all(label == "trend" for label in labels[40:]))


class IndicatorRuleTests(unittest.TestCase):
    def test_supertrend_flips_on_a_reversal(self):
        import numpy as np
        up = np.arange(1, 80, dtype=float)
        close = np.concatenate([up, up[::-1]])
        high, low = close + 0.5, close - 0.5
        trend, band = ind.supertrend(high, low, close, 10, 3.0)
        self.assertEqual(trend[-1], -1)          # reversal -> downtrend
        self.assertTrue(np.isfinite(band[-1]))
        trend_up, _ = ind.supertrend(up + 0.5, up - 0.5, up, 10, 3.0)
        self.assertEqual(trend_up[-1], 1)


class IdempotentArchiveTests(unittest.TestCase):
    def _fill(self, cid):
        return Fill(symbol="BTCUSD", strategy="MomentumRider", side="long", qty=1,
                    entry_price=100.0, exit_price=101.0, stop_price=99.0, target_price=102.0,
                    pnl=1.0, reason="target", opened_at="2024-01-01T00:00:00+00:00",
                    closed_at="2024-01-01T01:00:00+00:00", notional=100.0, client_id=cid)

    def test_duplicate_close_is_not_double_counted(self):
        tmp = tempfile.mkdtemp()
        store = Store(os.path.join(tmp, "t.db"))
        store.record_trade(self._fill("dup-1"))
        store.record_trade(self._fill("dup-1"))   # replayed confirmation
        self.assertEqual(store.count_trades(), 1)
        self.assertAlmostEqual(store.realized_pnl(), 1.0)
        store.close()


class FeedSubscriptionTests(unittest.TestCase):
    def test_active_channels_reflect_sent_subscriptions(self):
        tmp = tempfile.mkdtemp()
        feed = DeltaFeed(None, settings_for(tmp))
        feed._subscribed = {"public": ["ticker", "trades"], "private": []}
        snap = feed.snapshot()
        active = {c["name"] for c in snap["channels"] if c["active"]}
        self.assertEqual(active, {"ticker", "trades"})
        self.assertEqual(set(snap["subscribed"]), {"ticker", "trades"})

    def test_public_all_channels_include_a_symbol_array(self):
        tmp = tempfile.mkdtemp()
        feed = DeltaFeed(None, settings_for(tmp))
        feed.set_symbols(["BTCUSD", "ETHUSD"])
        sent: list = []

        class WS:
            def send(self, message):
                sent.append(json.loads(message))

        feed._subscribe_public(WS())
        channels = {c["name"]: c for c in sent[0]["payload"]["channels"]}
        self.assertEqual(channels["trades"].get("symbols"), ["BTCUSD", "ETHUSD"])
        self.assertEqual(channels["funding_rate"].get("symbols"), ["BTCUSD", "ETHUSD"])
        self.assertNotIn("symbols", channels["system_status"])

    def test_default_channels_are_all_registered(self):
        # A name in DEFAULT_PUBLIC/PRIVATE that is absent from CHANNELS is
        # silently dropped by the subscriber (this hid the candlestick feed).
        for name in (*DEFAULT_PUBLIC, *DEFAULT_PRIVATE):
            self.assertIn(name, CHANNELS, f"{name} is not a registered channel")

    def test_candlestick_channels_are_per_resolution(self):
        # Delta names the channel `candlestick_<resolution>`, not `candlesticks`.
        self.assertNotIn("candlesticks", CHANNELS)
        self.assertIn("candlestick_5m", CHANNELS)
        self.assertIn("candlestick_15m", CHANNELS)
        self.assertEqual(CHANNELS["candlestick_5m"].symbols, "list")

    def test_candlestick_subscription_includes_symbols(self):
        tmp = tempfile.mkdtemp()
        feed = DeltaFeed(None, settings_for(tmp))
        feed.set_symbols(["BTCUSD"])
        sent: list = []

        class WS:
            def send(self, message):
                sent.append(json.loads(message))

        feed._subscribe_public(WS())
        channels = {c["name"]: c for c in sent[0]["payload"]["channels"]}
        self.assertEqual(channels["candlestick_5m"].get("symbols"), ["BTCUSD"])
        self.assertEqual(channels["candlestick_15m"].get("symbols"), ["BTCUSD"])


class EvidenceRetentionConfigTests(unittest.TestCase):
    def test_default_evidence_cap_is_50000(self):
        self.assertEqual(Settings().candidate_log_limit, 50000)

    def test_evidence_cap_is_env_configurable(self):
        name = "LIZARD_CANDIDATE_LOG_LIMIT"
        previous = os.environ.get(name)
        os.environ[name] = "1234"
        try:
            self.assertEqual(load_settings().candidate_log_limit, 1234)
        finally:
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        self.assertEqual(load_settings().candidate_log_limit, 50000)


class TrailingPolicyTests(unittest.TestCase):
    def test_trailing_is_disabled_by_default(self):
        s = Settings()
        self.assertEqual((s.trail_trigger_r, s.trail_distance_r), (0.0, 0.0))

    def test_scan_bars_does_not_trail_when_disabled(self):
        s = Settings()
        pos = Position(symbol="XUSD", strategy="S", side="long", qty=1, entry_price=100.0,
                       stop_price=95.0, target_price=110.0, contract_value=1.0, notional=100.0,
                       entry_fee=0.0, opened_at="2026-01-01T00:00:00+00:00", reason="r",
                       client_id="c1", state=lc.OPEN)
        bars = [{"time": 10, "open": 100.0, "high": 106.0, "low": 99.0, "close": 105.0}]
        exit_ref, reason, _b, _w, _t = scan_bars(pos, bars, 0, s)
        self.assertIsNone(exit_ref)
        self.assertIsNone(reason)

    def test_quote_exit_path_does_not_trail_when_disabled(self):
        tmp = tempfile.mkdtemp()
        e = Engine(settings_for(tmp))
        p = e.broker.open("XUSD", "S", "long", 1, 100.0, 95.0, 110.0, 1.0, "r", client_id="q1")
        now = datetime.now(timezone.utc)
        p.opened_at = now.isoformat()
        e._journal(p, "opened")
        e._last_tickers["XUSD"] = {"best_bid": 105.9, "best_ask": 106.1}
        e._quote_at["XUSD"] = now
        e._manage_one_exit("XUSD", p, {"XUSD": []}, {"XUSD": now.timestamp()}, now)
        self.assertIn("XUSD", e.broker.positions)   # in profit, below target, no trail
        e.close()

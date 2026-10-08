import unittest
from dataclasses import replace

from lizard.config import Settings
from lizard.paper import Position
from lizard.risk import drawdown_breach, pretrade_check, size_contracts


def pos(symbol, notional, state="OPEN", strategy="S"):
    return Position(symbol=symbol, strategy=strategy, side="long", qty=1,
                    entry_price=100.0, stop_price=90.0, target_price=110.0,
                    contract_value=1.0, notional=notional, entry_fee=0.0,
                    opened_at="2024-01-01T00:00:00+00:00", reason="t",
                    state=state, client_id=f"c-{symbol}")


class SizingTests(unittest.TestCase):
    def test_sizes_within_risk_and_notional(self):
        s = Settings(risk_cap_pct=0.02, notional_frac=0.25)
        qty = size_contracts(10_000, entry=100.0, stop=99.0, contract_value=1.0,
                             risk_pct=0.02, settings=s)
        self.assertGreaterEqual(qty, 1)
        risk = abs(100.0 - 99.0) * qty
        self.assertLessEqual(risk, 10_000 * 0.02 + 1e-6)

    def test_hard_position_cap(self):
        s = Settings(notional_frac=10.0, max_position_notional_frac=0.05)
        qty = size_contracts(10_000, entry=100.0, stop=99.999, contract_value=1.0,
                             risk_pct=0.02, settings=s)
        self.assertLessEqual(qty * 100.0, 10_000 * 0.05 + 1e-6)

    def test_no_room_when_leverage_used(self):
        s = Settings()
        qty = size_contracts(1_000, entry=100.0, stop=99.0, contract_value=1.0,
                             risk_pct=0.02, settings=s, gross_notional=1_000 * s.max_total_leverage)
        self.assertEqual(qty, 0)


class PretradeTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(max_open_positions=5, max_total_leverage=2.0,
                          max_position_notional_frac=0.35,
                          max_symbol_notional_frac=0.5, max_risk_per_trade_pct=0.02)
        self.positions = {}

    def test_ok(self):
        ok, why = pretrade_check("BTCUSD", "long", 1, 100.0, 95.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertTrue(ok, why)

    def test_blocks_oversized_position(self):
        ok, why = pretrade_check("BTCUSD", "long", 100, 100.0, 95.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertFalse(ok)
        self.assertIn("notional", why)

    def test_blocks_symbol_concentration(self):
        self.positions["BTCUSD"] = pos("BTCUSD", 3_000)
        ok, why = pretrade_check("BTCUSD", "long", 30, 100.0, 99.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertFalse(ok)
        self.assertIn("symbol", why)

    def test_blocks_gross_leverage(self):
        self.positions["ETHUSD"] = pos("ETHUSD", 20_000)
        ok, why = pretrade_check("BTCUSD", "long", 1, 100.0, 95.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertFalse(ok)

    def test_blocks_per_trade_risk(self):
        ok, why = pretrade_check("BTCUSD", "long", 10, 100.0, 50.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertFalse(ok)
        self.assertIn("risk", why)

    def test_pending_positions_reserve_exposure(self):
        # F03: an in-flight (ACKNOWLEDGED) order consumes the leverage budget so
        # simultaneous submissions cannot exceed the configured cap.
        self.positions["ETHUSD"] = pos("ETHUSD", 19_950, state="ACKNOWLEDGED")
        ok, why = pretrade_check("BTCUSD", "long", 1, 100.0, 99.0, 1.0,
                                 self.positions, 10_000, self.s)
        self.assertFalse(ok)
        self.assertIn("leverage", why)


class DrawdownTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(max_drawdown_from_peak_pct=0.30, min_equity_frac=0.25)

    def test_peak_relative_breach(self):
        hit, why = drawdown_breach(6_900, peak_equity=10_000, starting_equity=10_000,
                                   settings=self.s)
        self.assertTrue(hit)
        self.assertIn("drawdown", why)

    def test_absolute_floor_breach(self):
        hit, why = drawdown_breach(2_400, peak_equity=2_500, starting_equity=10_000,
                                   settings=self.s)
        self.assertTrue(hit)
        self.assertIn("floor", why)

    def test_no_breach(self):
        hit, _ = drawdown_breach(9_000, peak_equity=10_000, starting_equity=10_000,
                                 settings=self.s)
        self.assertFalse(hit)


if __name__ == "__main__":
    unittest.main()

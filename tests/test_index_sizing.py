"""Index option position sizing tests — Phase 2.

Verifies:
  - Rs 20,000 premium budget → automatic lot calculation
  - Risk constraint (Rs 1,000) takes priority over budget
  - Capital constraint limits lot count
  - Stock signals use 1 lot regardless of budget
"""
from __future__ import annotations

import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import PaperTrader
from quantedge.states import PaperOutcome
from quantedge.universe import FnoStock

NOW = pd.Timestamp("2026-04-01 10:00:00", tz=IST)
BUDGET = 20_000.0


# ─── helpers ─────────────────────────────────────────────────────────────────

def _index_stock(symbol="NIFTY", lot=75):
    return FnoStock(symbol, "13", date(2026, 4, 25), lot, "13", kind="INDEX",
                    fut_segment="NSE_FNO", opt_segment="NSE_FNO")


def _stock_stock(symbol="RELIANCE", lot=250):
    return FnoStock(symbol, "1234", date(2026, 4, 25), lot, "5678", kind="STOCK")


def _make_sig(stock, ask: float, stop_pct: float = 0.10):
    lot = stock.lot_size
    stop = round(ask * (1 - stop_pct), 2)
    opt = {
        "name": "01 Apr 2026 1000 CE", "type": "CE",
        "strike": 1000.0, "expiry": "2026-04-25",
        "security_id": "9999", "segment": "NSE_FNO", "instrument": "OPTSTK",
        "lot": lot,
        "entry": ask, "stop": stop,
        "t1": ask * 1.5, "t2": ask * 2.0,
        "rr_t1": 1.5, "rr_t2": 3.0,
        "ltp": ask, "bid": ask - 0.5, "ask": ask,
        "spread_pct": 2.0, "oi": 100_000, "volume": 5_000,
        "cost_per_lot": ask * lot, "max_loss_per_lot": (ask - stop) * lot,
        "above_vwap": True,
    }

    class FakeSig:
        side = "LONG"
        rank = 80.0
        option = opt
        option_ltp = ask
        from quantedge.states import OptionQuality
        opt_quality = OptionQuality.ABOVE_VWAP
        signal_id = str(uuid.uuid4())
        base_composite = 70.0
        opportunity_type = None
        source = None

        class ev:
            passes = True
            rvol = 2.0
            activity = 70.0

    FakeSig.stock = stock
    return FakeSig()


def _trader(tmp, capital=200_000.0, **kwargs):
    return PaperTrader(Config(), tmp, starting_capital=capital, **kwargs)


# ─── Sizing formula tests ─────────────────────────────────────────────────────

class IndexSizingFormulaTests(unittest.TestCase):

    def test_example_a_ask100_lot75_budget20000(self):
        """ask=100, lot=75, budget=20,000 → n_lots sized by both capital AND risk.
        RC-4: stop_pct=0.06 → risk/lot=₹450, risk_cap_lots=floor(1000/450)=2.
        capital_lots=floor(20000/7500)=2. n_lots=min(2,2)=2, qty=150, deployed≤20,000."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.06)
            t._open(sig, NOW)
            self.assertEqual(len(t.positions), 1)
            pos = t.positions[0]
            self.assertEqual(pos.n_lots, 2)
            self.assertEqual(pos.lot_size, 150)   # 2 × 75
            self.assertLessEqual(pos.cost_rs, BUDGET)

    def test_example_b_ask300_lot75_budget20000_zero_lots(self):
        """ask=300, lot=75, premium_per_lot=22,500 > 20,000 → 0 lots → skip."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("BANKNIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=300.0, stop_pct=0.15)
            t._open(sig, NOW)
            self.assertEqual(len(t.positions), 0)  # too expensive per lot

    def test_budget_never_exceeded(self):
        """The deployed premium must never exceed the index_position_budget_rs."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=150.0, stop_pct=0.15)
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertLessEqual(pos.cost_rs, BUDGET)

    def test_lot_count_is_integer(self):
        """n_lots must always be an integer."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=130.0, stop_pct=0.15)  # 130*75=9,750 → n=2
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertIsInstance(pos.n_lots, int)
                self.assertGreater(pos.n_lots, 0)

    def test_different_lot_sizes_handled_correctly(self):
        """BANKNIFTY lot=15, ask=200: capital_lots=6, risk_lots=floor(1000/300)=3.
        RC-4: n_lots=min(6,3)=3 (risk budget constrains to 3 lots), qty=45."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("BANKNIFTY", lot=15)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=200.0, stop_pct=0.10)  # risk/lot=20×15=₹300
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                # capital_lots=floor(20000/3000)=6, risk_lots=floor(1000/300)=3
                # n_lots=min(6,3)=3 (RC-4: risk budget takes priority)
                self.assertEqual(pos.n_lots, 3)
                self.assertEqual(pos.lot_size, 45)   # 3 × 15
                self.assertLessEqual(pos.cost_rs, BUDGET)

    def test_stock_signal_always_1_lot(self):
        """Stock signals must NOT use the index budget; they always trade 1 lot."""
        with tempfile.TemporaryDirectory() as d:
            stock = _stock_stock("RELIANCE", lot=250)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=50.0, stop_pct=0.15)
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertEqual(pos.n_lots, 1)
                self.assertEqual(pos.lot_size, 250)  # contract lot size
                self.assertFalse(pos.is_index_trade)

    def test_index_trade_flag_set(self):
        """is_index_trade must be True for index signals."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.15)
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertTrue(pos.is_index_trade)


# ─── Risk constraint takes priority ──────────────────────────────────────────

class RiskConstraintTests(unittest.TestCase):

    def test_planned_risk_at_most_1000_for_index(self):
        """Index multi-lot trade must still satisfy the Rs 1,000 planned risk limit."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.30)  # natural stop Rs 2,250 / lot
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertLessEqual(pos.planned_risk_rs, 1001.0)

    def test_one_lot_expensive_risk_budget_exceeded_skipped(self):
        """If 1 lot exceeds Rs 1,000 planned risk AND stop is too tight, skip the trade.

        ask=100, lot=75, tight stop (stop_pct=0.01 → stop=99):
        risk_cap_stop = 100 - 1000/(2*75) = 100 - 6.67 = 93.33
        final_stop = max(99, 93.33) = 99
        stop_dist = 1 → stop_dist_pct = 1% < MIN_STOP_PCT (5%) → SKIPPED
        """
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.01)  # 1% = too tight
            t._open(sig, NOW)
            self.assertEqual(len(t.positions), 0)

    def test_index_budget_does_not_bypass_risk_limit(self):
        """Having a Rs 20,000 budget must not allow planned_risk > Rs 1,000."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.50)  # very wide stop
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                self.assertLessEqual(pos.planned_risk_rs, 1001.0)

    def test_capital_limits_lot_count(self):
        """When available capital < n_lots × premium_per_lot, reduce lots."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            # Only enough capital for 1 lot (ask=100 × 75 = Rs 7,500)
            t = _trader(Path(d), capital=8_000.0)
            sig = _make_sig(stock, ask=100.0, stop_pct=0.15)
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                # With Rs 8,000 capital only 1 lot is affordable
                self.assertEqual(pos.n_lots, 1)
                self.assertLessEqual(pos.cost_rs, 8_000.0)

    def test_zero_capital_for_index_skips_trade(self):
        """If no capital available for even 1 lot, the trade must be skipped."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d), capital=100.0)  # only Rs 100
            sig = _make_sig(stock, ask=100.0, stop_pct=0.15)
            t._open(sig, NOW)
            self.assertEqual(len(t.positions), 0)

    def test_missing_lot_metadata_handled(self):
        """Zero lot size must not crash the system."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=100.0, stop_pct=0.15)
            sig.option["lot"] = 0  # corrupt metadata
            t._open(sig, NOW)
            # Should not raise; may skip or use fallback
            self.assertEqual(len(t.positions), 0)

    def test_invalid_premium_handled(self):
        """Zero ask must not crash."""
        with tempfile.TemporaryDirectory() as d:
            stock = _index_stock("NIFTY", lot=75)
            t = _trader(Path(d))
            sig = _make_sig(stock, ask=0.0, stop_pct=0.15)
            t._open(sig, NOW)
            self.assertEqual(len(t.positions), 0)


# ─── Multiple concurrent index positions ─────────────────────────────────────

class ConcurrentIndexPositionTests(unittest.TestCase):

    def test_three_index_positions_each_within_budget(self):
        """Three concurrent index positions must each have deployed <= Rs 20,000."""
        with tempfile.TemporaryDirectory() as d:
            t = _trader(Path(d), capital=200_000.0, max_positions=5)
            for i, (sym, lot, ask) in enumerate([
                ("NIFTY", 75, 100.0),
                ("BANKNIFTY", 15, 200.0),
                ("NIFTY50", 50, 80.0),
            ]):
                stock = _index_stock(sym, lot=lot)
                sig = _make_sig(stock, ask=ask, stop_pct=0.15)
                t._open(sig, NOW)

            for pos in t.positions:
                self.assertLessEqual(pos.cost_rs, BUDGET)
                self.assertLessEqual(pos.planned_risk_rs, 1001.0)

    def test_max_positions_still_enforced(self):
        """max_positions=3 must be respected even for index trades via on_poll flow.
        RC-4: Use make_fake_live_signal for a fully-spec'd signal through _try_open_positions."""
        from mocks.dhan import make_fake_live_signal
        with tempfile.TemporaryDirectory() as d:
            t = _trader(Path(d), capital=500_000.0, max_positions=3)
            # Build an active-signal dict with 5 index signals
            active = {}
            for i in range(5):
                sig = make_fake_live_signal(
                    symbol=f"IDX{i}", is_index=True, ask=50.0, lot=75,
                    stop_pct=0.09, security_id=str(9000 + i),
                )
                t._option_ltp_time[str(9000 + i)] = NOW
                active[(sig.side, sig.stock.symbol)] = sig
            # _try_open_positions respects max_positions
            t._try_open_positions(NOW, active)
            self.assertLessEqual(t._open_count, 3)


if __name__ == "__main__":
    unittest.main()

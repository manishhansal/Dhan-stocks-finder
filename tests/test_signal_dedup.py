"""Signal deduplication tests — Phase 2.

Verifies that one confirmed signal lifecycle can produce at most one paper trade,
regardless of how many times the same signal is delivered.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import ConsumedSignalRegistry, PaperTrader, STARTING_CAPITAL
from quantedge.states import OptionQuality, PaperOutcome

NOW = pd.Timestamp("2026-04-01 10:00:00", tz=IST)
TODAY = "2026-04-01"


# ─── helpers ─────────────────────────────────────────────────────────────────

def _make_opt(ask: float = 20.0, lot: int = 500, stop: float | None = None) -> dict:
    s = stop if stop is not None else round(ask * (1 - 0.09), 2)  # RC-4: 9% → ₹900 natural risk on lot=500
    return {
        "name": "01 Apr 2026 1000 CE", "type": "CE",
        "strike": 1000.0, "expiry": "2026-04-25",
        "security_id": "9999", "segment": "NSE_FNO", "instrument": "OPTSTK",
        "lot": lot,
        "entry": ask, "stop": s,
        "t1": ask * 1.5, "t2": ask * 2.0,
        "rr_t1": 1.5, "rr_t2": 3.0,
        "ltp": ask, "bid": ask - 0.5, "ask": ask,
        "spread_pct": 2.5, "oi": 100_000, "volume": 5_000,
        "cost_per_lot": ask * lot,
        "max_loss_per_lot": (ask - s) * lot,
        "above_vwap": True,
    }


def _make_stock(symbol: str = "TEST", is_index: bool = False):
    from quantedge.universe import FnoStock
    kind = "INDEX" if is_index else "STOCK"
    return FnoStock(symbol, "1", date(2026, 4, 25), 500, "2", kind=kind)


def _make_sig(
    symbol: str = "TEST",
    signal_id: str = "",
    ask: float = 20.0,
    lot: int = 500,
    stop: float | None = None,
    is_index: bool = False,
):
    opt = _make_opt(ask, lot, stop)
    stock = _make_stock(symbol, is_index)

    class FakeSig:
        side = "LONG"
        rank = 80.0
        option = opt
        option_ltp = ask
        opt_quality = OptionQuality.ABOVE_VWAP

        class ev:
            passes = True
            rvol = 2.0
            activity = 70.0

    FakeSig.stock = stock
    FakeSig.signal_id = signal_id or str(uuid.uuid4())
    return FakeSig()


def _make_trader(tmp: Path, **kwargs) -> PaperTrader:
    return PaperTrader(Config(), tmp, **kwargs)


# ─── ConsumedSignalRegistry unit tests ───────────────────────────────────────

class ConsumedSignalRegistryTests(unittest.TestCase):
    def test_new_registry_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertEqual(reg.stats()["consumed_today"], 0)

    def test_is_consumed_false_for_unknown_id(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertFalse(reg.is_consumed("unknown-id"))

    def test_mark_then_is_consumed(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            sid = str(uuid.uuid4())
            reg.mark_consumed(sid, "NIFTY", "LONG", "trade-1", NOW, "v2.1")
            self.assertTrue(reg.is_consumed(sid))

    def test_mark_consumed_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            sid = str(uuid.uuid4())
            reg.mark_consumed(sid, "NIFTY", "LONG", "trade-1", NOW, "v2.1")
            reg.mark_consumed(sid, "NIFTY", "LONG", "trade-2", NOW, "v2.1")
            self.assertEqual(reg.stats()["consumed_today"], 1)
            # First trade_id wins
            rec = reg._consumed[sid]
            self.assertEqual(rec["trade_id"], "trade-1")

    def test_empty_signal_id_is_not_consumed(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertFalse(reg.is_consumed(""))

    def test_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as d:
            sid = str(uuid.uuid4())
            reg1 = ConsumedSignalRegistry(Path(d), TODAY)
            reg1.mark_consumed(sid, "BNF", "SHORT", "t1", NOW, "v2.1")
            # Fresh registry from same directory
            reg2 = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertTrue(reg2.is_consumed(sid))

    def test_other_session_dates_not_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            sid = str(uuid.uuid4())
            reg_old = ConsumedSignalRegistry(Path(d), "2026-03-31")
            reg_old.mark_consumed(sid, "X", "LONG", "t1", NOW, "v2.1")
            # New session should not see yesterday's signal
            reg_new = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertFalse(reg_new.is_consumed(sid))

    def test_other_session_records_preserved_on_persist(self):
        with tempfile.TemporaryDirectory() as d:
            sid_old = str(uuid.uuid4())
            sid_new = str(uuid.uuid4())
            reg_old = ConsumedSignalRegistry(Path(d), "2026-03-31")
            reg_old.mark_consumed(sid_old, "X", "LONG", "t1", NOW, "v2.1")
            reg_new = ConsumedSignalRegistry(Path(d), TODAY)
            reg_new.mark_consumed(sid_new, "Y", "SHORT", "t2", NOW, "v2.1")
            # Raw JSON should contain both records
            raw = json.loads((Path(d) / "consumed_signals.json").read_text())
            ids = {r["signal_id"] for r in raw["consumed"]}
            self.assertIn(sid_old, ids)
            self.assertIn(sid_new, ids)

    def test_add_audit_increments_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            reg.add_audit("sid1", "X", "LONG", "REJECTED", "SIGNAL_ALREADY_TRADED",
                          is_duplicate=True)
            reg.add_audit("sid2", "Y", "SHORT", "REJECTED", "SIGNAL_ALREADY_TRADED",
                          is_duplicate=True)
            reg.add_audit("sid3", "Z", "LONG", "OPENED", "SIGNAL_CONSUMED",
                          is_duplicate=False)
            self.assertEqual(reg.duplicates_prevented, 2)
            self.assertEqual(reg.stats()["audit_events"], 3)

    def test_corrupted_json_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "consumed_signals.json").write_text("{corrupt!!!")
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            self.assertEqual(reg.stats()["consumed_today"], 0)


# ─── PaperTrader signal deduplication tests ──────────────────────────────────

class SignalDedupTests(unittest.TestCase):

    def test_same_signal_100_polls_creates_one_trade(self):
        """Replaying the same signal_id 100 times must create exactly one paper trade."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0)
            sig = _make_sig(ask=20.0, lot=500)
            for _ in range(100):
                trader._open(sig, NOW)
            self.assertEqual(len(trader.positions), 1)
            self.assertEqual(trader._signal_registry.duplicates_prevented, 99)

    def test_different_signal_ids_create_separate_trades(self):
        """Two distinct signal IDs (genuinely different signals) may both trade."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0, max_positions=5)
            sig1 = _make_sig(symbol="A", ask=20.0, lot=500)
            sig2 = _make_sig(symbol="B", ask=15.0, lot=500)
            trader._open(sig1, NOW)
            trader._open(sig2, NOW)
            self.assertEqual(len(trader.positions), 2)

    def test_consumed_signal_blocked_after_profitable_exit(self):
        """After a profitable exit, the same signal_id must be blocked."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0)
            sig = _make_sig(ask=20.0, lot=500)
            trader._open(sig, NOW)
            # Close the position profitably
            pos = trader.positions[0]
            pos.close(pos.profit_target_px, NOW, PaperOutcome.TARGET_HIT)
            trader.total_pnl_rs += pos.pnl_rs
            trader.capital += pos.cost_rs + pos.pnl_rs
            trader.closed.append(pos)
            trader.positions.remove(pos)
            # Try to open the same signal again
            trader._open(sig, NOW)
            self.assertEqual(len(trader.positions), 0)  # blocked
            self.assertEqual(trader._signal_registry.duplicates_prevented, 1)

    def test_consumed_signal_blocked_after_stop_loss(self):
        """After a stop-loss, the same signal_id cannot reopen."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0)
            sig = _make_sig(ask=20.0, lot=500)
            trader._open(sig, NOW)
            pos = trader.positions[0]
            pos.close(pos.stop_px, NOW, PaperOutcome.STOP_HIT)
            trader.total_pnl_rs += pos.pnl_rs
            trader.capital += pos.cost_rs + pos.pnl_rs
            trader.closed.append(pos)
            trader.positions.remove(pos)
            trader._open(sig, NOW)
            self.assertEqual(len(trader.positions), 0)
            self.assertEqual(trader._signal_registry.duplicates_prevented, 1)

    def test_consumed_signal_blocked_after_restart(self):
        """Registry persisted to disk blocks the same signal_id after process restart."""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            sig = _make_sig(ask=20.0, lot=500)
            # Session 1
            trader1 = _make_trader(out, starting_capital=500_000.0)
            trader1._open(sig, NOW)
            self.assertEqual(len(trader1.positions), 1)
            trader1.write(NOW, {}, [])
            # Session 2 (simulated restart): load() restores the open position
            trader2 = PaperTrader.load(Config(), out, starting_capital=500_000.0)
            # The restored open position is present
            positions_before = len(trader2.positions)
            # Trying to open the same signal again must NOT create a new position
            trader2._open(sig, NOW)
            self.assertEqual(len(trader2.positions), positions_before)  # no new position
            self.assertEqual(trader2._signal_registry.duplicates_prevented, 1)

    def test_signal_without_id_allows_entry(self):
        """Legacy signals with empty signal_id bypass the dedup check."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0, max_positions=5)
            sig = _make_sig(ask=20.0, lot=500)
            sig.signal_id = ""   # simulate legacy signal without ID
            trader._open(sig, NOW)
            self.assertEqual(len(trader.positions), 1)

    def test_registry_idempotent_on_double_persist(self):
        """Calling mark_consumed twice with the same signal_id does not duplicate records."""
        with tempfile.TemporaryDirectory() as d:
            reg = ConsumedSignalRegistry(Path(d), TODAY)
            sid = str(uuid.uuid4())
            reg.mark_consumed(sid, "X", "LONG", "t1", NOW, "v2.1")
            reg.mark_consumed(sid, "X", "LONG", "t1", NOW, "v2.1")
            raw = json.loads((Path(d) / "consumed_signals.json").read_text())
            matches = [r for r in raw["consumed"] if r["signal_id"] == sid]
            self.assertEqual(len(matches), 1)

    def test_concurrent_duplicate_attempts_create_one_trade(self):
        """Even when _open() is called twice in the same poll, only one trade opens.

        (In production the event loop is single-threaded; this test validates the
        is_consumed → open → mark_consumed sequence is correct.)
        """
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0, max_positions=5)
            sig = _make_sig(symbol="A", ask=20.0, lot=500)
            trader._open(sig, NOW)
            trader._open(sig, NOW)  # second call in same tick
            self.assertEqual(len(trader.positions), 1)

    def test_new_signal_lifecycle_after_old_one_fades(self):
        """A new signal_id (new lifecycle) can trade even if same underlying was traded before."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0, max_positions=5)
            sig_old = _make_sig(symbol="RELIANCE", ask=20.0, lot=500)
            sig_new = _make_sig(symbol="RELIANCE", ask=20.0, lot=500)  # RC-4: same price, diff lifecycle
            # signal_new has a different signal_id — it is a new lifecycle
            assert sig_old.signal_id != sig_new.signal_id
            trader._open(sig_old, NOW)
            trader._open(sig_new, NOW)
            self.assertEqual(len(trader.positions), 2)

    def test_rejected_signal_does_not_add_duplicate_trade_record(self):
        """When an entry is rejected, no trade record is created."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d), starting_capital=500_000.0)
            sig = _make_sig(ask=20.0, lot=500)
            trader._open(sig, NOW)  # first open succeeds
            trader._open(sig, NOW)  # second rejected
            trader._open(sig, NOW)  # third rejected
            self.assertEqual(len(trader.closed) + len(trader.positions), 1)

    def test_signal_id_stored_on_paper_position(self):
        """The signal_id must be stored on the PaperPosition for audit."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d))
            sig = _make_sig(ask=20.0, lot=500)
            trader._open(sig, NOW)
            self.assertEqual(len(trader.positions), 1)
            self.assertEqual(trader.positions[0].signal_id, sig.signal_id)

    def test_signal_id_in_journal_csv(self):
        """The signal_id must appear in the paper_journal.csv after close."""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            trader = _make_trader(out)
            sig = _make_sig(ask=20.0, lot=500)
            trader._open(sig, NOW)
            pos = trader.positions[0]
            pos.close(pos.profit_target_px, NOW, PaperOutcome.TARGET_HIT)
            trader.total_pnl_rs += pos.pnl_rs
            trader.capital += pos.cost_rs + pos.pnl_rs
            trader.closed.append(pos)
            trader.positions.remove(pos)
            trader.write(NOW, {}, [])
            import csv
            with open(out / "paper_journal.csv") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["signal_id"], sig.signal_id)

    def test_summary_includes_dedup_stats(self):
        """summary() must include signal_dedup stats for the dashboard."""
        with tempfile.TemporaryDirectory() as d:
            trader = _make_trader(Path(d))
            s = trader.summary(NOW, {}, [])
            self.assertIn("signal_dedup", s)
            self.assertIn("consumed_today", s["signal_dedup"])
            self.assertIn("duplicates_prevented", s["signal_dedup"])


if __name__ == "__main__":
    unittest.main()

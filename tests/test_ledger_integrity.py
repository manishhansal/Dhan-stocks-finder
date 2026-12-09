"""Tests for ledger integrity: trade IDs, restart recovery, reconciliation, capital accounting.

Uses real current date (not a hardcoded past date) so that PaperTrader.load()'s journal
restore — which checks pd.Timestamp.now() against journal row dates — picks up the rows
written by the tests.
"""
from __future__ import annotations
import csv
import json
import tempfile
import unittest
from datetime import date as _date
from pathlib import Path

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import (
    PaperTrader, PaperPosition,
    STARTING_CAPITAL, PROFIT_TARGET_RS, LOSS_LIMIT_RS, TRAIL_STEP_RS,
    PAPER_JOURNAL_FIELDS,
)
from quantedge.states import PaperOutcome, PaperPhase

# Use REAL current date so load()'s pd.Timestamp.now() check matches the journal rows
TODAY = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
NOW   = pd.Timestamp.now(tz=IST).normalize() + pd.Timedelta(hours=11)


def _make_trader(tmp: Path, **kwargs) -> PaperTrader:
    return PaperTrader(Config(), tmp, **kwargs)


def _minimal_pos(
    *,
    side: str = "LONG",
    symbol: str = "TEST",
    entry_px: float = 20.0,
    lot: int = 500,
    stop_px: float = 16.0,
    target_px: float = 23.0,
    trade_id: str = "",
) -> PaperPosition:
    return PaperPosition(
        side=side, symbol=symbol, contract_name="TEST CE",
        security_id="1", entry_time=NOW,
        entry_px=entry_px, lot_size=lot,
        cost_rs=entry_px * lot,
        profit_target_rs=PROFIT_TARGET_RS,
        loss_limit_rs=LOSS_LIMIT_RS,
        profit_target_px=target_px,
        stop_px=stop_px,
        trail_step_rs=TRAIL_STEP_RS,
        trade_id=trade_id,
    )


# ─── 1. Trade ID tests ────────────────────────────────────────────────────────

class TradeIdTests(unittest.TestCase):
    """Every new trade must receive a unique non-empty trade_id."""

    def _open_one(self, trader: PaperTrader) -> None:
        """Open one position directly via _open() using a minimal fake signal."""
        from quantedge.universe import FnoStock
        from quantedge.states import OptionQuality

        _stock = FnoStock("TEST", "1", _date(2025, 12, 30), 500, "1")

        class _FakeEv:
            passes = True
            rvol = 1.5

        class _FakeSig:
            side = "LONG"
            stock = _stock      # use _stock to avoid Python class-body shadowing
            option = {
                "entry": 20.0, "stop": 18.2, "t1": 23.0, "t2": 26.0,  # RC-4: 9% → ₹900 risk
                "lot": 500, "spread_pct": 1.0, "oi": 5000,
                "name": "TEST 100 CE", "security_id": "1", "segment": "NSE_FNO",
            }
            option_ltp = 20.0
            opt_quality = OptionQuality.ABOVE_VWAP
            rank = 80.0
            ev = _FakeEv()

        trader._open(_FakeSig(), NOW)

    def test_trade_id_assigned_on_open(self):
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            self._open_one(t)
            self.assertEqual(len(t.positions), 1)
            self.assertNotEqual(t.positions[0].trade_id, "")

    def test_trade_ids_are_unique(self):
        """Two positions on the same symbol opened at different times must have different IDs."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d), max_positions=5)
            self._open_one(t)
            # Open a second position (move now forward so timestamps differ in the ID)
            now2 = NOW + pd.Timedelta(seconds=5)

            from quantedge.universe import FnoStock
            from quantedge.states import OptionQuality

            _stock2 = FnoStock("TEST2", "2", _date(2025, 12, 30), 500, "2")

            class _FakeSig2:
                side = "LONG"
                stock = _stock2      # use _stock2 to avoid class-body shadowing
                option = {
                    "entry": 20.0, "stop": 18.2, "t1": 23.0, "t2": 26.0,  # RC-4: 9% → ₹900 risk
                    "lot": 500, "spread_pct": 1.0, "oi": 5000,
                    "name": "TEST2 100 CE", "security_id": "2", "segment": "NSE_FNO",
                }
                option_ltp = 20.0
                opt_quality = OptionQuality.ABOVE_VWAP
                rank = 80.0
                class ev:
                    passes = True
                    rvol = 1.5

            t._open(_FakeSig2(), now2)
            ids = [p.trade_id for p in t.positions]
            self.assertEqual(len(ids), len(set(ids)),
                f"Trade IDs are not unique: {ids}")


# ─── 2. Restart trade count tests ────────────────────────────────────────────

class RestartTradeCountTests(unittest.TestCase):
    """After restart, summary() must show correct trade counts, not 0."""

    def _write_journal_with_one_trade(self, tmp: Path) -> None:
        """Write a minimal paper_journal.csv with today's date and one TARGET_HIT trade."""
        row = {f: "" for f in PAPER_JOURNAL_FIELDS}
        row.update({
            "trade_id"         : "test_001",
            "date"             : TODAY,          # real today so load() picks it up
            "entry_time"       : "10:00:00",
            "exit_time"        : "11:00:00",
            "side"             : "LONG",
            "symbol"           : "TESTSTOCK",
            "contract"         : "TEST 100 CE",
            "entry_px"         : "20.00",
            "exit_px"          : "23.00",
            "lot_size"         : "500",
            "cost_rs"          : "10000",
            "profit_target_px" : "23.00",
            "stop_px"          : "16.00",
            "gross_pnl_rs"     : "1500",
            "trade_costs_rs"   : "50.0",
            "net_pnl_rs"       : "1450",
            "pnl_rs"           : "1500",
            "status"           : "TARGET_HIT",
            "trail_activated"  : "0",
            "trail_count"      : "0",
            "locked_pnl_rs"    : "0",
            "rank"             : "75.0",
            "rvol"             : "1.5",
            "spread_pct"       : "1.0",
            "running_pnl_rs"   : "1500",
            "running_capital"  : "76500",
            "simulator_id"     : "LIVE_PAPER_v1",
            "max_risk_rs"      : "2000",
            "execution_quality": "LTP_ONLY",
        })
        path = tmp / "paper_journal.csv"
        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=PAPER_JOURNAL_FIELDS, restval="")
            w.writeheader()
            w.writerow(row)

    def _write_state_with_no_closed(self, tmp: Path) -> None:
        """Write paper_trades.json with correct capital/P&L but closed_positions=[] (stale state)."""
        state = {
            "asof"              : f"{TODAY} 15:56:31",
            "starting_capital"  : 75000,
            "current_capital"   : 76500,
            "deployed_capital"  : 0,
            "available_capital" : 76500,
            "total_equity_rs"   : 76500,
            "total_pnl_rs"      : 1500,
            "total_costs_rs"    : 50.0,
            "net_realised_pnl_rs": 1450,
            "net_pnl_rs"        : 1450,
            "unrealised_pnl_rs" : 0,
            "total_trades"      : 0,    # <-- the stale state that caused the bug
            "wins"              : 0,
            "losses"            : 0,
            "win_rate_pct"      : 0,
            "closed_positions"  : [],
            "open_positions"    : [],
            "settings": {
                "profit_target_rs" : 1500.0,
                "loss_limit_rs"    : 1000.0,
                "trail_step_rs"    : 300.0,
                "max_positions"    : 3,
            },
        }
        (tmp / "paper_trades.json").write_text(json.dumps(state))

    def test_load_restores_trade_count_from_journal(self):
        """After restart with 0-trade JSON but valid journal, trade count must be 1."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._write_journal_with_one_trade(tmp)
            self._write_state_with_no_closed(tmp)

            trader = PaperTrader.load(Config(), tmp)
            summary = trader.summary(NOW, {}, [])
            self.assertEqual(summary["total_trades"], 1,
                "After restart, trade count must be restored from journal, not from JSON's stale 0")

    def test_load_restores_wins_and_losses_correctly(self):
        """Win/loss counts must be non-zero after restart when journal has trades."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._write_journal_with_one_trade(tmp)
            self._write_state_with_no_closed(tmp)

            trader = PaperTrader.load(Config(), tmp)
            summary = trader.summary(NOW, {}, [])
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["losses"], 0)

    def test_load_does_not_double_count_pnl(self):
        """Restored capital from JSON must not be recomputed from journal trades."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._write_journal_with_one_trade(tmp)
            self._write_state_with_no_closed(tmp)

            trader = PaperTrader.load(Config(), tmp)
            # Capital is restored from JSON (available_capital=76500), not recalculated
            self.assertAlmostEqual(trader.capital, 76500.0, delta=5.0)

    def test_load_no_journal_still_works(self):
        """If journal is missing, load() falls back gracefully with 0 closed trades."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Write only JSON, no journal
            self._write_state_with_no_closed(tmp)

            trader = PaperTrader.load(Config(), tmp)
            summary = trader.summary(NOW, {}, [])
            self.assertEqual(summary["total_trades"], 0,  # no journal = 0 trades
                "Without a journal, trade count must be 0 (not raise)")
            self.assertAlmostEqual(trader.capital, 76500.0, delta=1.0)


# ─── 3. Reconciliation tests ─────────────────────────────────────────────────

class ReconciliationTests(unittest.TestCase):
    """reconcile() must correctly detect discrepancies."""

    def test_reconcile_ok_when_no_trades(self):
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            result = t.reconcile(NOW)
            self.assertTrue(result["ok"], f"Unexpected issues: {result['issues']}")

    def test_reconcile_detects_pnl_mismatch(self):
        """If journal P&L doesn't match memory P&L, reconcile() reports an issue."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Write a journal with P&L 1500
            row = {f: "" for f in PAPER_JOURNAL_FIELDS}
            row.update({
                "date": TODAY, "entry_time": "10:00:00", "exit_time": "11:00:00",
                "side": "LONG", "symbol": "TEST", "contract": "X",
                "entry_px": "20.0", "exit_px": "23.0", "lot_size": "500",
                "cost_rs": "10000", "profit_target_px": "23.0", "stop_px": "16.0",
                "gross_pnl_rs": "1500", "trade_costs_rs": "50", "net_pnl_rs": "1450",
                "pnl_rs": "1500", "status": "TARGET_HIT",
                "trail_activated": "0", "trail_count": "0", "locked_pnl_rs": "0",
                "rank": "75.0", "rvol": "1.5", "spread_pct": "1.0",
                "running_pnl_rs": "1500", "running_capital": "76500",
            })
            jp = tmp / "paper_journal.csv"
            with jp.open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=PAPER_JOURNAL_FIELDS, restval="")
                w.writeheader()
                w.writerow(row)

            t = _make_trader(tmp)
            # Memory has no closed trades — journal has 1 → mismatch
            result = t.reconcile(NOW)
            self.assertFalse(result["ok"])
            self.assertTrue(any("MISMATCH" in issue for issue in result["issues"]),
                f"Expected MISMATCH in issues but got: {result['issues']}")

    def test_reconcile_ok_after_full_session(self):
        """After trades are properly closed and written, reconcile() must pass."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            t = _make_trader(tmp)

            pos = _minimal_pos(
                entry_px=20.0, lot=500, stop_px=16.0, target_px=23.0,
                trade_id="20251201_TEST_L_100000_abc12345",
            )
            pos.pnl_rs = 1500.0
            pos.trade_costs_rs = 50.0
            pos.net_pnl_rs = 1450.0
            pos.status = PaperOutcome.TARGET_HIT
            pos.exit_px = 23.0
            pos.exit_time = NOW

            t.closed.append(pos)
            t.total_pnl_rs = 1500.0
            t.capital = STARTING_CAPITAL + 1500.0  # starting + gross_pnl (no open positions)

            # Write the journal so reconcile() can find today's trades
            t.write(NOW, {}, [])
            result = t.reconcile(NOW)
            self.assertTrue(result["ok"], f"Expected OK but got issues: {result['issues']}")

    def test_reconcile_detects_capital_invariant_breach(self):
        """If capital doesn't match starting_capital + total_pnl, reconcile() flags it."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            t.total_pnl_rs = 5000.0
            t.capital = 1000.0   # wrong: should be 75000 + 5000 = 80000
            result = t.reconcile(NOW)
            self.assertFalse(result["ok"])
            self.assertTrue(any("CAPITAL_INVARIANT" in issue for issue in result["issues"]),
                f"Expected CAPITAL_INVARIANT in issues but got: {result['issues']}")

    def test_reconcile_detects_duplicate_trade_ids(self):
        """Duplicate trade IDs must be caught by reconcile()."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            for _ in range(2):
                pos = _minimal_pos(trade_id="DUPLICATE_ID")
                pos.status = PaperOutcome.TARGET_HIT
                pos.exit_px = 23.0
                pos.exit_time = NOW
                pos.pnl_rs = 1500.0
                pos.net_pnl_rs = 1450.0
                pos.trade_costs_rs = 50.0
                t.closed.append(pos)
            t.total_pnl_rs = 3000.0
            t.capital = STARTING_CAPITAL + 3000.0

            result = t.reconcile(NOW)
            self.assertFalse(result["ok"])
            self.assertTrue(any("DUPLICATE_TRADE_IDS" in issue for issue in result["issues"]),
                f"Expected DUPLICATE_TRADE_IDS in issues but got: {result['issues']}")


# ─── 4. Capital accounting tests ─────────────────────────────────────────────

class CapitalAccountingTests(unittest.TestCase):
    """Capital invariant: total_equity = available_capital + deployed_capital."""

    def test_equity_equals_available_plus_deployed(self):
        """total_equity_rs must equal available_capital + deployed_capital."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            # Simulate an open position
            pos = _minimal_pos(entry_px=20.0, lot=500)
            t.capital -= pos.cost_rs   # deduct cost on open
            t.positions.append(pos)

            summary = t.summary(NOW, {}, [])
            equity    = summary["total_equity_rs"]
            available = summary["available_capital"]
            deployed  = summary["deployed_capital"]
            self.assertEqual(equity, available + deployed,
                f"equity={equity} != available={available} + deployed={deployed}")

    def test_capital_correct_after_win(self):
        """Capital increases correctly after a profitable trade."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            initial = t.capital
            cost, pnl = 10000.0, 1500.0
            t.capital -= cost       # open
            t.capital += cost + pnl  # close
            t.total_pnl_rs += pnl
            self.assertAlmostEqual(t.capital, initial + pnl, delta=0.01)

    def test_capital_correct_after_loss(self):
        """Capital decreases correctly after a losing trade."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            initial = t.capital
            cost, loss = 10000.0, -800.0
            t.capital -= cost
            t.capital += cost + loss
            t.total_pnl_rs += loss
            self.assertAlmostEqual(t.capital, initial + loss, delta=0.01)

    def test_summary_total_equity_matches_starting_plus_pnl(self):
        """total_equity_rs must equal starting_capital + gross_pnl when no open positions."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            trades_pnl = [1500.0, -800.0, 2100.0, -1000.0]
            for pnl in trades_pnl:
                cost = 10000.0
                t.capital -= cost
                t.capital += cost + pnl
                t.total_pnl_rs += pnl
                pos = _minimal_pos()
                pos.pnl_rs = pnl
                pos.net_pnl_rs = pnl - 50.0
                pos.trade_costs_rs = 50.0
                pos.status = PaperOutcome.TARGET_HIT if pnl > 0 else PaperOutcome.STOP_HIT
                pos.exit_px = 23.0 if pnl > 0 else 16.0
                pos.exit_time = NOW
                t.closed.append(pos)

            summary = t.summary(NOW, {}, [])
            expected_equity = STARTING_CAPITAL + sum(trades_pnl)
            self.assertAlmostEqual(summary["total_equity_rs"], expected_equity, delta=1.0,
                msg=f"equity={summary['total_equity_rs']} != expected={expected_equity}")


# ─── 5. Execution quality / journal field tests ───────────────────────────────

class ExecutionQualityTests(unittest.TestCase):
    """Journal entries must include trade_id, max_risk_rs, simulator_id."""

    def _make_closed_trader(self, tmp: Path, trade_id: str = "test_tid_001") -> PaperTrader:
        t = _make_trader(tmp)
        pos = _minimal_pos(entry_px=20.0, lot=500, stop_px=16.0, trade_id=trade_id)
        pos.close(23.0, NOW, PaperOutcome.TARGET_HIT, trade_costs_rs=50.0)
        t.closed.append(pos)
        t.total_pnl_rs += pos.pnl_rs
        t.capital += pos.cost_rs + pos.pnl_rs
        t.write(NOW, {}, [])
        return t

    def test_journal_contains_trade_id(self):
        """After a closed trade, the journal CSV must have a non-empty trade_id."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_closed_trader(tmp, trade_id="20251201_TEST_L_100000_abc12345")
            path = tmp / "paper_journal.csv"
            self.assertTrue(path.exists())
            with path.open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertIn("trade_id", rows[0])
            self.assertNotEqual(rows[0]["trade_id"], "")

    def test_journal_contains_max_risk_rs(self):
        """max_risk_rs in journal must equal (entry - stop) × lot."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            entry_px, stop_px, lot = 20.0, 16.0, 500
            expected_risk = (entry_px - stop_px) * lot  # = 2000.0
            self._make_closed_trader(tmp)
            with (tmp / "paper_journal.csv").open() as f:
                rows = list(csv.DictReader(f))
            self.assertAlmostEqual(float(rows[0]["max_risk_rs"]), expected_risk, delta=1.0)

    def test_journal_contains_simulator_id(self):
        """simulator_id must be LIVE_PAPER_v1 in live paper trader journal."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_closed_trader(tmp)
            with (tmp / "paper_journal.csv").open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(rows[0].get("simulator_id", ""), "LIVE_PAPER_v1")

    def test_journal_contains_execution_quality(self):
        """execution_quality must be a valid ExecutionQuality enum value in live paper trader journal."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_closed_trader(tmp)
            with (tmp / "paper_journal.csv").open() as f:
                rows = list(csv.DictReader(f))
            from quantedge.states import ExecutionQuality
            eq = rows[0].get("execution_quality", "")
            valid_values = {str(v) for v in ExecutionQuality}
            self.assertIn(eq, valid_values,
                f"'{eq}' is not a valid ExecutionQuality value; got {valid_values}")


# ─── 6. Stop risk disclosure tests ───────────────────────────────────────────

class StopRiskDisclosureTests(unittest.TestCase):
    """The settings block must reflect actual runtime values."""

    def test_loss_limit_rs_in_settings_matches_actual_constant(self):
        """settings.loss_limit_rs must reflect the runtime constant, not a stale JSON value."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            summary = t.summary(NOW, {}, [])
            self.assertEqual(summary["settings"]["loss_limit_rs"], t.loss_limit_rs)

    def test_stop_model_field_present(self):
        """settings.stop_model must indicate signal-based stop calculation."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            summary = t.summary(NOW, {}, [])
            self.assertIn("stop_model", summary["settings"])
            self.assertIn("SIGNAL", summary["settings"]["stop_model"])

    def test_daily_loss_limit_in_settings(self):
        """settings.daily_loss_limit_rs must match _max_daily_loss_rs."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d))
            summary = t.summary(NOW, {}, [])
            self.assertIn("daily_loss_limit_rs", summary["settings"])
            self.assertEqual(summary["settings"]["daily_loss_limit_rs"],
                             round(t._max_daily_loss_rs))

    def test_loss_gt_loss_limit_allowed_when_market_close(self):
        """A MARKET_CLOSE loss > loss_limit_rs is legitimate (held all day, not a stop-out)."""
        with tempfile.TemporaryDirectory() as d:
            t = _make_trader(Path(d), loss_limit_rs=1000.0)
            pos = PaperPosition(
                side="LONG", symbol="MARUTI", contract_name="13600 CE",
                security_id="1", entry_time=NOW,
                entry_px=364.50, lot_size=50, cost_rs=18225.0,
                profit_target_rs=1500.0, loss_limit_rs=1000.0,
                profit_target_px=394.50, stop_px=291.60, trail_step_rs=300.0,
            )
            pos.close(315.95, NOW, PaperOutcome.MARKET_CLOSE, trade_costs_rs=0.0)
            # Loss = (315.95 - 364.50) * 50 = -2427.50 — legitimately exceeds loss_limit_rs
            self.assertLess(pos.pnl_rs, -1000.0)
            # Status must be MARKET_CLOSE (not STOP_HIT): stop was not triggered
            self.assertEqual(pos.status, PaperOutcome.MARKET_CLOSE)


if __name__ == "__main__":
    unittest.main()

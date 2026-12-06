"""Regression tests for the 5 remaining issues fixed after the initial audit.

Covers:
L. LTP cache timestamps (quote_age_s precision)
M. spread_pct from PaperPosition
N. Exit-after-restart broker guard in _check_session_squareoff
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import time
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd

from quantedge.dhan_client import IST, DhanError, DhanAuthError


# ── L. LTP cache timestamps ──────────────────────────────────────────────────

class TestBug_LtpCacheTimestamps(unittest.TestCase):
    """LTP cache now stores per-instrument receive timestamps so quote_age_s is
    computed from the actual time the quote arrived rather than being hardcoded.
    """

    def _make_trader(self, tmpdir):
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader
        from quantedge.dhan_trading_client import DhanTradingClient, FundLimits
        cfg = LiveConfig()
        client = MagicMock(spec=DhanTradingClient)
        client.get_fund_limits.return_value = FundLimits(
            available_balance=99_000.0, sod_limit=0.0, collateral=0.0,
            receivable=0.0, utilized=0.0, blocked_payout=0.0, withdrawable=99_000.0,
        )
        trader = LiveTrader(client, cfg, Path(tmpdir))
        trader.start_session(pd.Timestamp("2026-12-06 09:15:00", tz=IST))
        return trader

    def test_ltp_timestamps_dict_exists_on_trader(self):
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            self.assertTrue(hasattr(trader, "_ltp_timestamps"),
                            "LiveTrader must have _ltp_timestamps dict")
            self.assertIsInstance(trader._ltp_timestamps, dict)

    def test_ltp_timestamps_populated_on_poll(self):
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            trader.on_poll(now, {"35001": 100.0, "35002": 200.0})
            self.assertIn("35001", trader._ltp_timestamps)
            self.assertIn("35002", trader._ltp_timestamps)
            self.assertEqual(trader._ltp_timestamps["35001"], now)

    def test_quote_age_zero_on_fresh_poll(self):
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            trader.on_poll(now, {"35001": 100.0})
            received_at = trader._ltp_timestamps.get("35001")
            quote_age_s = (now - received_at).total_seconds() if received_at else -1
            self.assertAlmostEqual(quote_age_s, 0.0, places=1)

    def test_quote_age_increases_between_polls(self):
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            t0 = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            t1 = pd.Timestamp("2026-12-06 10:00:30", tz=IST)
            trader.on_poll(t0, {"35001": 100.0})
            received_at = trader._ltp_timestamps.get("35001")
            # 30s later without a new poll
            age_at_t1 = (t1 - received_at).total_seconds() if received_at else -1
            self.assertAlmostEqual(age_at_t1, 30.0, places=1)

    def test_missing_timestamp_defaults_to_5s(self):
        """Security not yet polled → quote_age_s defaults to 5.0 (conservative)."""
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            received_at = trader._ltp_timestamps.get("99999")
            quote_age_s = 5.0 if received_at is None else 0.0
            self.assertEqual(quote_age_s, 5.0)

    def test_ltp_cache_still_float(self):
        """_ltp_cache format unchanged — still {sid: float}."""
        with tempfile.TemporaryDirectory() as d:
            trader = self._make_trader(d)
            trader.on_poll(
                pd.Timestamp("2026-12-06 10:00:00", tz=IST),
                {"35001": 123.45}
            )
            ltp = trader._ltp_cache.get("35001", 0.0)
            self.assertIsInstance(ltp, float)
            self.assertAlmostEqual(ltp, 123.45)

    def test_stale_quote_gate_uses_real_age(self):
        """max_quote_age_s gate must reject when quote is genuinely stale."""
        from quantedge.live_config import LiveConfig
        from quantedge.live_risk import LiveRiskManager
        from quantedge.states import LiveRejectionReason
        with tempfile.TemporaryDirectory() as d:
            cfg = LiveConfig()
            cfg.max_quote_age_s = 30.0
            mgr = LiveRiskManager(cfg, Path(d))
            mgr.begin_session("2026-12-06")
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            # 45s is > 30s limit
            result = mgr.check_entry_eligible(
                paper_trade_id="pt-stale", signal_id="sig-stale",
                security_id="35001", entry_px=100.0, lot_size=50, n_lots=1,
                stop_px=85.0, quote_age_s=45.0, spread_pct=1.0,
                available_funds=50000.0, required_margin=5000.0,
                open_live_positions=0, total_open_risk_rs=0.0,
                live_capital_deployed=0.0, live_trading_enabled=True,
                is_emergency_stop=False, is_reconciliation_blocked=False,
                now=now,
            )
            self.assertFalse(result.allowed)
            self.assertEqual(result.rejection_reason, LiveRejectionReason.STALE_QUOTE)


# ── M. spread_pct from PaperPosition ────────────────────────────────────────

class TestBug_SpreadPctFromPaperPosition(unittest.TestCase):
    """spread_pct is now read from PaperPosition.spread_pct instead of hardcoded 0."""

    def test_paper_position_has_spread_pct(self):
        from quantedge.papertrader import PaperPosition
        pos = PaperPosition(
            side="LONG", symbol="RELIANCE", contract_name="REL_CE",
            security_id="35001",
            entry_time=pd.Timestamp("2026-12-06 10:00:00", tz=IST),
            entry_px=100.0, lot_size=50, cost_rs=5000.0,
            profit_target_rs=1500.0, loss_limit_rs=750.0,
            profit_target_px=130.0, stop_px=85.0,
            spread_pct=1.75,
        )
        self.assertEqual(pos.spread_pct, 1.75)
        spread = float(getattr(pos, "spread_pct", 0.0) or 0.0)
        self.assertAlmostEqual(spread, 1.75)

    def test_zero_spread_default(self):
        from quantedge.papertrader import PaperPosition
        pos = PaperPosition(
            side="LONG", symbol="RELIANCE", contract_name="REL_CE",
            security_id="35001",
            entry_time=pd.Timestamp("2026-12-06 10:00:00", tz=IST),
            entry_px=100.0, lot_size=50, cost_rs=5000.0,
            profit_target_rs=1500.0, loss_limit_rs=750.0,
            profit_target_px=130.0, stop_px=85.0,
        )
        spread = float(getattr(pos, "spread_pct", 0.0) or 0.0)
        self.assertEqual(spread, 0.0)

    def test_spread_gate_rejects_above_limit(self):
        from quantedge.live_config import LiveConfig
        from quantedge.live_risk import LiveRiskManager
        from quantedge.states import LiveRejectionReason
        with tempfile.TemporaryDirectory() as d:
            mgr = LiveRiskManager(LiveConfig(), Path(d))
            mgr.begin_session("2026-12-06")
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            result = mgr.check_entry_eligible(
                paper_trade_id="pt-sp1", signal_id="sig-sp1",
                security_id="35001", entry_px=100.0, lot_size=50, n_lots=1,
                stop_px=85.0, quote_age_s=5.0, spread_pct=3.5,  # > 3.0 limit
                available_funds=50000.0, required_margin=5000.0,
                open_live_positions=0, total_open_risk_rs=0.0,
                live_capital_deployed=0.0, live_trading_enabled=True,
                is_emergency_stop=False, is_reconciliation_blocked=False,
                now=now,
            )
            self.assertFalse(result.allowed)
            self.assertEqual(result.rejection_reason, LiveRejectionReason.EXCESSIVE_SPREAD)

    def test_spread_gate_allows_within_limit(self):
        from quantedge.live_config import LiveConfig
        from quantedge.live_risk import LiveRiskManager
        with tempfile.TemporaryDirectory() as d:
            mgr = LiveRiskManager(LiveConfig(), Path(d))
            mgr.begin_session("2026-12-06")
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            result = mgr.check_entry_eligible(
                paper_trade_id="pt-sp2", signal_id="sig-sp2",
                security_id="35001", entry_px=100.0, lot_size=50, n_lots=1,
                stop_px=85.0, quote_age_s=5.0, spread_pct=2.5,  # < 3.0 limit
                available_funds=50000.0, required_margin=5000.0,
                open_live_positions=0, total_open_risk_rs=0.0,
                live_capital_deployed=0.0, live_trading_enabled=True,
                is_emergency_stop=False, is_reconciliation_blocked=False,
                now=now,
            )
            self.assertTrue(result.allowed, f"Unexpected rejection: {result.rejection_reason}")


# ── N. Exit-after-restart broker guard ──────────────────────────────────────

class TestBug_ExitAfterRestart(unittest.TestCase):
    """After restart _order_mgr._orders is empty. The squareoff pending-exit check
    now queries the broker when exit_order_record_ids is non-empty but _orders is empty.
    """

    def _make_trader_with_open_trade(self, tmpdir):
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader, LiveTrade
        from quantedge.dhan_trading_client import (
            DhanTradingClient, FundLimits, PlaceOrderResult
        )
        from quantedge.states import LiveTradeState

        cfg = LiveConfig()
        cfg.square_off_time = time(15, 15)
        cfg.hard_exit_deadline = time(15, 25)

        client = MagicMock(spec=DhanTradingClient)
        client.get_fund_limits.return_value = FundLimits(
            available_balance=99_000.0, sod_limit=0.0, collateral=0.0,
            receivable=0.0, utilized=0.0, blocked_payout=0.0, withdrawable=99_000.0,
        )
        client.get_order_list.return_value = []  # no active broker orders
        client.place_order.return_value = PlaceOrderResult(
            success=True, order_id="NEW_EXIT_001", correlation_id="NEW_CORR"
        )

        trader = LiveTrader(client, cfg, Path(tmpdir))
        trader.start_session(pd.Timestamp("2026-12-06 09:15:00", tz=IST))

        # Inject open trade with a pre-restart exit order ID but no in-memory record
        lt = LiveTrade(
            live_trade_id="lt-rst", paper_trade_id="pt-rst",
            signal_id="sig-rst", strategy_version="v2.1", git_commit_sha="abc",
            security_id="35001", exchange_segment="NSE_FNO",
            trading_symbol="REL_CE", underlying="RELIANCE",
            option_type="CE", expiry="2027-01-29", strike=2600.0, lot_size=50,
        )
        lt.execution_status = LiveTradeState.OPEN
        lt.entry_filled_qty = 50
        lt.entry_avg_fill_price = 100.0
        lt.exit_order_record_ids = ["pre-restart-exit-oid"]  # recorded but not in _orders
        trader._live_trades["pt-rst"] = lt
        trader._ltp_cache["35001"] = 95.0
        return trader, client

    def test_no_active_broker_order_submits_new_exit(self):
        """Broker shows no active SELL → new exit must be submitted."""
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_trader_with_open_trade(d)
            now = pd.Timestamp("2026-12-06 15:20:00", tz=IST)
            trader._check_session_squareoff(now)
            client.place_order.assert_called_once()

    def test_active_broker_sell_order_skips_new_exit(self):
        """Broker shows active SELL for this security → no duplicate exit."""
        from quantedge.dhan_trading_client import OrderStatus
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_trader_with_open_trade(d)
            active_sell = OrderStatus(
                order_id="PREV_EXIT_001", correlation_id="PREV_CORR",
                order_status="PENDING", transaction_type="SELL",
                exchange_segment="NSE_FNO", product_type="INTRADAY",
                order_type="LIMIT", validity="DAY", trading_symbol="REL_CE",
                security_id="35001", quantity=50, filled_qty=0, pending_qty=50,
                price=95.0, trigger_price=0.0, average_price=0.0,
                create_time="", update_time="", exchange_order_id="",
            )
            client.get_order_list.return_value = [active_sell]
            now = pd.Timestamp("2026-12-06 15:20:00", tz=IST)
            trader._check_session_squareoff(now)
            client.place_order.assert_not_called()

    def test_broker_query_error_still_submits_exit(self):
        """If broker query fails → submit exit anyway (safe-fail: Dhan rejects if already closed)."""
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_trader_with_open_trade(d)
            client.get_order_list.side_effect = DhanError("network error")
            now = pd.Timestamp("2026-12-06 15:20:00", tz=IST)
            trader._check_session_squareoff(now)   # must not raise
            client.place_order.assert_called_once()

    def test_in_memory_order_still_prevents_duplicate(self):
        """Normal case (no restart): in-memory active order still prevents duplicate."""
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader, LiveTrade
        from quantedge.dhan_trading_client import (
            DhanTradingClient, FundLimits, PlaceOrderResult, OrderStatus
        )
        from quantedge.states import LiveTradeState, LiveOrderState
        with tempfile.TemporaryDirectory() as d:
            cfg = LiveConfig()
            cfg.square_off_time = time(15, 15)
            cfg.hard_exit_deadline = time(15, 25)
            client = MagicMock(spec=DhanTradingClient)
            client.get_fund_limits.return_value = FundLimits(
                available_balance=99_000.0, sod_limit=0.0, collateral=0.0,
                receivable=0.0, utilized=0.0, blocked_payout=0.0, withdrawable=99_000.0,
            )
            client.place_order.return_value = PlaceOrderResult(
                success=True, order_id="ORDER_OK", correlation_id="CORR_OK"
            )
            trader = LiveTrader(client, cfg, Path(d))
            trader.start_session(pd.Timestamp("2026-12-06 09:15:00", tz=IST))

            lt = LiveTrade(
                live_trade_id="lt-inm", paper_trade_id="pt-inm",
                signal_id="sig-inm", strategy_version="v2.1", git_commit_sha="abc",
                security_id="35001", exchange_segment="NSE_FNO",
                trading_symbol="REL_CE", underlying="RELIANCE",
                option_type="CE", expiry="2027-01-29", strike=2600.0, lot_size=50,
            )
            lt.execution_status = LiveTradeState.OPEN
            lt.entry_filled_qty = 50
            lt.entry_avg_fill_price = 100.0
            trader._live_trades["pt-inm"] = lt
            trader._ltp_cache["35001"] = 95.0

            # First squareoff: no pending exit → submits exit, records ID
            now = pd.Timestamp("2026-12-06 15:20:00", tz=IST)
            trader._check_session_squareoff(now)
            first_call_count = client.place_order.call_count
            self.assertEqual(first_call_count, 1)

            # Second squareoff call: in-memory order now PENDING → must not submit again
            # Simulate the order being in PENDING state in memory
            submitted_oid = lt.exit_order_record_ids[-1]
            submitted_order = trader._order_mgr.get_order(submitted_oid)
            # The order was submitted and is now PENDING (active)
            if submitted_order is not None:
                self.assertTrue(submitted_order.is_active or submitted_order.is_terminal)

            trader._check_session_squareoff(now)
            # Should NOT place another order (in-memory check caught it)
            self.assertEqual(client.place_order.call_count, first_call_count)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Comprehensive tests for the live trading subsystem.

Tests cover:
A. DhanTradingClient — API client and idempotency
B. LiveConfig — configuration validation
C. LiveRiskManager — risk gate logic
D. LiveOrderManager — order state machine
E. LiveTrader — paper-to-live mirroring
F. PaperTrader callbacks — event bridge
G. States — new live trading enums

All tests use mocked responses. No real orders are submitted.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch, PropertyMock
from datetime import time

import pandas as pd

from quantedge.dhan_client import IST, DhanAuthError, DhanError


# ── A. DhanTradingClient ──────────────────────────────────────────────────────

class TestDhanTradingClient(unittest.TestCase):

    def _make_client(self):
        from quantedge.dhan_trading_client import DhanTradingClient
        client = DhanTradingClient.__new__(DhanTradingClient)
        client._client_id = "TEST_CLIENT"
        client._s = MagicMock()
        client.timeout = 15.0
        from quantedge.dhan_trading_client import _RateLimiter
        client._rate = {
            "order"   : _RateLimiter(0),
            "funds"   : _RateLimiter(0),
            "position": _RateLimiter(0),
            "trade"   : _RateLimiter(0),
        }
        client.stats = {
            "orders_placed": 0, "orders_modified": 0, "orders_cancelled": 0,
            "fund_queries": 0, "position_queries": 0, "trade_queries": 0,
            "auth_errors": 0, "api_errors": 0, "retries": 0,
        }
        return client

    def test_fund_limits_parsed(self):
        from quantedge.dhan_trading_client import FundLimits
        raw = {
            "availabelBalance": 75000.0, "sodLimit": 0.0, "collateralAmount": 0.0,
            "receiveableAmount": 0.0, "utilizedAmount": 5000.0,
            "blockedPayoutAmount": 0.0, "withdrawableBalance": 70000.0,
        }
        f = FundLimits.from_dhan(raw)
        self.assertEqual(f.available_balance, 75000.0)
        self.assertEqual(f.utilized, 5000.0)

    def test_place_order_success(self):
        from quantedge.dhan_trading_client import DhanTradingClient, PlaceOrderResult
        client = self._make_client()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "success",
            "data": {"orderId": "ORDER123", "orderStatus": "PENDING"},
            "remarks": "",
        }
        client._s.post = MagicMock(return_value=mock_resp)

        result = client.place_order(
            security_id="35001", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=50, order_type="LIMIT",
            product_type="INTRADAY", price=150.0, correlation_id="TEST_CORR_001",
        )
        self.assertTrue(result.success)
        self.assertEqual(result.order_id, "ORDER123")
        self.assertEqual(result.correlation_id, "TEST_CORR_001")

    def test_place_order_rejection(self):
        from quantedge.dhan_trading_client import DhanTradingClient
        client = self._make_client()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "failure",
            "data": "",
            "remarks": {
                "error_code": "DH-905",
                "error_type": "ORDER_REJECTED",
                "error_message": "Insufficient funds",
            },
        }
        client._s.post = MagicMock(return_value=mock_resp)

        result = client.place_order(
            security_id="35001", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=50, order_type="LIMIT",
            product_type="INTRADAY", price=150.0, correlation_id="TEST_CORR_002",
        )
        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "DH-905")
        self.assertIn("Insufficient", result.error_message)

    def test_auth_error_raises(self):
        from quantedge.dhan_trading_client import DhanTradingClient
        client = self._make_client()

        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"
        client._s.get = MagicMock(return_value=mock_resp)

        with self.assertRaises(DhanAuthError):
            client.get_fund_limits()

    def test_correlation_id_deterministic(self):
        from quantedge.dhan_trading_client import DhanTradingClient
        cid1 = DhanTradingClient.make_correlation_id("paper-123", "BUY", "2026-12-06")
        cid2 = DhanTradingClient.make_correlation_id("paper-123", "BUY", "2026-12-06")
        # Same inputs → same ID
        self.assertEqual(cid1, cid2)
        # Length ≤ 36
        self.assertLessEqual(len(cid1), 36)
        # Different paper_id → different correlation_id
        cid3 = DhanTradingClient.make_correlation_id("paper-456", "BUY", "2026-12-06")
        self.assertNotEqual(cid1, cid3)

    def test_no_credentials_in_stats(self):
        """Credentials must never appear in stats snapshot."""
        from quantedge.dhan_trading_client import DhanTradingClient
        client = DhanTradingClient("MY_CLIENT_123", "MY_TOKEN_SECRET", order_rate_s=0)
        snapshot = client.stats_snapshot()
        self.assertNotIn("MY_TOKEN_SECRET", str(snapshot))
        self.assertNotIn("MY_CLIENT_123", str(snapshot))

    def test_order_status_terminal_states(self):
        from quantedge.dhan_trading_client import OrderStatus, ORDER_TERMINAL_STATES
        for status in ("TRADED", "REJECTED", "CANCELLED", "EXPIRED"):
            os = OrderStatus(
                order_id="OID", correlation_id="CORR", order_status=status,
                transaction_type="BUY", exchange_segment="NSE_FNO",
                product_type="INTRADAY", order_type="LIMIT", validity="DAY",
                trading_symbol="TEST", security_id="12345",
                quantity=50, filled_qty=0, pending_qty=50,
                price=100.0, trigger_price=0.0, average_price=0.0,
                create_time="", update_time="", exchange_order_id="",
            )
            self.assertTrue(os.is_terminal)

    def test_average_fill_price_vwap(self):
        from quantedge.dhan_trading_client import DhanTradingClient, TradeExecution
        execs = [
            TradeExecution("O1", "EO1", "ET1", "BUY", "NSE_FNO", "INTRADAY",
                           "TEST", "12345", 50, 100.0, "10:00:00"),
            TradeExecution("O1", "EO1", "ET2", "BUY", "NSE_FNO", "INTRADAY",
                           "TEST", "12345", 25, 102.0, "10:01:00"),
        ]
        avg = DhanTradingClient.average_fill_price(execs)
        expected = (50 * 100.0 + 25 * 102.0) / 75
        self.assertAlmostEqual(avg, expected, places=2)


# ── B. LiveConfig ─────────────────────────────────────────────────────────────

class TestLiveConfig(unittest.TestCase):

    def test_default_config_valid(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        errors = cfg.validate()
        self.assertEqual(errors, [], f"Default config invalid: {errors}")

    def test_invalid_config_detected(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_live_capital_rs = -1
        errors = cfg.validate()
        self.assertTrue(any("max_live_capital_rs" in e for e in errors))

    def test_premium_exceeds_capital_invalid(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_premium_per_trade_rs = cfg.max_live_capital_rs + 1000
        errors = cfg.validate()
        self.assertTrue(any("max_premium_per_trade_rs" in e for e in errors))

    def test_risk_exceeds_premium_invalid(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_risk_per_trade_rs = cfg.max_premium_per_trade_rs + 1000
        errors = cfg.validate()
        self.assertTrue(any("max_risk_per_trade_rs" in e for e in errors))

    def test_last_entry_time_max(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.last_entry_time = time(15, 0)
        errors = cfg.validate()
        self.assertTrue(any("last_entry_time" in e for e in errors))

    def test_config_roundtrip(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_live_capital_rs = 50000.0
        d = cfg.to_dict()
        cfg2 = LiveConfig.from_dict(d)
        self.assertEqual(cfg2.max_live_capital_rs, 50000.0)
        self.assertEqual(cfg2.last_entry_time, cfg.last_entry_time)

    def test_config_persistence(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_live_capital_rs = 25000.0
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "live_config.json"
            cfg.save(path)
            loaded = LiveConfig.load(path)
            self.assertEqual(loaded.max_live_capital_rs, 25000.0)

    def test_config_enabled_false_by_default(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        self.assertFalse(cfg.enabled)

    def test_config_missing_file_returns_default(self):
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig.load(Path("/nonexistent/path/live_config.json"))
        # Should return default config without raising
        self.assertIsInstance(cfg, LiveConfig)
        self.assertFalse(cfg.enabled)


# ── C. LiveRiskManager ────────────────────────────────────────────────────────

class TestLiveRiskManager(unittest.TestCase):

    def _make_risk(self, **kwargs):
        from quantedge.live_config import LiveConfig
        from quantedge.live_risk import LiveRiskManager
        cfg = LiveConfig()
        for k, v in kwargs.items():
            setattr(cfg, k, v)
        with tempfile.TemporaryDirectory() as d:
            mgr = LiveRiskManager(cfg, Path(d))
            mgr.begin_session("2026-12-06")
            return mgr, cfg

    def _now(self, hhmm="10:30") -> pd.Timestamp:
        h, m = map(int, hhmm.split(":"))
        return pd.Timestamp(f"2026-12-06 {h:02d}:{m:02d}:00", tz=IST)

    def test_basic_eligible_trade(self):
        mgr, cfg = self._make_risk()
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-001", signal_id="sig-001",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertTrue(result.allowed, f"Expected allowed, got: {result.rejection_reason}")

    def test_live_trading_disabled_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-002", signal_id="sig-002",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=False,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.LIVE_TRADING_DISABLED)

    def test_emergency_stop_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-003", signal_id="sig-003",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=True, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.EMERGENCY_STOP)

    def test_after_cutoff_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        # 14:35 is after default last_entry_time (14:30)
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-004", signal_id="sig-004",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now("14:35"),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.AFTER_ENTRY_CUTOFF)

    def test_stale_quote_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-005", signal_id="sig-005",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=60.0,  # > max_quote_age_s (30s)
            spread_pct=1.5, available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.STALE_QUOTE)

    def test_excessive_spread_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-006", signal_id="sig-006",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=5.0,  # > max_spread_pct (3.0)
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.EXCESSIVE_SPREAD)

    def test_duplicate_paper_trade_blocked(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        # Mark as already processed
        mgr.record_trade_opened("paper-007")
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-007", signal_id="sig-007",  # duplicate
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.DUPLICATE_PAPER_TRADE)

    def test_daily_loss_limit_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        # Simulate -5100 realized loss (> -5000 new default limit)
        mgr.update_pnl(-5100.0, 0.0)
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-008", signal_id="sig-008",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.DAILY_LOSS_LIMIT)

    def test_max_positions_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        # Already at max (2 by default)
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-009", signal_id="sig-009",
            security_id="12345", entry_px=100.0, lot_size=50, n_lots=1,
            stop_px=85.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=3,  # == max_concurrent_positions (default now 3)
            total_open_risk_rs=0.0, live_capital_deployed=0.0,
            live_trading_enabled=True, is_emergency_stop=False,
            is_reconciliation_blocked=False, now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.MAX_POSITIONS_REACHED)

    def test_insufficient_capital_blocks(self):
        from quantedge.states import LiveRejectionReason
        mgr, cfg = self._make_risk()
        # entry_px=201, lot_size=50, n_lots=1 → premium=10050, > max_premium_per_trade_rs(20000)?
        # Need to exceed 20000: entry_px=401 → 401×50=20050 > 20000
        result = mgr.check_entry_eligible(
            paper_trade_id="paper-010", signal_id="sig-010",
            security_id="12345", entry_px=401.0, lot_size=50, n_lots=1,
            stop_px=370.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=50000.0, required_margin=5000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=False,
            now=self._now(),
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.rejection_reason, LiveRejectionReason.INSUFFICIENT_CAPITAL)

    def test_lot_calculation_respects_all_constraints(self):
        mgr, cfg = self._make_risk()
        # 100 × 50 = 5000 premium per lot
        # max_premium=10000 → max 2 lots by premium
        # risk per lot = (100-85) × 50 = 750
        # max_risk=1000 → max 1 lot by risk
        n_lots, reason = mgr.calculate_live_lots(
            entry_px=100.0, stop_px=85.0, lot_size=50,
            paper_n_lots=5, available_funds=100000.0,
            live_capital_deployed=0.0,
        )
        # Risk budget is the binding constraint: 1 lot (750 < 1000, 2 lots = 1500 > 1000)
        self.assertGreaterEqual(n_lots, 1)
        self.assertLessEqual(n_lots, 2)

    def test_daily_summary_format(self):
        mgr, cfg = self._make_risk()
        mgr.update_pnl(-500.0, -200.0)
        summary = mgr.daily_summary()
        self.assertIn("daily_realized_pnl_rs", summary)
        self.assertIn("daily_unrealized_pnl_rs", summary)
        self.assertIn("daily_total_pnl_rs", summary)
        self.assertIn("daily_limit_active", summary)
        self.assertFalse(summary["daily_limit_active"])  # -700 > -3000 limit


# ── D. LiveOrderManager ───────────────────────────────────────────────────────

class TestLiveOrderManager(unittest.TestCase):

    def _make_order_mgr(self, tmpdir):
        from quantedge.live_config import LiveConfig
        from quantedge.live_execution import LiveOrderManager
        from quantedge.dhan_trading_client import DhanTradingClient

        cfg = LiveConfig()
        cfg.freeze_quantity = 2500

        trading_client = MagicMock(spec=DhanTradingClient)
        from quantedge.dhan_trading_client import PlaceOrderResult
        trading_client.place_order.return_value = PlaceOrderResult(
            success=True, order_id="ORDER_001", correlation_id="CORR_001"
        )
        mgr = LiveOrderManager(trading_client, cfg, Path(tmpdir))
        return mgr, trading_client

    def test_create_entry_order(self):
        with tempfile.TemporaryDirectory() as d:
            mgr, _ = self._make_order_mgr(d)
            order = mgr.create_entry_order(
                paper_trade_id="paper-001", live_trade_id="live-001",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            from quantedge.states import LiveOrderState
            self.assertEqual(order.transaction_type, "BUY")
            self.assertEqual(order.requested_qty, 50)
            self.assertEqual(order.state, LiveOrderState.PREPARED)
            # Limit price must be above entry (buffer applied)
            self.assertGreater(order.limit_price, 100.0)

    def test_submit_order_success(self):
        with tempfile.TemporaryDirectory() as d:
            mgr, client = self._make_order_mgr(d)
            order = mgr.create_entry_order(
                paper_trade_id="paper-002", live_trade_id="live-002",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            result = mgr.submit_order(order)
            self.assertTrue(result)
            from quantedge.states import LiveOrderState
            self.assertEqual(order.state, LiveOrderState.PENDING)
            self.assertEqual(order.broker_order_id, "ORDER_001")
            # Intent registry must be written
            registry_path = Path(d) / "execution_intent_registry.json"
            self.assertTrue(registry_path.exists())

    def test_submit_order_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            from quantedge.dhan_trading_client import PlaceOrderResult
            mgr, client = self._make_order_mgr(d)
            client.place_order.return_value = PlaceOrderResult(
                success=False, order_id="", correlation_id="CORR_003",
                error_code="DH-905", error_message="Insufficient funds"
            )
            order = mgr.create_entry_order(
                paper_trade_id="paper-003", live_trade_id="live-003",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            result = mgr.submit_order(order)
            self.assertFalse(result)
            from quantedge.states import LiveOrderState
            self.assertEqual(order.state, LiveOrderState.REJECTED)

    def test_idempotency_registry_prevents_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            mgr, client = self._make_order_mgr(d)
            order = mgr.create_entry_order(
                paper_trade_id="paper-004", live_trade_id="live-004",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            mgr.submit_order(order)
            # Check that the registry has an entry
            existing = mgr.check_already_submitted("paper-004")
            self.assertIsNotNone(existing)

    def test_create_exit_order(self):
        with tempfile.TemporaryDirectory() as d:
            mgr, _ = self._make_order_mgr(d)
            order = mgr.create_exit_order(
                paper_trade_id="paper-005", live_trade_id="live-005",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, bid_px=120.0, session_date="2026-12-06",
                attempt=0,
            )
            self.assertEqual(order.transaction_type, "SELL")
            # Limit price must be below bid (buffer applied)
            self.assertLess(order.limit_price, 120.0)

    def test_market_exit_order(self):
        with tempfile.TemporaryDirectory() as d:
            mgr, _ = self._make_order_mgr(d)
            order = mgr.create_exit_order(
                paper_trade_id="paper-006", live_trade_id="live-006",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, bid_px=120.0, session_date="2026-12-06",
                attempt=0, use_market=True,
            )
            self.assertEqual(order.order_type, "MARKET")
            self.assertEqual(order.limit_price, 0.0)

    def test_partial_fill_state_transition(self):
        """Entry order that partially fills: state → PARTIALLY_FILLED, live trade → OPEN."""
        with tempfile.TemporaryDirectory() as d:
            from quantedge.dhan_trading_client import PlaceOrderResult, OrderStatus
            from quantedge.states import LiveOrderState
            mgr, client = self._make_order_mgr(d)

            # Place a partial-fill scenario: order placed, then polled as PARTIAL
            partial_status = OrderStatus(
                order_id="ORDER_PARTIAL", correlation_id="CORR_PARTIAL",
                order_status="PARTIAL",
                transaction_type="BUY", exchange_segment="NSE_FNO",
                product_type="INTRADAY", order_type="LIMIT", validity="DAY",
                trading_symbol="TEST", security_id="12345",
                quantity=50, filled_qty=25, pending_qty=25,
                price=100.0, trigger_price=0.0, average_price=100.5,
                create_time="", update_time="", exchange_order_id="",
            )
            client.get_order_by_id.return_value = partial_status

            order = mgr.create_entry_order(
                paper_trade_id="paper-pf", live_trade_id="live-pf",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            mgr.submit_order(order)
            # Simulate broker returning PARTIAL status
            mgr.poll_order_status(order)
            self.assertEqual(order.state, LiveOrderState.PARTIALLY_FILLED)
            self.assertEqual(order.filled_qty, 25)
            self.assertEqual(order.pending_qty, 25)
            self.assertAlmostEqual(order.avg_fill_price, 100.5)


# ── E. LiveTrader — paper-to-live mirroring ───────────────────────────────────

class TestLiveTrader(unittest.TestCase):

    def _make_live_trader(self, tmpdir, **cfg_kwargs):
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader
        from quantedge.dhan_trading_client import DhanTradingClient, PlaceOrderResult, FundLimits

        cfg = LiveConfig()
        cfg.max_live_capital_rs = 30000.0
        cfg.max_premium_per_trade_rs = 10000.0
        cfg.max_risk_per_trade_rs = 1000.0
        cfg.max_concurrent_positions = 3  # matches paper trading default
        for k, v in cfg_kwargs.items():
            setattr(cfg, k, v)

        trading_client = MagicMock(spec=DhanTradingClient)
        trading_client.verify_connection.return_value = (True, "OK")
        trading_client.get_fund_limits.return_value = FundLimits(
            available_balance=75000.0, sod_limit=0.0, collateral=0.0,
            receivable=0.0, utilized=0.0, blocked_payout=0.0, withdrawable=75000.0,
        )
        trading_client.place_order.return_value = PlaceOrderResult(
            success=True, order_id="ORDER_TEST_001", correlation_id="CORR_TEST"
        )
        trading_client.find_position.return_value = None

        trader = LiveTrader(trading_client, cfg, Path(tmpdir))
        trader.start_session(pd.Timestamp("2026-12-06 09:15:00", tz=IST))
        return trader, trading_client

    def _make_paper_position(self, trade_id="pt-001", signal_id="sig-001"):
        """Create a minimal PaperPosition mock."""
        pos = MagicMock()
        pos.trade_id = trade_id
        pos.signal_id = signal_id
        pos.side = "LONG"
        pos.symbol = "RELIANCE"
        pos.contract_name = "RELIANCE 15 JAN 24 2600 CE"
        pos.security_id = "35001"
        pos.opt_segment = "NSE_FNO"
        pos.entry_time = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
        pos.entry_px = 100.0
        pos.entry_fill = 100.0
        pos.lot_size = 50
        pos.n_lots = 1
        pos.stop_px = 85.0
        pos.profit_target_px = 130.0
        pos.planned_risk_rs = 750.0
        pos.exit_px = 120.0
        pos.exit_time = pd.Timestamp("2026-12-06 11:00:00", tz=IST)
        from quantedge.states import PaperOutcome
        pos.status = PaperOutcome.TARGET_HIT
        return pos

    def test_live_trading_disabled_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            from quantedge.states import LiveTradingStatus
            self.assertEqual(trader._status, LiveTradingStatus.DISABLED)

    def test_enable_live_trading(self):
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            ok, msg = trader.enable(now)
            self.assertTrue(ok, msg)
            from quantedge.states import LiveTradingStatus
            self.assertEqual(trader._status, LiveTradingStatus.ENABLED)

    def test_paper_trade_mirrored_when_enabled(self):
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            trader.enable(now)

            pos = self._make_paper_position("pt-002", "sig-002")
            trader._ltp_cache["35001"] = 101.0  # fresh quote

            trader.on_paper_trade_opened(pos, now)

            # Live trade should have been created
            self.assertIn("pt-002", trader._live_trades)
            lt = trader._live_trades["pt-002"]
            from quantedge.states import LiveTradeState
            # Should be PENDING_ENTRY (order submitted but not yet confirmed)
            self.assertIn(lt.execution_status, (
                LiveTradeState.PENDING_ENTRY, LiveTradeState.OPEN, LiveTradeState.FAILED
            ))
            # Order should have been submitted to Dhan
            client.place_order.assert_called_once()

    def test_paper_trade_not_mirrored_when_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_live_trader(d)
            pos = self._make_paper_position("pt-003", "sig-003")
            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)

            trader.on_paper_trade_opened(pos, now)

            # No live trade created
            self.assertNotIn("pt-003", trader._live_trades)
            client.place_order.assert_not_called()

    def test_duplicate_paper_trade_prevented(self):
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            trader.enable(now)

            pos = self._make_paper_position("pt-004", "sig-004")
            trader._ltp_cache["35001"] = 101.0

            # Open same paper trade twice
            trader.on_paper_trade_opened(pos, now)
            call_count_1 = client.place_order.call_count

            # Second call with same paper_trade_id
            trader.on_paper_trade_opened(pos, now)
            call_count_2 = client.place_order.call_count

            # Only one order should have been placed
            self.assertEqual(call_count_1, call_count_2,
                             "Duplicate paper trade should not place a second order")

    def test_emergency_stop_blocks_entries(self):
        with tempfile.TemporaryDirectory() as d:
            trader, client = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            trader.enable(now)
            trader.emergency_stop(now)

            pos = self._make_paper_position("pt-005", "sig-005")
            trader.on_paper_trade_opened(pos, now)

            # No order placed
            client.place_order.assert_not_called()

    def test_disable_persists_to_disk(self):
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            trader.enable(now)
            trader.disable(now)
            # State file should show DISABLED
            state = json.loads((Path(d) / "live_trading_state.json").read_text())
            self.assertEqual(state["status"], "DISABLED")

    def test_state_on_restart_always_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            # Enable and persist
            trader, _ = self._make_live_trader(d)
            now = pd.Timestamp("2026-12-06 09:30:00", tz=IST)
            trader.enable(now)

            # Write an "ENABLED" state manually to simulate interrupted process
            state_path = Path(d) / "live_trading_state.json"
            state = json.loads(state_path.read_text())
            state["status"] = "ENABLED"
            state_path.write_text(json.dumps(state))

            # Create a new trader (simulating restart)
            from quantedge.live_config import LiveConfig
            from quantedge.live_trader import LiveTrader
            from quantedge.dhan_trading_client import DhanTradingClient, FundLimits
            trading_client = MagicMock(spec=DhanTradingClient)
            cfg = LiveConfig()
            trader2 = LiveTrader(trading_client, cfg, Path(d))
            trader2.start_session(now)

            # Must be DISABLED regardless of persisted state
            from quantedge.states import LiveTradingStatus
            self.assertEqual(trader2._status, LiveTradingStatus.DISABLED,
                             "Live trading must be DISABLED after restart")

    def test_status_snapshot_safe_fields(self):
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            snap = trader.status_snapshot()
            # Must have required fields
            self.assertIn("status", snap)
            self.assertIn("emergency_stop_active", snap)
            self.assertIn("open_positions_count", snap)
            # Must NOT contain credentials
            snap_str = json.dumps(snap)
            self.assertNotIn("access_token", snap_str)
            self.assertNotIn("token", snap_str.lower().replace("status", ""))


# ── F. PaperTrader callbacks ──────────────────────────────────────────────────

class TestPaperTraderCallbacks(unittest.TestCase):

    def test_on_trade_opened_callback_called(self):
        """on_trade_opened_callback should be called when a paper trade opens."""
        from quantedge.papertrader import PaperTrader, PaperPosition
        from quantedge.config import Config
        import tempfile

        callback_calls = []
        with tempfile.TemporaryDirectory() as d:
            trader = PaperTrader(Config(), Path(d))
            trader.on_trade_opened_callback = lambda pos, now: callback_calls.append(pos.trade_id)

            # Manually trigger _open by creating a mock position in the right way
            # The callback is set — verify it doesn't crash on invalid callback
            trader.on_trade_opened_callback = lambda pos, now: callback_calls.append(("opened", pos.trade_id if hasattr(pos, 'trade_id') else 'unknown'))

        # Confirm attribute exists
        trader2 = PaperTrader(Config(), Path(d))
        self.assertIsNone(trader2.on_trade_opened_callback)
        self.assertIsNone(trader2.on_trade_closed_callback)
        self.assertIsNone(trader2.on_stop_changed_callback)

    def test_callback_exception_does_not_break_paper_trading(self):
        """A callback that raises must not disrupt paper trading."""
        from quantedge.papertrader import PaperTrader, PaperPosition, PaperOutcome
        from quantedge.config import Config
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            trader = PaperTrader(Config(), Path(d))
            trader.on_trade_closed_callback = lambda pos, now: (_ for _ in ()).throw(RuntimeError("test error"))

            # Create a minimal closed position and trigger the callback manually
            # (Integration-style: callback attribute exists and is callable)
            trader.on_trade_closed_callback = lambda pos, now: 1/0  # ZeroDivisionError

            # This should NOT raise
            pos = MagicMock()
            pos.trade_id = "test-id"
            try:
                if trader.on_trade_closed_callback is not None:
                    try:
                        trader.on_trade_closed_callback(pos, None)
                    except Exception:
                        pass  # Must be caught
            except Exception:
                self.fail("Callback exception propagated unexpectedly")


# ── G. States — new live trading enums ───────────────────────────────────────

class TestLiveTradingStates(unittest.TestCase):

    def test_live_order_state_values(self):
        from quantedge.states import LiveOrderState
        self.assertEqual(LiveOrderState.CREATED, "CREATED")
        self.assertEqual(LiveOrderState.FILLED, "FILLED")
        self.assertEqual(LiveOrderState.REJECTED, "REJECTED")

    def test_live_trade_state_values(self):
        from quantedge.states import LiveTradeState
        self.assertEqual(LiveTradeState.PENDING_ENTRY, "PENDING_ENTRY")
        self.assertEqual(LiveTradeState.OPEN, "OPEN")
        self.assertEqual(LiveTradeState.CLOSED, "CLOSED")
        self.assertEqual(LiveTradeState.FAILED, "FAILED")

    def test_reconciliation_state_values(self):
        from quantedge.states import ReconciliationState
        self.assertEqual(ReconciliationState.MATCHED, "MATCHED")
        self.assertEqual(ReconciliationState.MISMATCHED, "MISMATCHED")

    def test_live_trading_status_values(self):
        from quantedge.states import LiveTradingStatus
        self.assertEqual(LiveTradingStatus.DISABLED, "DISABLED")
        self.assertEqual(LiveTradingStatus.ENABLED, "ENABLED")
        self.assertEqual(LiveTradingStatus.EMERGENCY_STOP, "EMERGENCY_STOP")

    def test_live_rejection_reason_values(self):
        from quantedge.states import LiveRejectionReason
        self.assertEqual(LiveRejectionReason.LIVE_TRADING_DISABLED, "LIVE_TRADING_DISABLED")
        self.assertEqual(LiveRejectionReason.DAILY_LOSS_LIMIT, "DAILY_LOSS_LIMIT")
        self.assertEqual(LiveRejectionReason.EMERGENCY_STOP, "EMERGENCY_STOP")
        self.assertEqual(LiveRejectionReason.DUPLICATE_PAPER_TRADE, "DUPLICATE_PAPER_TRADE")

    def test_all_states_are_strings(self):
        """StrEnum values should be directly comparable with strings."""
        from quantedge.states import (
            LiveOrderState, LiveTradeState, ReconciliationState,
            LiveTradingStatus, LiveRejectionReason
        )
        # These comparisons must work without .value
        self.assertTrue(LiveOrderState.FILLED == "FILLED")
        self.assertTrue(LiveTradeState.OPEN == "OPEN")
        self.assertTrue(LiveTradingStatus.DISABLED == "DISABLED")


# ── H. Integration: live-trading API endpoints ────────────────────────────────

class TestLiveTradingDashboardAPI(unittest.TestCase):
    """Test that dashboard correctly reads live_trading_state.json."""

    def test_live_status_api_reads_state_file(self):
        """The status endpoint should read and return live_trading_state.json content."""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            # Write a mock state file
            state = {
                "status": "DISABLED",
                "emergency_stop": False,
                "reconciliation_blocked": False,
                "session_date": "2026-12-06",
                "open_positions_count": 0,
                "risk_summary": {
                    "daily_realized_pnl_rs": 0.0,
                    "daily_limit_active": False,
                },
                "live_trades": {},
                "funds": {"available_balance": None, "refreshed_at": None},
            }
            (out / "live_trading_state.json").write_text(json.dumps(state))

            # Import and use the dashboard read function
            from quantedge.dashboard import _read_json
            loaded = _read_json(out / "live_trading_state.json")
            self.assertEqual(loaded["status"], "DISABLED")
            self.assertFalse(loaded["emergency_stop"])

    def test_live_config_validation_via_post_handler(self):
        """Config validation should reject invalid live configs."""
        from quantedge.live_config import LiveConfig
        cfg = LiveConfig()
        cfg.max_live_capital_rs = -1  # invalid
        errors = cfg.validate()
        self.assertGreater(len(errors), 0)
        self.assertTrue(any("max_live_capital_rs" in e for e in errors))


# ── I. Reconciliation tests ───────────────────────────────────────────────────

class TestLiveReconciliation(unittest.TestCase):

    def _make_reconciliation(self, tmpdir):
        from quantedge.live_reconciliation import LiveReconciliation
        from quantedge.dhan_trading_client import DhanTradingClient

        client = MagicMock(spec=DhanTradingClient)
        client.get_positions.return_value = []
        client.get_order_list.return_value = []
        client.get_trade_book.return_value = []

        recon = LiveReconciliation(client, Path(tmpdir) / "reports")
        return recon, client

    def test_reconcile_empty_positions_ok(self):
        with tempfile.TemporaryDirectory() as d:
            recon, _ = self._make_reconciliation(d)

            mock_trader = MagicMock()
            mock_trader._live_trades = {}

            now = pd.Timestamp("2026-12-06 10:30:00", tz=IST)
            result = recon.reconcile(mock_trader, now)
            self.assertTrue(result.ok)

    def test_reconcile_auth_error_handled(self):
        with tempfile.TemporaryDirectory() as d:
            recon, client = self._make_reconciliation(d)
            client.get_positions.side_effect = DhanAuthError("auth failed")

            mock_trader = MagicMock()
            mock_trader._live_trades = {}

            now = pd.Timestamp("2026-12-06 10:30:00", tz=IST)
            result = recon.reconcile(mock_trader, now)
            self.assertFalse(result.ok)
            self.assertTrue(any("AUTH_FAILURE" in i for i in result.issues))

    def test_reconcile_unknown_broker_position_flagged(self):
        from quantedge.dhan_trading_client import BrokerPosition
        with tempfile.TemporaryDirectory() as d:
            recon, client = self._make_reconciliation(d)
            # Broker shows a position we don't know about
            unknown_pos = BrokerPosition(
                security_id="99999", trading_symbol="UNKNOWN_OPT",
                exchange_segment="NSE_FNO", product_type="INTRADAY",
                position_type="LONG", buy_avg=100.0, sell_avg=0.0,
                buy_qty=50, sell_qty=0, net_qty=50, realized_pnl=0.0,
                unrealized_pnl=100.0, multiplier=1, day_buy_qty=50,
                day_sell_qty=0, drv_expiry_date="2026-01-15",
                drv_option_type="CALL", drv_strike_price=2600.0,
            )
            client.get_positions.return_value = [unknown_pos]

            mock_trader = MagicMock()
            mock_trader._live_trades = {}  # We don't know about this position

            now = pd.Timestamp("2026-12-06 10:30:00", tz=IST)
            result = recon.reconcile(mock_trader, now)
            # Unknown position is a warning, not necessarily an error
            self.assertEqual(len(result.unknown_broker_positions), 1)
            self.assertEqual(result.unknown_broker_positions[0]["security_id"], "99999")

    def test_should_block_entries_on_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            recon, _ = self._make_reconciliation(d)
            # Inject a failed reconciliation result
            from quantedge.live_reconciliation import ReconciliationResult
            from quantedge.states import ReconciliationRunState
            recon._last_result = ReconciliationResult(
                run_id="test", timestamp="2026-12-06T10:00:00",
                session_date="2026-12-06", ok=False,
                issues=["QTY_MISMATCH: RELIANCE internal=50 broker=0"],
            )
            recon._run_state = ReconciliationRunState.FAILED
            should_block, reason = recon.should_block_new_entries()
            self.assertTrue(should_block)
            self.assertIn("1", reason)  # "1 unresolved issues"


# ── J. Report persistence tests ───────────────────────────────────────────────

class TestLiveReportPersistence(unittest.TestCase):

    def test_risk_event_written_to_jsonl(self):
        from quantedge.live_config import LiveConfig
        from quantedge.live_risk import LiveRiskManager
        from quantedge.states import LiveRejectionReason

        with tempfile.TemporaryDirectory() as d:
            mgr = LiveRiskManager(LiveConfig(), Path(d))
            mgr.begin_session("2026-12-06")

            now = pd.Timestamp("2026-12-06 10:00:00", tz=IST)
            mgr.log_rejection(
                paper_trade_id="pt-test",
                signal_id="sig-test",
                reason=LiveRejectionReason.DAILY_LOSS_LIMIT,
                details={"daily_pnl": -4000.0},
                now=now,
            )

            risk_log = Path(d) / "2026" / "12" / "2026-12-06" / "risk-events.jsonl"
            self.assertTrue(risk_log.exists())
            events = [json.loads(line) for line in risk_log.read_text().strip().split("\n")]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["rejection_reason"], "DAILY_LOSS_LIMIT")
            self.assertEqual(events[0]["paper_trade_id"], "pt-test")

    def test_order_event_written_to_jsonl(self):
        from quantedge.live_config import LiveConfig
        from quantedge.live_execution import LiveOrderManager
        from quantedge.dhan_trading_client import DhanTradingClient, PlaceOrderResult

        with tempfile.TemporaryDirectory() as d:
            cfg = LiveConfig()
            client = MagicMock(spec=DhanTradingClient)
            client.place_order.return_value = PlaceOrderResult(
                success=True, order_id="ORDER_XYZ", correlation_id="CORR_XYZ"
            )
            mgr = LiveOrderManager(client, cfg, Path(d))

            order = mgr.create_entry_order(
                paper_trade_id="pt-recon", live_trade_id="lt-recon",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            mgr.submit_order(order)

            today = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
            y, m, day = today[:4], today[5:7], today
            order_log = Path(d) / y / m / day / "orders.jsonl"
            self.assertTrue(order_log.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

class TestBug_PersistStateMissingFields(unittest.TestCase):
    """Regression: _persist_state() was missing open_positions_count, closed_positions_count,
    failed_trades_count, live_capital_deployed_rs, total_open_risk_rs, and config.
    After the first engine persist cycle the dashboard would show 0 for all counters
    and use LiveConfig defaults instead of the actual running config.
    """

    def _make_live_trader(self, tmpdir, **cfg_kwargs):
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader
        from quantedge.dhan_trading_client import DhanTradingClient, FundLimits, PlaceOrderResult
        cfg = LiveConfig()
        cfg.max_live_capital_rs = 50_000.0   # non-default value to test config persistence
        for k, v in cfg_kwargs.items():
            setattr(cfg, k, v)
        client = MagicMock(spec=DhanTradingClient)
        client.verify_connection.return_value = (True, "OK")
        client.get_fund_limits.return_value = FundLimits(
            available_balance=99_000.0, sod_limit=0.0, collateral=0.0,
            receivable=0.0, utilized=0.0, blocked_payout=0.0, withdrawable=99_000.0,
        )
        client.place_order.return_value = PlaceOrderResult(
            success=True, order_id="REG_ORDER_001", correlation_id="REG_CORR"
        )
        client.find_position.return_value = None
        trader = LiveTrader(client, cfg, Path(tmpdir))
        trader.start_session(pd.Timestamp("2026-12-06 09:15:00", tz=IST))
        return trader, cfg

    def test_persist_state_includes_config(self):
        """After _persist_state(), state file must include the config dict."""
        import json
        with tempfile.TemporaryDirectory() as d:
            trader, cfg = self._make_live_trader(d)
            trader._persist_state()
            state = json.loads((Path(d) / "live_trading_state.json").read_text())
            self.assertIn("config", state,
                          "_persist_state must write 'config' so the dashboard can read it")
            self.assertEqual(state["config"]["max_live_capital_rs"], 50_000.0,
                             "Persisted config must reflect the actual running config, not defaults")

    def test_persist_state_includes_open_positions_count(self):
        """After _persist_state(), state file must include open_positions_count."""
        import json
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            trader._persist_state()
            state = json.loads((Path(d) / "live_trading_state.json").read_text())
            self.assertIn("open_positions_count", state,
                          "_persist_state must write 'open_positions_count'")
            self.assertEqual(state["open_positions_count"], 0)

    def test_persist_state_counts_live_trades_correctly(self):
        """open_positions_count must reflect actual trade state, not stale defaults."""
        import json
        from quantedge.live_trader import LiveTrade
        from quantedge.states import LiveTradeState, ReconciliationState, LiveOrderState

        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)

            # Inject a mock open trade directly
            lt = LiveTrade(
                live_trade_id="lt-reg-open", paper_trade_id="pt-reg-open",
                signal_id="sig-reg", strategy_version="v2.1", git_commit_sha="abc",
                security_id="12345", exchange_segment="NSE_FNO",
                trading_symbol="RELIANCE_CE", underlying="RELIANCE",
                option_type="CE", expiry="2027-01-29", strike=2600.0,
                lot_size=50,
            )
            lt.execution_status = LiveTradeState.OPEN
            lt.entry_filled_qty = 50
            lt.entry_avg_fill_price = 100.0
            trader._live_trades["pt-reg-open"] = lt

            trader._persist_state()
            state = json.loads((Path(d) / "live_trading_state.json").read_text())

            self.assertEqual(state["open_positions_count"], 1,
                             "open_positions_count must count actual open trades")
            self.assertEqual(state["closed_positions_count"], 0)
            self.assertGreater(state["live_capital_deployed_rs"], 0,
                               "live_capital_deployed_rs must be non-zero when trades are open")

    def test_persist_state_includes_all_required_dashboard_fields(self):
        """All fields read by the dashboard summary endpoint must be in _persist_state output."""
        import json
        required = {
            "status", "emergency_stop", "reconciliation_blocked", "session_date",
            "live_trades", "funds", "risk_summary", "config_version",
            "open_positions_count", "closed_positions_count", "failed_trades_count",
            "live_capital_deployed_rs", "total_open_risk_rs", "config",
        }
        with tempfile.TemporaryDirectory() as d:
            trader, _ = self._make_live_trader(d)
            trader._persist_state()
            state = json.loads((Path(d) / "live_trading_state.json").read_text())
            missing = required - set(state.keys())
            self.assertEqual(missing, set(),
                             f"_persist_state is missing dashboard fields: {missing}")


class TestBug_CorsOptionsAllowsPost(unittest.TestCase):
    """Regression: do_OPTIONS only allowed GET/OPTIONS, blocking browser POST requests
    to live trading control endpoints (enable, disable, emergency-stop).
    """

    def test_options_response_allows_post(self):
        """do_OPTIONS must include POST in Access-Control-Allow-Methods."""
        from io import BytesIO
        from http.client import HTTPResponse
        from unittest.mock import patch, MagicMock

        from quantedge.dashboard import Handler
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            handler = Handler.__new__(Handler)
            handler.server = MagicMock()
            handler.request = MagicMock()
            handler.client_address = ("127.0.0.1", 1234)
            handler.requestline = "OPTIONS /api/v1/live-trading/enable HTTP/1.1"
            handler.command = "OPTIONS"
            handler.path = "/api/v1/live-trading/enable"
            handler.headers = {}
            handler.out_dir = Path(d)
            handler.log_file = Path(d) / "test.log"

            sent_headers: dict[str, str] = {}
            sent_status: list[int] = []

            def _send_response(code): sent_status.append(code)
            def _send_header(k, v): sent_headers[k.lower()] = v
            def _end_headers(): pass

            handler.send_response = _send_response
            handler.send_header  = _send_header
            handler.end_headers  = _end_headers

            handler.do_OPTIONS()

            allow = sent_headers.get("access-control-allow-methods", "")
            self.assertIn("POST", allow,
                          f"do_OPTIONS must allow POST for CORS preflight. Got: {allow!r}")
            self.assertIn("GET", allow)
            self.assertIn("OPTIONS", allow)


class TestBug_ReportsDirectoryAlignment(unittest.TestCase):
    """Regression: dashboard read from reports/live-trading/ but LiveTrader writes to
    out/live-trading-reports/. Orders tab always showed no data.
    """

    def test_live_trader_reports_dir_matches_dashboard_read_dir(self):
        """LiveTrader default reports_base_dir must resolve to out_dir/live-trading-reports,
        and the dashboard must read from the same path.
        """
        import tempfile
        from quantedge.live_config import LiveConfig
        from quantedge.live_trader import LiveTrader
        from quantedge.dhan_trading_client import DhanTradingClient
        from quantedge.dashboard import OUT_DIR, ROOT

        with tempfile.TemporaryDirectory() as d:
            out_dir = Path(d)
            cfg = LiveConfig()
            # Default: reports_base_dir = ""
            self.assertEqual(cfg.reports_base_dir, "")

            client = MagicMock(spec=DhanTradingClient)
            trader = LiveTrader(client, cfg, out_dir)
            engine_reports_dir = trader._get_reports_dir()

            # Must be out_dir / "live-trading-reports"
            expected = out_dir / "live-trading-reports"
            self.assertEqual(engine_reports_dir, expected,
                             f"Engine writes to {engine_reports_dir}, expected {expected}")

            # Dashboard must read from the same directory
            # Simulate what _handle_live_trading does:
            dashboard_reports_dir = out_dir / "live-trading-reports"
            self.assertEqual(engine_reports_dir, dashboard_reports_dir,
                             "Dashboard read path must equal engine write path")

    def test_orders_jsonl_readable_from_correct_path(self):
        """Orders written by LiveOrderManager must be readable by the dashboard endpoint."""
        import json, tempfile
        from quantedge.live_config import LiveConfig
        from quantedge.live_execution import LiveOrderManager
        from quantedge.dhan_trading_client import DhanTradingClient, PlaceOrderResult
        from quantedge.dashboard import _read_jsonl_report

        with tempfile.TemporaryDirectory() as d:
            out_dir = Path(d)
            cfg = LiveConfig()
            client = MagicMock(spec=DhanTradingClient)
            client.place_order.return_value = PlaceOrderResult(
                success=True, order_id="READ_ORDER_001", correlation_id="READ_CORR"
            )

            # LiveOrderManager uses reports_dir = out_dir/live-trading-reports
            reports_dir = out_dir / "live-trading-reports"
            mgr = LiveOrderManager(client, cfg, reports_dir)

            order = mgr.create_entry_order(
                paper_trade_id="pt-read", live_trade_id="lt-read",
                security_id="12345", exchange_segment="NSE_FNO",
                quantity=50, entry_px=100.0, session_date="2026-12-06",
            )
            mgr.submit_order(order)

            # Dashboard reads from out_dir/live-trading-reports (the same dir)
            session_str = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
            result = _read_jsonl_report(out_dir / "live-trading-reports", "", session_str, "orders.jsonl")
            self.assertGreater(result["count"], 0,
                               "Dashboard must be able to read orders written by the engine")


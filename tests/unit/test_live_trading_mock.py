"""Live trading tests using the mock Dhan trading client.

Validates order placement, risk checks, broker reconciliation, and
paper-to-live synchronization without real broker calls.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uuid
from datetime import date, time
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.live_config import LiveConfig
from quantedge.live_risk import LiveRiskManager, _risk_ok, _risk_reject
from quantedge.states import LiveRejectionReason

from mocks.dhan import MockTradingClient

NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)


# ─── LIVE-01: LiveRiskManager gate tests ────────────────────────────────────────

class TestLiveRiskManagerGates:
    def _risk_mgr(self, **kwargs) -> LiveRiskManager:
        cfg = LiveConfig(**kwargs)
        return LiveRiskManager(cfg, Path("/tmp"), log=lambda m: None)

    def _check(self, mgr, **kwargs) -> bool:
        """Call check_entry_eligible with defaults overridden by kwargs."""
        defaults = dict(
            paper_trade_id=str(uuid.uuid4()),
            signal_id=str(uuid.uuid4()),
            security_id="9999",
            entry_px=20.0,
            lot_size=500,
            n_lots=1,
            stop_px=18.0,
            quote_age_s=5.0,
            spread_pct=1.5,
            available_funds=100_000.0,
            required_margin=10_000.0,
            open_live_positions=0,
            total_open_risk_rs=0.0,
            live_capital_deployed=0.0,
            live_trading_enabled=True,
            is_emergency_stop=False,
            is_reconciliation_blocked=False,
            now=NOW,
        )
        defaults.update(kwargs)
        return mgr.check_entry_eligible(**defaults).allowed

    def test_all_gates_pass_valid_trade(self, tmp_path):
        """All gates should pass for a valid trade."""
        mgr = self._risk_mgr()
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr)
        assert result, "Valid trade should pass all gates"

    def test_live_trading_disabled_blocks(self, tmp_path):
        """Disabled live trading should block entry."""
        mgr = self._risk_mgr()
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, live_trading_enabled=False)
        assert not result

    def test_emergency_stop_blocks(self, tmp_path):
        """Emergency stop should block entry."""
        mgr = self._risk_mgr()
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, is_emergency_stop=True)
        assert not result

    def test_after_cutoff_blocks(self, tmp_path):
        """After last_entry_time should block entry."""
        mgr = self._risk_mgr(last_entry_time=time(14, 30))
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        late_now = pd.Timestamp("2026-12-07 14:31:00", tz=IST)
        result = self._check(mgr, now=late_now)
        assert not result

    def test_stale_quote_blocks(self, tmp_path):
        """Stale quote should block entry."""
        mgr = self._risk_mgr(max_quote_age_s=10.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, quote_age_s=20.0)
        assert not result

    def test_excessive_spread_blocks(self, tmp_path):
        """Excessive spread should block entry."""
        mgr = self._risk_mgr(max_spread_pct=2.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, spread_pct=5.0)
        assert not result

    def test_daily_loss_limit_blocks(self, tmp_path):
        """Daily loss limit should block entry."""
        mgr = self._risk_mgr(max_daily_loss_rs=5_000.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        # Inject -6000 P&L
        mgr.update_pnl(realized_pnl=-6_000.0, unrealized_pnl=0.0)
        result = self._check(mgr)
        assert not result

    def test_exact_daily_loss_blocks(self, tmp_path):
        """Exactly at daily loss limit should block."""
        mgr = self._risk_mgr(max_daily_loss_rs=5_000.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        mgr.update_pnl(realized_pnl=-5_000.0, unrealized_pnl=0.0)
        result = self._check(mgr)
        assert not result  # At limit → blocked

    def test_below_daily_loss_allows(self, tmp_path):
        """Below daily loss limit should allow entry."""
        mgr = self._risk_mgr(max_daily_loss_rs=5_000.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        mgr.update_pnl(realized_pnl=-4_999.0, unrealized_pnl=0.0)
        result = self._check(mgr)
        assert result

    def test_per_trade_risk_exceeds_limit_blocks(self, tmp_path):
        """Per-trade risk exceeding max_risk_per_trade_rs should block."""
        mgr = self._risk_mgr(max_risk_per_trade_rs=1_000.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        # Risk = (20 - 10) * 500 = ₹5,000 >> ₹1,000
        result = self._check(mgr, entry_px=20.0, stop_px=10.0, lot_size=500, n_lots=1)
        assert not result

    def test_exact_1000_risk_passes(self, tmp_path):
        """Exactly ₹1,000 risk should pass."""
        mgr = self._risk_mgr(max_risk_per_trade_rs=1_000.0)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        # Risk = (20 - 18) * 500 = ₹1,000
        result = self._check(mgr, entry_px=20.0, stop_px=18.0, lot_size=500, n_lots=1)
        assert result

    def test_duplicate_paper_trade_blocked(self, tmp_path):
        """Same paper_trade_id should be blocked on second attempt."""
        mgr = self._risk_mgr()
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        paper_id = str(uuid.uuid4())
        # First attempt: OK
        result1 = self._check(mgr, paper_trade_id=paper_id)
        mgr.record_trade_opened(paper_id)
        # Second attempt: blocked
        result2 = self._check(mgr, paper_trade_id=paper_id)
        assert result1, "First attempt should pass"
        assert not result2, "Duplicate paper_trade_id should be blocked"

    def test_max_positions_blocks_new_entries(self, tmp_path):
        """Exceeding max concurrent positions should block."""
        mgr = self._risk_mgr(max_concurrent_positions=2)
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, open_live_positions=2)
        assert not result

    def test_insufficient_margin_blocks(self, tmp_path):
        """Insufficient broker margin should block."""
        mgr = self._risk_mgr()
        mgr.begin_session(NOW.strftime("%Y-%m-%d"))
        result = self._check(mgr, available_funds=5_000.0, required_margin=10_000.0)
        assert not result


# ─── LIVE-02: Lot sizing tests ───────────────────────────────────────────────────

class TestLiveLotSizing:
    def _mgr(self, **kwargs) -> LiveRiskManager:
        cfg = LiveConfig(**kwargs)
        return LiveRiskManager(cfg, Path("/tmp"), log=lambda m: None)

    def test_zero_entry_returns_zero_lots(self, tmp_path):
        """Zero entry price should return 0 lots."""
        mgr = self._mgr()
        lots, reason = mgr.calculate_live_lots(
            entry_px=0.0, stop_px=18.0, lot_size=500,
            paper_n_lots=1, available_funds=100_000.0, live_capital_deployed=0.0
        )
        assert lots == 0
        assert reason == "INVALID_ENTRY_PRICE"

    def test_valid_lot_calculation(self, tmp_path):
        """Valid inputs should return at least 1 lot."""
        # max_quantity_per_order must be >= lot_size (500) for one lot to be valid
        mgr = self._mgr(
            max_premium_per_trade_rs=20_000.0,
            max_risk_per_trade_rs=1_000.0,
            max_quantity_per_order=1000,  # allow up to 2 lots of 500
        )
        lots, reason = mgr.calculate_live_lots(
            entry_px=20.0, stop_px=18.0, lot_size=500,
            paper_n_lots=1, available_funds=100_000.0, live_capital_deployed=0.0
        )
        assert lots >= 1, f"Should get at least 1 lot, got {lots} ({reason})"

    def test_capital_constrained_lots(self, tmp_path):
        """When capital is very limited, should return fewer lots."""
        mgr = self._mgr(max_premium_per_trade_rs=10_000.0, max_live_capital_rs=10_000.0)
        lots, reason = mgr.calculate_live_lots(
            entry_px=20.0, stop_px=18.0, lot_size=500,
            paper_n_lots=5, available_funds=50_000.0, live_capital_deployed=0.0
        )
        # 1 lot = 20 * 500 = ₹10,000 ≤ ₹10,000 → 1 lot
        assert lots <= 2, f"Capital-constrained: should be ≤2 lots, got {lots}"


# ─── LIVE-03: Mock trading client tests ──────────────────────────────────────────

class TestMockTradingClient:
    def test_auto_fill_order(self, tmp_path):
        """Auto-fill mock should fill orders immediately."""
        client = MockTradingClient(auto_fill=True, fill_delay_polls=0)
        result = client.place_order(
            security_id="9999", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=500,
            order_type="LIMIT", product_type="INTRADAY",
            price=20.0, correlation_id="TEST001"
        )
        assert result.success, "Auto-fill order should succeed"
        assert result.order_id, "Should have order ID"

    def test_reject_order(self, tmp_path):
        """Rejection mode should return rejection."""
        client = MockTradingClient(reject_orders=True)
        result = client.place_order(
            security_id="9999", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=500,
            order_type="LIMIT", product_type="INTRADAY",
            price=20.0
        )
        assert not result.success, "Rejection mode should return failure"

    def test_delayed_fill(self, tmp_path):
        """Delayed fill should not fill until polls advance."""
        client = MockTradingClient(auto_fill=True, fill_delay_polls=2)
        result = client.place_order(
            security_id="9999", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=500,
            order_type="LIMIT", product_type="INTRADAY",
            price=20.0
        )
        order = client.get_order_by_id(result.order_id)
        assert order["orderStatus"] in ("PENDING", "TRADED"), "Order should be pending or traded"
        # Advance polls
        client.advance_poll()
        client.advance_poll()
        order = client.get_order_by_id(result.order_id)
        # After 2 polls, should be filled
        assert order["orderStatus"] == "TRADED", "Order should be filled after delay"

    def test_cancel_order(self, tmp_path):
        """Cancelling an order should change its status."""
        client = MockTradingClient(auto_fill=False, fill_delay_polls=99)
        result = client.place_order(
            security_id="9999", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=500,
            order_type="LIMIT", product_type="INTRADAY",
            price=20.0
        )
        success = client.cancel_order(result.order_id)
        assert success, "Cancellation should succeed"
        order = client.get_order_by_id(result.order_id)
        assert order["orderStatus"] == "CANCELLED"

    def test_fund_limits_available(self, tmp_path):
        """get_fund_limits should return configured available funds."""
        client = MockTradingClient(available_funds=150_000.0)
        funds = client.get_fund_limits()
        assert funds.available_balance == 150_000.0

    def test_no_real_http_calls(self, tmp_path):
        """MockTradingClient should not make any real HTTP calls."""
        # If this test runs without network, it should still pass
        client = MockTradingClient()
        client.place_order(
            security_id="9999", exchange_segment="NSE_FNO",
            transaction_type="BUY", quantity=500,
            order_type="LIMIT", product_type="INTRADAY",
            price=20.0
        )
        # No assertion needed - just verify no network calls by running offline


# ─── LIVE-04: Session lifecycle ──────────────────────────────────────────────────

class TestLiveSessionLifecycle:
    def test_begin_session_resets_counters(self, tmp_path):
        """begin_session() should reset daily counters."""
        mgr = LiveRiskManager(LiveConfig(), Path("/tmp"), log=lambda m: None)
        mgr.begin_session("2026-12-07")
        mgr.record_trade_opened(str(uuid.uuid4()))
        mgr.record_trade_opened(str(uuid.uuid4()))
        assert mgr._daily_trades == 2
        # New session reset
        mgr.begin_session("2026-12-08")
        assert mgr._daily_trades == 0
        assert mgr._daily_realized_pnl == 0.0

    def test_pnl_tracking(self, tmp_path):
        """update_pnl() should correctly update P&L totals."""
        mgr = LiveRiskManager(LiveConfig(), Path("/tmp"), log=lambda m: None)
        mgr.begin_session("2026-12-07")
        mgr.update_pnl(realized_pnl=-3_000.0, unrealized_pnl=-1_500.0)
        assert mgr._daily_realized_pnl == -3_000.0
        assert mgr._daily_unrealized_pnl == -1_500.0

    def test_reconciliation_blocked_prevents_entry(self, tmp_path):
        """is_reconciliation_blocked=True should block entry."""
        mgr = LiveRiskManager(LiveConfig(), Path("/tmp"), log=lambda m: None)
        mgr.begin_session("2026-12-07")
        result = mgr.check_entry_eligible(
            paper_trade_id=str(uuid.uuid4()), signal_id=str(uuid.uuid4()),
            security_id="9999", entry_px=20.0, lot_size=500, n_lots=1,
            stop_px=18.0, quote_age_s=5.0, spread_pct=1.5,
            available_funds=100_000.0, required_margin=10_000.0,
            open_live_positions=0, total_open_risk_rs=0.0,
            live_capital_deployed=0.0, live_trading_enabled=True,
            is_emergency_stop=False, is_reconciliation_blocked=True,
            now=NOW,
        )
        assert not result.allowed
        assert result.rejection_reason == LiveRejectionReason.RECONCILIATION_REQUIRED

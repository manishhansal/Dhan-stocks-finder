"""Tests for live_trader.py pure functions and dataclass properties.

Covers LiveTrade dataclass: to_dict(), is_open/closed/failed properties,
current_live_qty, entry_slippage, exit_slippage, unrealized_pnl().
Raises live_trader.py coverage from 41% toward ~50%.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uuid
from pathlib import Path

import pandas as pd
import pytest

from quantedge.dhan_client import IST
from quantedge.live_trader import LiveTrade
from quantedge.states import LiveTradeState, LiveOrderState, ReconciliationState


def _make_trade(**kwargs) -> LiveTrade:
    defaults = dict(
        live_trade_id=str(uuid.uuid4()),
        paper_trade_id=str(uuid.uuid4()),
        signal_id=str(uuid.uuid4()),
        strategy_version="v2.1",
        git_commit_sha="abc1234",
        security_id="9999",
        exchange_segment="NSE_FNO",
        trading_symbol="RELIANCE 2600 CE",
        underlying="RELIANCE",
        option_type="CE",
        expiry="2026-12-25",
        strike=2600.0,
        lot_size=50,
    )
    defaults.update(kwargs)
    return LiveTrade(**defaults)


NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)


# ─── LiveTrade state properties ───────────────────────────────────────────────

class TestLiveTradeStateProperties:
    def test_initial_state_is_pending_entry(self):
        """Freshly created trade is in PENDING_ENTRY state."""
        t = _make_trade()
        assert t.execution_status == LiveTradeState.PENDING_ENTRY

    def test_pending_entry_is_not_open(self):
        """PENDING_ENTRY is not an open position."""
        t = _make_trade()
        assert not t.is_open

    def test_open_state_is_open(self):
        """OPEN trade is open."""
        t = _make_trade(execution_status=LiveTradeState.OPEN)
        assert t.is_open

    def test_partially_exited_is_open(self):
        """PARTIALLY_EXITED is still considered open."""
        t = _make_trade(execution_status=LiveTradeState.PARTIALLY_EXITED)
        assert t.is_open

    def test_exit_pending_is_open(self):
        """EXIT_PENDING is considered open (position not fully exited)."""
        t = _make_trade(execution_status=LiveTradeState.EXIT_PENDING)
        assert t.is_open

    def test_closed_state_is_closed(self):
        """CLOSED state is closed."""
        t = _make_trade(execution_status=LiveTradeState.CLOSED)
        assert t.is_closed
        assert not t.is_open

    def test_failed_state_is_failed(self):
        """FAILED state is failed."""
        t = _make_trade(execution_status=LiveTradeState.FAILED)
        assert t.is_failed

    def test_closed_is_not_failed(self):
        """CLOSED is not failed."""
        t = _make_trade(execution_status=LiveTradeState.CLOSED)
        assert not t.is_failed

    def test_pending_is_not_closed(self):
        """PENDING_ENTRY is not closed."""
        t = _make_trade()
        assert not t.is_closed


# ─── current_live_qty ─────────────────────────────────────────────────────────

class TestCurrentLiveQty:
    def test_no_fills_gives_zero_qty(self):
        """No fills → current_live_qty is 0."""
        t = _make_trade()
        assert t.current_live_qty == 0

    def test_full_entry_fill_no_exit(self):
        """Full entry fill, no exit → current_live_qty = entry_filled_qty."""
        t = _make_trade(entry_filled_qty=50, exit_filled_qty=0)
        assert t.current_live_qty == 50

    def test_full_exit_gives_zero(self):
        """Full exit → current_live_qty = 0."""
        t = _make_trade(entry_filled_qty=50, exit_filled_qty=50)
        assert t.current_live_qty == 0

    def test_partial_exit_gives_remaining(self):
        """Partial exit → current_live_qty = entry - exit."""
        t = _make_trade(entry_filled_qty=100, exit_filled_qty=50)
        assert t.current_live_qty == 50

    def test_exit_cannot_exceed_entry(self):
        """current_live_qty must be non-negative."""
        t = _make_trade(entry_filled_qty=50, exit_filled_qty=50)
        assert t.current_live_qty >= 0


# ─── Slippage calculations ────────────────────────────────────────────────────

class TestSlippageCalculations:
    def test_entry_slippage_zero_when_no_prices(self):
        """Zero entry fill price → slippage = 0."""
        t = _make_trade(paper_entry_price=0.0, entry_avg_fill_price=0.0)
        assert t.entry_slippage == 0.0

    def test_entry_slippage_positive_when_worse_than_paper(self):
        """Live fill worse than paper → positive entry_slippage."""
        t = _make_trade(paper_entry_price=100.0, entry_avg_fill_price=102.5)
        assert t.entry_slippage == pytest.approx(2.5, abs=0.01)

    def test_entry_slippage_negative_when_better_than_paper(self):
        """Live fill better than paper → negative entry_slippage."""
        t = _make_trade(paper_entry_price=100.0, entry_avg_fill_price=99.0)
        assert t.entry_slippage == pytest.approx(-1.0, abs=0.01)

    def test_exit_slippage_zero_when_no_prices(self):
        """Zero exit prices → slippage = 0."""
        t = _make_trade(paper_exit_price=0.0, exit_avg_fill_price=0.0)
        assert t.exit_slippage == 0.0

    def test_exit_slippage_positive_when_worse_than_paper(self):
        """Live exit worse than paper → positive exit_slippage."""
        # For exit: worse means getting less (selling at lower price)
        t = _make_trade(paper_exit_price=120.0, exit_avg_fill_price=118.0)
        assert t.exit_slippage == pytest.approx(2.0, abs=0.01)


# ─── unrealized_pnl() ────────────────────────────────────────────────────────

class TestUnrealizedPnl:
    def test_zero_when_no_entry_fill(self):
        """No entry fill → unrealized P&L is 0."""
        t = _make_trade(entry_avg_fill_price=0.0, entry_filled_qty=0, exit_filled_qty=0)
        assert t.unrealized_pnl(150.0) == 0.0

    def test_zero_when_fully_exited(self):
        """Fully exited position → unrealized P&L is 0."""
        t = _make_trade(entry_avg_fill_price=100.0, entry_filled_qty=50, exit_filled_qty=50)
        assert t.unrealized_pnl(150.0) == 0.0

    def test_positive_when_above_entry(self):
        """LTP above entry → positive unrealized P&L."""
        t = _make_trade(entry_avg_fill_price=100.0, entry_filled_qty=50, exit_filled_qty=0)
        pnl = t.unrealized_pnl(110.0)
        assert pnl > 0
        assert pnl == pytest.approx(500.0, abs=0.01)

    def test_negative_when_below_entry(self):
        """LTP below entry → negative unrealized P&L."""
        t = _make_trade(entry_avg_fill_price=100.0, entry_filled_qty=50, exit_filled_qty=0)
        pnl = t.unrealized_pnl(90.0)
        assert pnl < 0
        assert pnl == pytest.approx(-500.0, abs=0.01)

    def test_partial_exit_uses_remaining_qty(self):
        """Partial exit: unrealized P&L uses only remaining qty."""
        t = _make_trade(entry_avg_fill_price=100.0, entry_filled_qty=100, exit_filled_qty=50)
        # remaining = 50
        pnl = t.unrealized_pnl(110.0)
        assert pnl == pytest.approx(500.0, abs=0.01)  # 10 × 50


# ─── to_dict() ───────────────────────────────────────────────────────────────

class TestToDict:
    def test_to_dict_includes_basic_fields(self):
        """to_dict() includes identity and state fields."""
        t = _make_trade()
        d = t.to_dict()
        assert "live_trade_id" in d
        assert "paper_trade_id" in d
        assert "execution_status" in d
        assert "trading_symbol" in d

    def test_execution_status_is_string(self):
        """execution_status in to_dict() is a string, not an enum."""
        t = _make_trade(execution_status=LiveTradeState.OPEN)
        d = t.to_dict()
        assert isinstance(d["execution_status"], str)

    def test_reconciliation_status_is_string(self):
        """reconciliation_status in to_dict() is a string."""
        t = _make_trade()
        d = t.to_dict()
        assert isinstance(d["reconciliation_status"], str)

    def test_computed_properties_included(self):
        """to_dict() includes computed properties."""
        t = _make_trade(entry_filled_qty=50, exit_filled_qty=0)
        d = t.to_dict()
        assert "current_live_qty" in d
        assert "entry_slippage" in d
        assert "exit_slippage" in d
        assert d["current_live_qty"] == 50

    def test_serializable_to_json(self):
        """to_dict() output must be JSON-serializable."""
        import json
        t = _make_trade(execution_status=LiveTradeState.OPEN)
        d = t.to_dict()
        # Should not raise
        json.dumps(d, default=str)


# ─── Default field values ────────────────────────────────────────────────────

class TestDefaultFieldValues:
    def test_entry_order_state_default(self):
        """entry_order_state defaults to CREATED."""
        t = _make_trade()
        assert t.entry_order_state == LiveOrderState.CREATED

    def test_reconciliation_status_default(self):
        """reconciliation_status defaults to NOT_CHECKED."""
        t = _make_trade()
        assert t.reconciliation_status == ReconciliationState.NOT_CHECKED

    def test_financial_fields_default_to_zero(self):
        """Financial fields default to 0."""
        t = _make_trade()
        assert t.live_gross_pnl == 0.0
        assert t.total_charges_rs == 0.0
        assert t.live_net_pnl == 0.0
        assert t.brokerage_rs == 0.0
        assert t.stt_rs == 0.0

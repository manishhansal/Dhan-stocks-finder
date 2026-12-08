"""Tests for live_reconciliation.py — raises coverage from 55% toward ~65%.

Covers ReconciliationResult dataclass and LiveReconciliation with mocked client.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tempfile
import uuid
from pathlib import Path

import pandas as pd
import pytest

from quantedge.dhan_client import IST
from quantedge.live_reconciliation import ReconciliationResult, LiveReconciliation
from quantedge.states import ReconciliationState

NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)


class _MockTradingClientForRecon:
    """Minimal mock for reconciliation testing."""
    def __init__(self, positions=None, fail_positions=False, fail_auth=False):
        self._positions = positions or []
        self._fail_positions = fail_positions
        self._fail_auth = fail_auth

    def get_positions(self):
        from quantedge.dhan_client import DhanAuthError, DhanError
        if self._fail_auth:
            raise DhanAuthError("auth failed")
        if self._fail_positions:
            raise DhanError("API error")
        return self._positions

    def get_order_list(self):
        return []

    def get_trade_book(self):
        return []


# ─── ReconciliationResult ─────────────────────────────────────────────────────

class TestReconciliationResult:
    def test_default_state_is_ok(self):
        """Fresh result is OK with no issues."""
        r = ReconciliationResult(
            run_id="1", timestamp="2026-12-07T10:00:00",
            session_date="2026-12-07", ok=True
        )
        assert r.ok is True
        assert r.issues == []
        assert r.warnings == []

    def test_to_dict_includes_all_fields(self):
        """to_dict() serializes all fields."""
        r = ReconciliationResult(
            run_id="1", timestamp="2026-12-07T10:00:00",
            session_date="2026-12-07", ok=True
        )
        d = r.to_dict()
        assert "run_id" in d
        assert "ok" in d
        assert "issues" in d
        assert "timestamp" in d

    def test_issues_and_warnings_are_mutable(self):
        """issues and warnings lists are independent per instance."""
        r1 = ReconciliationResult(run_id="1", timestamp="t", session_date="d", ok=True)
        r2 = ReconciliationResult(run_id="2", timestamp="t", session_date="d", ok=True)
        r1.issues.append("issue_A")
        assert r2.issues == [], "Issues should be independent"

    def test_resolved_and_unresolved_lists(self):
        """resolved and unresolved default to empty."""
        r = ReconciliationResult(run_id="1", timestamp="t", session_date="d", ok=True)
        assert r.resolved == []
        assert r.unresolved == []

    def test_ok_false_when_issues_present(self):
        """Can set ok=False with issues."""
        r = ReconciliationResult(
            run_id="1", timestamp="t", session_date="d",
            ok=False, issues=["POSITION_MISMATCH: qty 50 vs 100"]
        )
        assert not r.ok
        assert len(r.issues) == 1


# ─── LiveReconciliation with mock client ──────────────────────────────────────

class TestLiveReconciliation:
    def test_reconcile_with_no_broker_positions(self, tmp_path):
        """Reconciliation with empty broker positions → ok result."""
        client = _MockTradingClientForRecon(positions=[])
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        # Create a minimal mock live_trader
        class MockLiveTrader:
            _live_trades = {}

        result = recon.reconcile(MockLiveTrader(), now=NOW)
        assert isinstance(result, ReconciliationResult)
        assert result.broker_positions_checked == 0

    def test_auth_failure_marks_not_ok(self, tmp_path):
        """Auth failure during reconciliation → result.ok is False."""
        client = _MockTradingClientForRecon(fail_auth=True)
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        result = recon.reconcile(MockLiveTrader(), now=NOW)
        assert not result.ok
        assert any("AUTH" in issue for issue in result.issues)

    def test_api_error_marks_not_ok(self, tmp_path):
        """API error during reconciliation → result.ok is False."""
        client = _MockTradingClientForRecon(fail_positions=True)
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        result = recon.reconcile(MockLiveTrader(), now=NOW)
        assert not result.ok
        assert any("API_ERROR" in issue for issue in result.issues)

    def test_last_result_stored(self, tmp_path):
        """After reconciliation, _last_result is set."""
        client = _MockTradingClientForRecon()
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        recon.reconcile(MockLiveTrader(), now=NOW)
        assert recon._last_result is not None

    def test_result_has_session_date(self, tmp_path):
        """Reconciliation result includes session date."""
        client = _MockTradingClientForRecon()
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        result = recon.reconcile(MockLiveTrader(), now=NOW)
        assert result.session_date == "2026-12-07"

    def test_result_has_unique_run_id(self, tmp_path):
        """Each reconciliation gets a unique run_id."""
        client = _MockTradingClientForRecon()
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        r1 = recon.reconcile(MockLiveTrader(), now=NOW)
        r2 = recon.reconcile(MockLiveTrader(), now=NOW)
        assert r1.run_id != r2.run_id

    def test_result_serializable_to_dict(self, tmp_path):
        """Reconciliation result can be serialized to dict."""
        client = _MockTradingClientForRecon()
        recon = LiveReconciliation(client, tmp_path, log=lambda m: None)

        class MockLiveTrader:
            _live_trades = {}

        result = recon.reconcile(MockLiveTrader(), now=NOW)
        d = result.to_dict()
        assert isinstance(d, dict)
        assert "ok" in d
        assert "run_id" in d

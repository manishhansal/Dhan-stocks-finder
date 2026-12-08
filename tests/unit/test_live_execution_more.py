"""Additional live_execution.py tests — push coverage from 69% to ~75%.

Covers LiveOrderManager pure methods and OrderRecord update behavior.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import uuid
from pathlib import Path

import pytest

from quantedge.live_config import LiveConfig
from quantedge.live_execution import OrderRecord, ExecutionIntentRegistry, LiveOrderManager
from quantedge.states import LiveOrderState


def _make_order_record(paper_trade_id="pt-01", purpose="ENTRY", **kwargs) -> OrderRecord:
    defaults = dict(
        order_record_id=str(uuid.uuid4()),
        paper_trade_id=paper_trade_id,
        live_trade_id=str(uuid.uuid4()),
        correlation_id=f"CID-{uuid.uuid4().hex[:8]}",
        purpose=purpose,
        security_id="9999",
        exchange_segment="NSE_FNO",
        transaction_type="BUY",
        requested_qty=500,
        product_type="INTRADAY",
        order_type="LIMIT",
        limit_price=20.0,
    )
    defaults.update(kwargs)
    return OrderRecord(**defaults)


# ─── OrderRecord state transitions ───────────────────────────────────────────

class TestOrderRecordStateMachine:
    def test_created_to_pending(self):
        r = _make_order_record()
        r.state = LiveOrderState.PENDING
        assert r.is_active
        assert not r.is_terminal

    def test_pending_to_filled(self):
        r = _make_order_record(state=LiveOrderState.PENDING)
        r.state = LiveOrderState.FILLED
        r.filled_qty = 500
        r.pending_qty = 0
        assert r.is_terminal
        assert not r.is_active

    def test_failed_state_is_terminal(self):
        r = _make_order_record(state=LiveOrderState.FAILED)
        assert r.is_terminal

    def test_expired_state_is_terminal(self):
        r = _make_order_record(state=LiveOrderState.EXPIRED)
        assert r.is_terminal

    def test_modify_pending_is_active(self):
        r = _make_order_record(state=LiveOrderState.MODIFY_PENDING)
        assert r.is_active

    def test_cancel_pending_is_active(self):
        r = _make_order_record(state=LiveOrderState.CANCEL_PENDING)
        assert r.is_active

    def test_reprice_count_starts_zero(self):
        r = _make_order_record()
        assert r.reprice_count == 0

    def test_executions_starts_empty(self):
        r = _make_order_record()
        assert r.executions == []

    def test_to_dict_has_executions(self):
        r = _make_order_record()
        d = r.to_dict()
        assert "executions" in d
        assert isinstance(d["executions"], list)


# ─── ExecutionIntentRegistry — update_broker_order_id ───────────────────────

class TestExecutionIntentRegistryUpdate:
    def test_update_broker_order_id(self, tmp_path):
        """update_broker_order_id() persists the broker order ID."""
        path = tmp_path / "intents.json"
        reg = ExecutionIntentRegistry(path, log=lambda m: None)
        rec = _make_order_record("pt-upd")
        reg.register_intent("pt-upd", "ENTRY", rec)
        reg.update_broker_order_id("pt-upd", "ENTRY", "BROKER-123", "PENDING")
        # Verify the broker order ID was persisted
        data = json.loads(path.read_text())
        entry = data["records"].get("pt-upd:ENTRY", {})
        assert entry.get("broker_order_id") == "BROKER-123"

    def test_registry_with_exit_intent(self, tmp_path):
        """Registry correctly stores exit intents."""
        path = tmp_path / "intents.json"
        reg = ExecutionIntentRegistry(path, log=lambda m: None)
        rec = _make_order_record("pt-exit", purpose="EXIT:0")
        reg.register_intent("pt-exit", "EXIT:0", rec)
        assert reg.has_exit("pt-exit", attempt=0)
        assert not reg.has_exit("pt-exit", attempt=1)

    def test_multiple_intents_persist(self, tmp_path):
        """Multiple intents for different trades are stored independently."""
        path = tmp_path / "intents.json"
        reg = ExecutionIntentRegistry(path, log=lambda m: None)
        for i in range(3):
            rec = _make_order_record(f"pt-{i}")
            reg.register_intent(f"pt-{i}", "ENTRY", rec)
        for i in range(3):
            assert reg.has_entry(f"pt-{i}")


# ─── LiveOrderManager construction ───────────────────────────────────────────

class TestLiveOrderManagerConstruction:
    def test_construction_with_mock_client(self, tmp_path):
        """LiveOrderManager can be constructed with a mock trading client."""
        from mocks.dhan import MockTradingClient
        cfg = LiveConfig()
        client = MockTradingClient()
        mgr = LiveOrderManager(client, cfg, tmp_path, log=lambda m: None)
        assert mgr is not None

    def test_all_active_orders_empty_initially(self, tmp_path):
        """all_active_orders() returns empty list initially."""
        from mocks.dhan import MockTradingClient
        cfg = LiveConfig()
        client = MockTradingClient()
        mgr = LiveOrderManager(client, cfg, tmp_path, log=lambda m: None)
        active = list(mgr.all_active_orders())
        assert active == []

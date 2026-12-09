"""Tests for live_execution.py and scorer.py — coverage improvements.

live_execution.py: 66% → 75%+ (OrderRecord, ExecutionIntentRegistry)
scorer.py: 75% → 85%+ (TradeOpportunityScorer dimensions)
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import uuid
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.live_execution import OrderRecord, ExecutionIntentRegistry
from quantedge.scorer import TradeOpportunityScorer
from quantedge.states import (
    LiveOrderState, DetailedRegimeState, OptionQuality, OpportunityType,
)

NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)
CFG = Config()


# ─── OrderRecord ─────────────────────────────────────────────────────────────

class TestOrderRecord:
    def _make_record(self, **kwargs) -> OrderRecord:
        defaults = dict(
            order_record_id=str(uuid.uuid4()),
            paper_trade_id=str(uuid.uuid4()),
            live_trade_id=str(uuid.uuid4()),
            correlation_id=f"CID-{uuid.uuid4().hex[:8]}",
            purpose="ENTRY",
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

    def test_initial_state_is_created(self):
        r = self._make_record()
        assert r.state == LiveOrderState.CREATED

    def test_is_terminal_for_filled(self):
        r = self._make_record(state=LiveOrderState.FILLED)
        assert r.is_terminal

    def test_is_terminal_for_cancelled(self):
        r = self._make_record(state=LiveOrderState.CANCELLED)
        assert r.is_terminal

    def test_is_terminal_for_rejected(self):
        r = self._make_record(state=LiveOrderState.REJECTED)
        assert r.is_terminal

    def test_not_terminal_for_pending(self):
        r = self._make_record(state=LiveOrderState.PENDING)
        assert not r.is_terminal

    def test_is_active_for_pending(self):
        r = self._make_record(state=LiveOrderState.PENDING)
        assert r.is_active

    def test_is_active_for_partially_filled(self):
        r = self._make_record(state=LiveOrderState.PARTIALLY_FILLED)
        assert r.is_active

    def test_not_active_for_filled(self):
        r = self._make_record(state=LiveOrderState.FILLED)
        assert not r.is_active

    def test_to_dict_includes_all_fields(self):
        r = self._make_record()
        d = r.to_dict()
        assert "order_record_id" in d
        assert "state" in d
        assert isinstance(d["state"], str)

    def test_to_dict_state_is_string(self):
        r = self._make_record(state=LiveOrderState.PENDING)
        d = r.to_dict()
        assert isinstance(d["state"], str)

    def test_zero_filled_qty_initially(self):
        r = self._make_record()
        assert r.filled_qty == 0
        assert r.avg_fill_price == 0.0


# ─── ExecutionIntentRegistry ─────────────────────────────────────────────────

class TestExecutionIntentRegistry:
    def _make_registry(self, tmp_path: Path) -> ExecutionIntentRegistry:
        path = tmp_path / "intents.json"
        return ExecutionIntentRegistry(path, log=lambda m: None)

    def _make_record(self, paper_trade_id: str = "pt-001") -> OrderRecord:
        return OrderRecord(
            order_record_id=str(uuid.uuid4()),
            paper_trade_id=paper_trade_id,
            live_trade_id=str(uuid.uuid4()),
            correlation_id=f"CID-{uuid.uuid4().hex[:8]}",
            purpose="ENTRY",
            security_id="9999",
            exchange_segment="NSE_FNO",
            transaction_type="BUY",
            requested_qty=500,
            product_type="INTRADAY",
            order_type="LIMIT",
            limit_price=20.0,
        )

    def test_no_entry_initially(self, tmp_path):
        """Registry starts empty."""
        reg = self._make_registry(tmp_path)
        assert not reg.has_entry("pt-001")

    def test_register_intent_creates_entry(self, tmp_path):
        """Registering an intent makes has_entry() return True."""
        reg = self._make_registry(tmp_path)
        rec = self._make_record("pt-002")
        reg.register_intent("pt-002", "ENTRY", rec)
        assert reg.has_entry("pt-002")

    def test_get_entry_returns_registered(self, tmp_path):
        """get_entry() returns the registered intent."""
        reg = self._make_registry(tmp_path)
        rec = self._make_record("pt-003")
        reg.register_intent("pt-003", "ENTRY", rec)
        entry = reg.get_entry("pt-003")
        assert entry is not None
        assert "order_record_id" in entry

    def test_get_entry_returns_none_for_unknown(self, tmp_path):
        """get_entry() returns None for unknown paper_trade_id."""
        reg = self._make_registry(tmp_path)
        assert reg.get_entry("unknown") is None

    def test_registry_persists_to_disk(self, tmp_path):
        """Registered intents are persisted to the JSON file."""
        reg = self._make_registry(tmp_path)
        rec = self._make_record("pt-004")
        reg.register_intent("pt-004", "ENTRY", rec)
        # Read from disk
        path = tmp_path / "intents.json"
        assert path.exists()
        data = json.loads(path.read_text())
        assert "records" in data
        assert "pt-004:ENTRY" in data["records"]

    def test_registry_loads_existing_on_init(self, tmp_path):
        """Registry loads existing intents from disk on initialization."""
        # Pre-populate the file
        path = tmp_path / "intents.json"
        path.write_text(json.dumps({
            "records": {
                "pt-005:ENTRY": {
                    "order_record_id": "oid-1",
                    "correlation_id": "cid-1",
                    "state": "CREATED",
                    "broker_order_id": "",
                    "submitted_at": "",
                }
            }
        }))
        reg = ExecutionIntentRegistry(path, log=lambda m: None)
        assert reg.has_entry("pt-005")

    def test_has_exit_false_before_registration(self, tmp_path):
        """has_exit() returns False before any exit is registered."""
        reg = self._make_registry(tmp_path)
        assert not reg.has_exit("pt-006")


# ─── TradeOpportunityScorer ───────────────────────────────────────────────────

class _MockSig:
    """Minimal mock signal for scoring tests."""
    def __init__(self, side="LONG", composite=70.0, opt_quality_vwap=True):
        from quantedge.states import OptionQuality
        self.side = side
        self.base_composite = composite if side == "LONG" else -composite
        self.opt_quality = OptionQuality.ABOVE_VWAP if opt_quality_vwap else OptionQuality.BUYER_TRAP
        self.ce_directional_factor = 0.5 if side == "LONG" else -0.5
        self.pe_directional_factor = -0.5 if side == "LONG" else 0.5
        self.detailed_regime = DetailedRegimeState.STRONG_BULLISH if side == "LONG" else DetailedRegimeState.STRONG_BEARISH
        self.opportunity_type = OpportunityType.TREND_CONTINUATION
        self.option_vwap = 19.0
        self.option = {
            "entry": 20.0, "stop": 16.0, "t1": 26.0, "t2": 32.0,
            "spread_pct": 1.5, "oi": 100_000, "volume": 5000, "lot": 500,
            "security_id": "9999",
        }

        class FakeEv:
            passes = True
            rvol = 2.0
            activity = 70.0
            vel = 0.8
            comps = {}
        self.ev = FakeEv()

        class FakeStock:
            is_index = False
            symbol = "TEST"
        self.stock = FakeStock()


class TestTradeOpportunityScorer:
    def test_scorer_instantiation(self):
        """TradeOpportunityScorer can be instantiated with default Config."""
        scorer = TradeOpportunityScorer(CFG)
        assert scorer is not None

    def test_score_returns_opportunity_score_object(self):
        """score() returns an OpportunityScore."""
        from quantedge.scorer import OpportunityScore
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert isinstance(result, OpportunityScore)

    def test_score_has_opportunity_score(self):
        """score() output has opportunity_score in [0, 100]."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert 0.0 <= result.opportunity_score <= 100.0

    def test_data_degraded_on_stale_quote(self):
        """Very stale quote → DATA_DEGRADED verdict."""
        from quantedge.scorer import VERDICT_DATA_DEGRADED
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=120.0,  # very stale
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert result.verdict == VERDICT_DATA_DEGRADED

    def test_inf_quote_age_is_not_data_degraded(self):
        """quote_age_s=inf (no LTP timestamp) must NOT produce DATA_DEGRADED.

        Regression test for the unreachable-elif bug: float("inf") > 30.0 is True,
        so placing the stale check before the inf check silently kills every signal
        whose option security_id has not yet appeared in extra_ltp — i.e. every new
        entry candidate — marking it DATA_DEGRADED and blocking all paper trades.
        """
        from quantedge.scorer import VERDICT_DATA_DEGRADED
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=float("inf"),
                              profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert result.verdict != VERDICT_DATA_DEGRADED, (
            "quote_age_s=inf must be treated as LTP_ONLY (unknown freshness), "
            "not as a stale/degraded quote that blocks all entries"
        )
        assert result.data_confidence == 60.0  # LTP_ONLY confidence level
        assert not result.is_data_degraded

    def test_buyer_trap_produces_low_score(self):
        """BUYER_TRAP option quality → low opportunity score or degraded verdict."""
        scorer = TradeOpportunityScorer(CFG)
        sig_good = _MockSig(opt_quality_vwap=True)
        sig_trap = _MockSig(opt_quality_vwap=False)  # BUYER_TRAP
        r_good = scorer.score(sig_good, mood_score=0.0, quote_age_s=5.0,
                              profit_target_rs=1500.0, loss_limit_rs=1000.0)
        r_trap = scorer.score(sig_trap, mood_score=0.0, quote_age_s=5.0,
                              profit_target_rs=1500.0, loss_limit_rs=1000.0)
        # BUYER_TRAP should score lower or produce a less favorable verdict
        assert (r_trap.opportunity_score <= r_good.opportunity_score or
                r_trap.verdict in ("REJECTED", "DATA_DEGRADED", "UNCALIBRATED"))

    def test_strong_signal_scores_well(self):
        """Strong bullish signal scores higher than weak signal."""
        scorer = TradeOpportunityScorer(CFG)
        strong = _MockSig(composite=90.0)
        weak = _MockSig(composite=55.0)
        r_strong = scorer.score(strong, mood_score=50.0, quote_age_s=2.0,
                               profit_target_rs=1500.0, loss_limit_rs=1000.0)
        r_weak = scorer.score(weak, mood_score=0.0, quote_age_s=20.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert r_strong.opportunity_score >= r_weak.opportunity_score

    def test_verdict_is_string(self):
        """verdict must be a string."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert isinstance(result.verdict, str)

    def test_to_dict_serializable(self):
        """to_dict() output must be JSON-serializable."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        d = result.to_dict()
        json.dumps(d)  # should not raise

    def test_all_dimension_scores_in_range(self):
        """All 5 dimension scores must be in [0, 100]."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        for dim in [result.directional_confidence, result.market_confirmation,
                    result.option_quality, result.execution_quality_score, result.entry_timing]:
            assert 0.0 <= dim <= 100.0, f"Dimension {dim} out of [0, 100]"

    def test_pe_signal_also_scores(self):
        """SHORT (PE buying) signal also gets a valid score."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig(side="SHORT", composite=70.0)
        result = scorer.score(sig, mood_score=-30.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert 0.0 <= result.opportunity_score <= 100.0
        assert result.verdict in ("EXECUTABLE", "PROVISIONAL", "UNCALIBRATED",
                                   "DATA_DEGRADED", "REJECTED")

    def test_calibration_note_in_output(self):
        """Score output includes calibration note."""
        scorer = TradeOpportunityScorer(CFG)
        sig = _MockSig()
        result = scorer.score(sig, mood_score=0.0, quote_age_s=5.0,
                             profit_target_rs=1500.0, loss_limit_rs=1000.0)
        assert "UNCALIBRATED" in result.calibration_note or len(result.calibration_note) > 0

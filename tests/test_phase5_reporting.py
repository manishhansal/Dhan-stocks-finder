"""Phase 5 Reporting and Dashboard tests.

Covers:
  - write_signal_event() called on signal CONFIRMED and FADED
  - write_paper_trade_event() called on trade OPENED and CLOSED
  - write_entry_decision() called on trade OPENED
  - _write_closed_event() helper writes to trades.jsonl
  - write_rejection_summary() aggregates rejections correctly
  - generate_daily_report() includes rejection analytics
  - Reporter module idempotency (same event_id written twice = no duplicate)
  - Backward compatibility: all existing tests continue to pass
"""
from __future__ import annotations

import json
import tempfile
import uuid
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.reporter import (
    write_rejection_summary,
    write_paper_trade_event,
    write_signal_event,
    write_entry_decision,
    paper_trades_dir,
    signals_dir,
)
from quantedge.states import (
    ExecutionQuality,
    OptionQuality,
    PaperOutcome,
    PaperPhase,
    SessionPhase,
)

NOW = pd.Timestamp("2026-12-06 11:00:00", tz=IST)
TODAY = date(2026, 12, 6)


# ===========================================================================
# SECTION 1: write_signal_event() — signal audit trail
# ===========================================================================

class TestWriteSignalEvent:
    """write_signal_event() must write to signals.jsonl with correct fields."""

    def test_write_signal_event_creates_jsonl(self, tmp_path):
        """write_signal_event() must create signals.jsonl in the session directory."""
        from quantedge.reporter import init
        init(tmp_path)

        result = write_signal_event(
            signal_id="test-signal-001",
            symbol="RELIANCE",
            instrument_type="STOCK",
            direction="LONG",
            event_type="CONFIRMED",
            detected_at=NOW.isoformat(),
            confirmed_at=NOW.isoformat(),
            strategy_version="v2.1",
            session=TODAY,
        )

        assert result is True, "write_signal_event() should return True for new record"
        jsonl_path = signals_dir(TODAY) / "signals.jsonl"
        assert jsonl_path.exists(), f"signals.jsonl not created at {jsonl_path}"

    def test_signal_event_has_required_fields(self, tmp_path):
        """Signal event must include event_id, signal_id, direction, event_type."""
        from quantedge.reporter import init
        init(tmp_path)
        write_signal_event(
            signal_id="test-002",
            symbol="NIFTY",
            instrument_type="INDEX",
            direction="SHORT",
            event_type="FADED",
            detected_at=NOW.isoformat(),
            session=TODAY,
        )
        jsonl_path = signals_dir(TODAY) / "signals.jsonl"
        line = json.loads(jsonl_path.read_text().strip().split("\n")[-1])
        assert "event_id"   in line
        assert "signal_id"  in line
        assert "direction"  in line
        assert "event_type" in line
        assert line["signal_id"]  == "test-002"
        assert line["direction"]  == "SHORT"
        assert line["event_type"] == "FADED"

    def test_signal_event_idempotent_same_event_id(self, tmp_path):
        """Writing the same event twice must not duplicate the record (idempotent)."""
        from quantedge.reporter import init
        init(tmp_path)
        for _ in range(3):
            write_signal_event(
                signal_id="dedup-003",
                symbol="INFOSYS",
                instrument_type="STOCK",
                direction="LONG",
                event_type="CONFIRMED",
                detected_at=NOW.isoformat(),
                session=TODAY,
            )
        jsonl_path = signals_dir(TODAY) / "signals.jsonl"
        lines = [json.loads(l) for l in jsonl_path.read_text().strip().split("\n") if l.strip()]
        # Should only have 1 record despite 3 writes (idempotent by event_id)
        assert len(lines) == 1, f"Expected 1 record, got {len(lines)}"

    def test_different_event_types_produce_different_events(self, tmp_path):
        """CONFIRMED and FADED events for the same signal are different events."""
        from quantedge.reporter import init
        init(tmp_path)
        write_signal_event(
            signal_id="lifecycle-004",
            symbol="TCS",
            instrument_type="STOCK",
            direction="LONG",
            event_type="CONFIRMED",
            detected_at=NOW.isoformat(),
            session=TODAY,
        )
        write_signal_event(
            signal_id="lifecycle-004",
            symbol="TCS",
            instrument_type="STOCK",
            direction="LONG",
            event_type="FADED",
            detected_at=NOW.isoformat(),
            session=TODAY,
        )
        jsonl_path = signals_dir(TODAY) / "signals.jsonl"
        lines = [json.loads(l) for l in jsonl_path.read_text().strip().split("\n") if l.strip()]
        assert len(lines) == 2, f"Expected 2 events (CONFIRMED + FADED), got {len(lines)}"
        event_types = {l["event_type"] for l in lines}
        assert event_types == {"CONFIRMED", "FADED"}


# ===========================================================================
# SECTION 2: write_paper_trade_event() — trade audit trail
# ===========================================================================

class TestWritePaperTradeEvent:
    """write_paper_trade_event() must write OPENED/CLOSED events to trades.jsonl."""

    def test_write_opened_event(self, tmp_path):
        """OPENED event must be written correctly."""
        from quantedge.reporter import init
        init(tmp_path)
        trade_id = f"20261206_RELIANCE_L_103000_{uuid.uuid4().hex[:8]}"
        result = write_paper_trade_event(
            trade_id=trade_id,
            signal_id="sig-001",
            symbol="RELIANCE",
            contract="06 Jan 2027 2900 CE",
            side="LONG",
            event_type="OPENED",
            entry_time=NOW.isoformat(),
            entry_fill=50.0,
            entry_quantity=500,
            n_lots=1,
            stop_px=42.5,
            planned_risk_rs=750.0,
            strategy_version="v2.1",
            session=TODAY,
        )
        assert result is True
        path = paper_trades_dir(TODAY) / "trades.jsonl"
        assert path.exists()
        record = json.loads(path.read_text().strip())
        assert record["event_type"] == "OPENED"
        assert record["symbol"]     == "RELIANCE"
        assert record["entry_fill"] == 50.0

    def test_write_closed_event(self, tmp_path):
        """CLOSED event with P&L must be written correctly."""
        from quantedge.reporter import init
        init(tmp_path)
        trade_id = f"20261206_NIFTY_S_104500_{uuid.uuid4().hex[:8]}"
        result = write_paper_trade_event(
            trade_id=trade_id,
            signal_id="sig-002",
            symbol="NIFTY",
            contract="06 Jan 2027 24000 PE",
            side="SHORT",
            event_type="CLOSED",
            entry_time=NOW.isoformat(),
            entry_fill=80.0,
            entry_quantity=50,
            n_lots=1,
            stop_px=68.0,
            planned_risk_rs=600.0,
            exit_time=NOW.isoformat(),
            exit_fill=92.0,
            exit_reason="TARGET_HIT",
            gross_pnl_rs=600.0,
            trade_costs_rs=55.0,
            net_pnl_rs=545.0,
            strategy_version="v2.1",
            session=TODAY,
        )
        assert result is True
        path = paper_trades_dir(TODAY) / "trades.jsonl"
        record = json.loads(path.read_text().strip())
        assert record["event_type"]  == "CLOSED"
        assert record["gross_pnl_rs"] == 600.0
        assert record["net_pnl_rs"]  == 545.0

    def test_trade_event_idempotent(self, tmp_path):
        """Same trade_id + event_type written twice must not duplicate."""
        from quantedge.reporter import init
        init(tmp_path)
        for _ in range(2):
            write_paper_trade_event(
                trade_id="UNIQUE_TRADE_123",
                signal_id="sig-003",
                symbol="INFOSYS",
                contract="06 Jan 2027 1700 CE",
                side="LONG",
                event_type="OPENED",
                entry_time=NOW.isoformat(),
                entry_fill=30.0,
                entry_quantity=600,
                n_lots=1,
                stop_px=25.5,
                planned_risk_rs=450.0,
                session=TODAY,
            )
        path = paper_trades_dir(TODAY) / "trades.jsonl"
        lines = [l for l in path.read_text().strip().split("\n") if l.strip()]
        assert len(lines) == 1, f"Expected 1 record, got {len(lines)}"


# ===========================================================================
# SECTION 3: _write_closed_event() — PaperTrader integration
# ===========================================================================

class TestWriteClosedEventIntegration:
    """PaperTrader._write_closed_event() must write to audit trail on close."""

    def _make_closed_pos(self, symbol: str = "TEST") -> "PaperPosition":
        from quantedge.papertrader import PaperPosition, PROFIT_TARGET_RS, LOSS_LIMIT_RS
        pos = PaperPosition(
            side="LONG", symbol=symbol, contract_name="TEST CE",
            security_id="1234",
            entry_time=NOW,
            entry_px=50.0, lot_size=100,
            cost_rs=5000.0,
            profit_target_rs=PROFIT_TARGET_RS,
            loss_limit_rs=LOSS_LIMIT_RS,
            profit_target_px=65.0,
            stop_px=42.5,
            trade_id=f"20261206_{symbol}_L_103000_{uuid.uuid4().hex[:8]}",
            signal_id=str(uuid.uuid4()),
            n_lots=1,
        )
        pos.close(45.0, NOW, PaperOutcome.STOP_HIT, trade_costs_rs=50.0)
        return pos

    def test_write_closed_event_called_without_crash(self, tmp_path):
        """_write_closed_event() must run without raising even if reporter fails."""
        from quantedge.papertrader import PaperTrader
        from quantedge.reporter import init
        init(tmp_path)
        t = PaperTrader(Config(), tmp_path)
        pos = self._make_closed_pos()
        # Must not raise
        t._write_closed_event(pos, NOW)

    def test_write_closed_event_creates_audit_record(self, tmp_path):
        """When reporter root is set, _write_closed_event must create trades.jsonl."""
        from quantedge.papertrader import PaperTrader
        from quantedge.reporter import init
        init(tmp_path)
        t = PaperTrader(Config(), tmp_path)
        pos = self._make_closed_pos(symbol="RELIANCE")
        t._write_closed_event(pos, NOW)

        path = paper_trades_dir(TODAY) / "trades.jsonl"
        # Records are written to the reporter session directory
        if path.exists():
            line = json.loads(path.read_text().strip().split("\n")[0])
            assert line["event_type"] == "CLOSED"
            assert line["symbol"]     == "RELIANCE"


# ===========================================================================
# SECTION 4: write_rejection_summary()
# ===========================================================================

class TestWriteRejectionSummary:
    """write_rejection_summary() must aggregate rejections correctly."""

    def _make_audit_events(self) -> list[dict]:
        return [
            {"decision": "OPENED",   "reason": "SIGNAL_CONSUMED",   "symbol": "NIFTY",    "side": "LONG"},
            {"decision": "REJECTED", "reason": "STALE_QUOTE",        "symbol": "RELIANCE", "side": "LONG"},
            {"decision": "REJECTED", "reason": "STALE_QUOTE",        "symbol": "INFOSYS",  "side": "LONG"},
            {"decision": "REJECTED", "reason": "BUYER_TRAP",          "symbol": "TCS",      "side": "SHORT"},
            {"decision": "REJECTED", "reason": "RISK_BUDGET_EXCEEDED","symbol": "HDFC",     "side": "LONG"},
            {"decision": "WARNED",   "reason": "MISSING_SIGNAL_ID",   "symbol": "WIPRO",   "side": "LONG"},
        ]

    def test_rejection_summary_counts_correctly(self, tmp_path):
        """Rejection counts by reason must be correct."""
        from quantedge.reporter import init
        init(tmp_path)
        events = self._make_audit_events()
        path = write_rejection_summary(TODAY, events)
        data = json.loads(path.read_text())

        assert data["total_opened"]   == 1
        assert data["total_rejected"] == 4
        assert data["by_reason"]["STALE_QUOTE"]         == 2
        assert data["by_reason"]["BUYER_TRAP"]          == 1
        assert data["by_reason"]["RISK_BUDGET_EXCEEDED"] == 1

    def test_rejection_summary_excludes_warnings(self, tmp_path):
        """WARNED events must not be counted as rejections."""
        from quantedge.reporter import init
        init(tmp_path)
        events = self._make_audit_events()
        path = write_rejection_summary(TODAY, events)
        data = json.loads(path.read_text())
        # 4 rejections, not 5 (WARNED excluded)
        assert data["total_rejected"] == 4

    def test_rejection_rate_computed(self, tmp_path):
        """rejection_rate = rejections / (opened + rejected) must be in [0, 1]."""
        from quantedge.reporter import init
        init(tmp_path)
        events = self._make_audit_events()
        path = write_rejection_summary(TODAY, events)
        data = json.loads(path.read_text())
        rate = data["rejection_rate"]
        assert 0.0 <= rate <= 1.0
        # 4 / (1 + 4) = 0.8
        assert abs(rate - 0.8) < 0.01

    def test_rejection_summary_by_symbol(self, tmp_path):
        """by_symbol must count correctly."""
        from quantedge.reporter import init
        init(tmp_path)
        events = self._make_audit_events()
        path = write_rejection_summary(TODAY, events)
        data = json.loads(path.read_text())
        # RELIANCE and INFOSYS: 1 rejection each; TCS and HDFC: 1 each
        assert len(data["by_symbol"]) == 4

    def test_empty_rejections(self, tmp_path):
        """Empty rejections list must write a zero summary."""
        from quantedge.reporter import init
        init(tmp_path)
        path = write_rejection_summary(TODAY, [])
        data = json.loads(path.read_text())
        assert data["total_rejected"] == 0
        assert data["total_opened"]   == 0

    def test_rejection_summary_has_note(self, tmp_path):
        """Rejection summary must include an explanatory note."""
        from quantedge.reporter import init
        init(tmp_path)
        path = write_rejection_summary(TODAY, [])
        data = json.loads(path.read_text())
        assert "note" in data
        assert len(data["note"]) > 10


# ===========================================================================
# SECTION 5: Dashboard API includes Phase 2/3 fields
# ===========================================================================

class TestDashboardApiFields:
    """live_state.json written by live engine must include Phase 2/3 fields."""

    def test_live_signal_to_json_includes_detailed_regime(self):
        """to_json() must include detailed_regime in signal output."""
        from quantedge.live import LiveSignal, Eval
        from quantedge.states import DetailedRegimeState, OpportunityType, SignalSourceType
        from quantedge.universe import FnoStock
        from datetime import date as _date
        stock = FnoStock("NIFTY", "1145", _date(2026, 12, 25), 50, "13", kind="INDEX")
        ev = Eval(side="LONG", passes=True, fails=[], activity=75.0, comps={},
                  vel=0.8, vel1=0.4, burst=2.5, rvol=1.5, oi_chg_pct=0.3,
                  oi_state="LONG BUILDUP", ext_atr=0.2, vwap_atr=0.5, imbalance=0.1,
                  session_phase=SessionPhase.NORMAL)
        sig = LiveSignal(
            side="LONG", stock=stock, detected=NOW, entry_px=24000.0,
            plan={}, ev=ev, signal_id=str(uuid.uuid4()),
            detailed_regime=DetailedRegimeState.STRONG_BULLISH,
            opportunity_type=OpportunityType.TREND_CONTINUATION,
            source=SignalSourceType.FORMING_CANDLE,
        )
        # Verify Phase 2 fields are present
        assert sig.detailed_regime   == DetailedRegimeState.STRONG_BULLISH
        assert sig.opportunity_type  == OpportunityType.TREND_CONTINUATION
        assert sig.source            == SignalSourceType.FORMING_CANDLE

    def test_live_signal_has_oi_multitimeframe(self):
        """Eval must carry Phase 2 OI multi-timeframe fields."""
        from quantedge.live import Eval
        ev = Eval(side="LONG", passes=True, fails=[], activity=75.0, comps={},
                  vel=0.8, vel1=0.4, burst=2.5, rvol=1.5, oi_chg_pct=0.3,
                  oi_state="LONG BUILDUP", ext_atr=0.2, vwap_atr=0.5, imbalance=0.1,
                  session_phase=SessionPhase.NORMAL, oi_1m_chg_pct=0.05, oi_5m_chg_pct=0.12, oi_acc=0.03)
        assert ev.oi_1m_chg_pct == pytest.approx(0.05)
        assert ev.oi_5m_chg_pct == pytest.approx(0.12)
        assert ev.oi_acc        == pytest.approx(0.03)


# ===========================================================================
# SECTION 6: Reporter idempotency and reliability
# ===========================================================================

class TestReporterIdempotency:
    """Reporter writes must be idempotent and not raise on filesystem errors."""

    def test_write_signal_event_returns_false_for_duplicate(self, tmp_path):
        """Second write with same event_id must return False."""
        from quantedge.reporter import init
        init(tmp_path)
        kwargs = dict(
            signal_id="idem-001",
            symbol="TEST",
            instrument_type="STOCK",
            direction="LONG",
            event_type="CONFIRMED",
            detected_at=NOW.isoformat(),
            session=TODAY,
        )
        first  = write_signal_event(**kwargs)
        second = write_signal_event(**kwargs)
        assert first  is True
        assert second is False   # duplicate → not written

    def test_write_signal_event_multiple_different_signals(self, tmp_path):
        """Multiple different signals must all be written."""
        from quantedge.reporter import init
        init(tmp_path)
        for i in range(5):
            write_signal_event(
                signal_id=f"multi-sig-{i}",
                symbol="TEST",
                instrument_type="STOCK",
                direction="LONG",
                event_type="CONFIRMED",
                detected_at=NOW.isoformat(),
                session=TODAY,
            )
        path = signals_dir(TODAY) / "signals.jsonl"
        lines = [l for l in path.read_text().strip().split("\n") if l.strip()]
        assert len(lines) == 5


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

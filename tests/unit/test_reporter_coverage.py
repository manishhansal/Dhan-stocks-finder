"""Tests for quantedge/reporter.py — raises coverage from 66% to ~82%.

Covers _EventLog, write_signal_event, write_paper_trade_event, write_entry_decision,
path helpers, and bootstrap_reports_dir. The conftest.py reporter redirect means
these tests write to a temp directory (never to production reports/).
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import uuid
from datetime import date
from pathlib import Path

import pytest

import quantedge.reporter as reporter_module
from quantedge.reporter import (
    write_signal_event, write_paper_trade_event, write_entry_decision,
    signals_dir, paper_trades_dir, daily_dir, audit_dir,
    bootstrap_reports_dir, _EventLog, _write_json, _write_text,
    _session_date, _now_ist, _event_id, _make_base, SCHEMA_VERSION,
)

SESSION = date(2026, 12, 7)


# ─── Path helpers ─────────────────────────────────────────────────────────────

class TestPathHelpers:
    def test_signals_dir_structure(self):
        """signals_dir() should be {root}/signals/YYYY/MM/YYYY-MM-DD."""
        d = signals_dir(SESSION)
        assert "signals" in str(d)
        assert "2026" in str(d)
        assert "12" in str(d)
        assert "2026-12-07" in str(d)

    def test_paper_trades_dir_structure(self):
        """paper_trades_dir() should be {root}/paper-trades/YYYY/MM/YYYY-MM-DD."""
        d = paper_trades_dir(SESSION)
        assert "paper-trades" in str(d)
        assert "2026-12-07" in str(d)

    def test_daily_dir_structure(self):
        d = daily_dir(SESSION)
        assert "daily" in str(d)

    def test_audit_dir_structure(self):
        d = audit_dir(SESSION)
        assert "audit" in str(d)

    def test_all_dirs_use_same_root(self):
        """All path helpers use the same reports_root()."""
        from quantedge.reporter import reports_root
        root = reports_root()
        assert signals_dir(SESSION).is_relative_to(root)
        assert paper_trades_dir(SESSION).is_relative_to(root)
        assert daily_dir(SESSION).is_relative_to(root)
        assert audit_dir(SESSION).is_relative_to(root)


# ─── Utility functions ────────────────────────────────────────────────────────

class TestUtilityFunctions:
    def test_now_ist_returns_iso_string(self):
        result = _now_ist()
        assert isinstance(result, str)
        # Should be a valid ISO timestamp
        from datetime import datetime
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(result)
        assert dt.tzinfo is not None

    def test_session_date_returns_date(self):
        result = _session_date()
        assert isinstance(result, date)

    def test_event_id_format(self):
        """event_id = prefix_uid."""
        result = _event_id("sig", "abc123_DETECTED_20261207")
        assert result.startswith("sig_")
        assert "abc123" in result

    def test_make_base_includes_schema_version(self):
        base = _make_base("test_schema")
        assert base["schema_version"] == SCHEMA_VERSION
        assert base["schema"] == "test_schema"
        assert "written_at" in base

    def test_schema_version_is_string(self):
        assert isinstance(SCHEMA_VERSION, str)
        assert len(SCHEMA_VERSION) > 0


# ─── _EventLog ────────────────────────────────────────────────────────────────

class TestEventLog:
    def test_append_to_new_file(self):
        """Appending to a non-existent file creates it."""
        path = reporter_module.signals_dir(SESSION) / "test_events.jsonl"
        log = _EventLog(path)
        result = log.append({"event_id": "test_001", "data": "hello"})
        assert result is True
        assert path.exists()

    def test_append_duplicate_returns_false(self):
        """Appending the same event_id twice returns False on second attempt."""
        path = reporter_module.signals_dir(SESSION) / "dedup_test.jsonl"
        log = _EventLog(path)
        log.append({"event_id": "dedup_001", "data": "first"})
        result = log.append({"event_id": "dedup_001", "data": "second"})
        assert result is False
        # Only one line should be in the file
        lines = path.read_text().strip().split("\n")
        assert len(lines) == 1

    def test_append_without_event_id_always_writes(self):
        """Records without event_id are always appended (no dedup)."""
        path = reporter_module.signals_dir(SESSION) / "no_id.jsonl"
        log = _EventLog(path)
        for i in range(3):
            log.append({"data": f"item_{i}"})
        lines = [l for l in path.read_text().strip().split("\n") if l]
        assert len(lines) == 3

    def test_records_are_valid_json(self):
        """Each line in the JSONL file is valid JSON."""
        path = reporter_module.signals_dir(SESSION) / "valid_json.jsonl"
        log = _EventLog(path)
        events = [{"event_id": f"ev_{i}", "value": i} for i in range(5)]
        for e in events:
            log.append(e)
        for line in path.read_text().strip().split("\n"):
            parsed = json.loads(line)
            assert isinstance(parsed, dict)

    def test_load_seen_from_existing_file(self):
        """_EventLog correctly loads existing event IDs from file."""
        path = reporter_module.signals_dir(SESSION) / "reload_test.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write 3 events directly
        path.write_text(
            json.dumps({"event_id": "pre_1"}) + "\n" +
            json.dumps({"event_id": "pre_2"}) + "\n"
        )
        log = _EventLog(path)
        # Both should be seen as duplicates
        assert log.append({"event_id": "pre_1"}) is False
        assert log.append({"event_id": "pre_2"}) is False
        # New one should succeed
        assert log.append({"event_id": "pre_3"}) is True


# ─── write_signal_event() ─────────────────────────────────────────────────────

class TestWriteSignalEvent:
    def test_writes_signal_event(self):
        """write_signal_event() creates a valid JSONL entry."""
        sid = str(uuid.uuid4())
        result = write_signal_event(
            signal_id=sid,
            symbol="RELIANCE",
            instrument_type="STOCK",
            direction="LONG",
            event_type="CONFIRMED",
            detected_at="2026-12-07T10:15:00+05:30",
            confirmed_at="2026-12-07T10:16:00+05:30",
            underlying_price=2600.0,
            rvol=2.3,
            composite=72.0,
            rank=85.0,
            strategy_version="v2.1",
            session=SESSION,
        )
        assert result is True
        # Verify it's written to the correct path
        path = signals_dir(SESSION) / "signals.jsonl"
        assert path.exists()
        events = [json.loads(l) for l in path.read_text().strip().split("\n") if l]
        signal_events = [e for e in events if e.get("signal_id") == sid]
        assert len(signal_events) == 1
        assert signal_events[0]["symbol"] == "RELIANCE"
        assert signal_events[0]["direction"] == "LONG"

    def test_duplicate_event_not_written(self):
        """Same signal+event_type combination returns False on second call."""
        sid = str(uuid.uuid4())
        kwargs = dict(
            signal_id=sid, symbol="INFY", instrument_type="STOCK",
            direction="SHORT", event_type="DETECTED",
            detected_at="2026-12-07T09:30:00+05:30",
            session=SESSION,
        )
        r1 = write_signal_event(**kwargs)
        r2 = write_signal_event(**kwargs)
        assert r1 is True
        assert r2 is False

    def test_different_event_types_both_written(self):
        """DETECTED and CONFIRMED events for the same signal are both written."""
        sid = str(uuid.uuid4())
        base = dict(signal_id=sid, symbol="TCS", instrument_type="STOCK",
                    direction="LONG", detected_at="2026-12-07T10:00:00+05:30",
                    session=SESSION)
        write_signal_event(**{**base, "event_type": "DETECTED"})
        write_signal_event(**{**base, "event_type": "CONFIRMED",
                              "confirmed_at": "2026-12-07T10:01:00+05:30"})
        path = signals_dir(SESSION) / "signals.jsonl"
        events = [json.loads(l) for l in path.read_text().strip().split("\n") if l]
        tcs = [e for e in events if e.get("signal_id") == sid]
        assert len(tcs) == 2


# ─── write_paper_trade_event() ────────────────────────────────────────────────

class TestWritePaperTradeEvent:
    def test_writes_opened_event(self):
        """write_paper_trade_event() creates a valid OPENED entry."""
        tid = str(uuid.uuid4())
        sid = str(uuid.uuid4())
        write_paper_trade_event(
            trade_id=tid,
            signal_id=sid,
            symbol="HDFC",
            contract="HDFC 1700 CE",
            side="LONG",
            event_type="OPENED",
            entry_time="2026-12-07T09:45:00+05:30",
            entry_fill=85.0,
            entry_quantity=500,
            n_lots=1,
            stop_px=68.0,
            planned_risk_rs=1000.0,
            strategy_version="v2.1",
            session=SESSION,
        )
        path = paper_trades_dir(SESSION) / "trades.jsonl"
        assert path.exists()
        events = [json.loads(l) for l in path.read_text().strip().split("\n") if l]
        trade = [e for e in events if e.get("trade_id") == tid]
        assert len(trade) == 1
        assert trade[0]["symbol"] == "HDFC"
        assert trade[0]["event_type"] == "OPENED"

    def test_writes_closed_event(self):
        """CLOSED event includes exit fields."""
        tid = str(uuid.uuid4())
        write_paper_trade_event(
            trade_id=tid, signal_id="", symbol="WIPRO",
            contract="WIPRO 500 CE", side="LONG",
            event_type="CLOSED",
            entry_time="2026-12-07T10:00:00+05:30",
            entry_fill=20.0, entry_quantity=500, n_lots=1,
            stop_px=16.0, planned_risk_rs=1000.0,
            exit_time="2026-12-07T10:15:00+05:30",
            exit_fill=25.0, exit_reason="TARGET_HIT",
            gross_pnl_rs=2500.0, trade_costs_rs=55.0, net_pnl_rs=2445.0,
            strategy_version="v2.1", session=SESSION,
        )
        path = paper_trades_dir(SESSION) / "trades.jsonl"
        events = [json.loads(l) for l in path.read_text().strip().split("\n") if l]
        trade = [e for e in events if e.get("trade_id") == tid]
        assert len(trade) == 1
        assert trade[0]["exit_reason"] == "TARGET_HIT"


# ─── write_entry_decision() ───────────────────────────────────────────────────

class TestWriteEntryDecision:
    def test_writes_entry_decision(self):
        """write_entry_decision() records the entry decision."""
        tid = str(uuid.uuid4())
        write_entry_decision(
            trade_id=tid, signal_id="", symbol="BAJFINANCE",
            side="LONG", decision="OPENED",
            entry_ask=150.0, entry_fill=150.5,
            entry_quantity=200, n_lots=1,
            planned_risk_rs=950.0, estimated_costs_rs=55.0,
            planned_net_risk_rs=1005.0, stop_px=120.0,
            strategy_version="v2.1", session=SESSION,
        )
        path = paper_trades_dir(SESSION) / "entry-decisions.jsonl"
        assert path.exists()
        events = [json.loads(l) for l in path.read_text().strip().split("\n") if l]
        dec = [e for e in events if e.get("trade_id") == tid]
        assert len(dec) == 1
        assert dec[0]["decision"] == "OPENED"
        assert dec[0]["planned_risk_rs"] == pytest.approx(950.0)


# ─── _write_json() and _write_text() ─────────────────────────────────────────

class TestAtomicWriters:
    def test_write_json_creates_file(self):
        """_write_json() creates the file at the given path."""
        path = reporter_module.signals_dir(SESSION) / "test_write.json"
        data = {"key": "value", "count": 42}
        _write_json(path, data)
        assert path.exists()
        loaded = json.loads(path.read_text())
        assert loaded["key"] == "value"
        assert loaded["count"] == 42

    def test_write_json_atomic_replace(self):
        """_write_json() replaces existing file atomically."""
        path = reporter_module.signals_dir(SESSION) / "atomic_test.json"
        _write_json(path, {"v": 1})
        _write_json(path, {"v": 2})
        loaded = json.loads(path.read_text())
        assert loaded["v"] == 2
        # No .tmp file should remain
        assert not path.with_suffix(".json.tmp").exists()

    def test_write_text_creates_file(self):
        """_write_text() creates a text file."""
        path = reporter_module.signals_dir(SESSION) / "test_text.md"
        _write_text(path, "# Test Report\nContent here.")
        assert path.exists()
        assert "Test Report" in path.read_text()


# ─── bootstrap_reports_dir() ──────────────────────────────────────────────────

class TestBootstrapReportsDir:
    def test_bootstrap_creates_directories(self):
        """bootstrap_reports_dir() creates the reports directory tree."""
        from quantedge.reporter import reports_root
        result = bootstrap_reports_dir()
        # Should return the root path
        assert result.exists()
        assert result == reports_root()

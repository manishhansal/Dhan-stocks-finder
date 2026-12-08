"""Tests for dashboard.py pure functions — no HTTP server required.

Covers journal_stats(), _is_today(), _read_json(), _read_signal_history(),
_read_jsonl_report(), _read_daily_report(), _list_daily_reports().
Raises dashboard.py coverage from 28% toward ~40%.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

IST = ZoneInfo("Asia/Kolkata")

from quantedge.dashboard import (
    journal_stats, _read_json, _is_today,
    _read_signal_history, _read_jsonl_report,
    _list_daily_reports, _read_daily_report,
)


# ─── journal_stats() ─────────────────────────────────────────────────────────

class TestJournalStats:
    def _row(self, outcome="T2", pnl_r="2.00", net_r="1.80", pnl_budget="9000",
             pnl_rupees="10000"):
        return {
            "outcome": outcome,
            "pnl_r": pnl_r,
            "net_r": net_r,
            "pnl_budget": pnl_budget,
            "pnl_rupees": pnl_rupees,
        }

    def test_empty_rows(self):
        """No rows → picks=0, filled=0."""
        stats = journal_stats([])
        assert stats["picks"] == 0
        assert stats["filled"] == 0

    def test_all_no_fill(self):
        """All NO FILL rows → filled=0."""
        rows = [self._row(outcome="NO FILL"), self._row(outcome="NO DATA")]
        stats = journal_stats(rows)
        assert stats["filled"] == 0
        assert stats["picks"] == 2

    def test_mix_of_filled_and_no_fill(self):
        """Only filled outcomes counted in stats."""
        rows = [
            self._row(outcome="T2", pnl_r="2.00", net_r="1.80"),
            self._row(outcome="NO FILL"),
            self._row(outcome="STOP", pnl_r="-1.00", net_r="-1.05"),
        ]
        stats = journal_stats(rows)
        assert stats["picks"] == 3
        assert stats["filled"] == 2

    def test_win_rate_calculation(self):
        """win_rate = winners / filled."""
        rows = [
            self._row(outcome="T2", pnl_r="2.00", net_r="2.00"),
            self._row(outcome="T2", pnl_r="2.00", net_r="2.00"),
            self._row(outcome="STOP", pnl_r="-1.00", net_r="-1.00"),
        ]
        stats = journal_stats(rows)
        assert abs(stats["win_rate"] - 2/3) < 0.01

    def test_avg_r_calculation(self):
        """avg_r = mean of net_r values."""
        rows = [
            self._row(outcome="T2", net_r="2.00"),
            self._row(outcome="STOP", net_r="-1.00"),
        ]
        stats = journal_stats(rows)
        assert abs(stats["avg_r"] - 0.5) < 0.01

    def test_total_r(self):
        """total_r = sum of all net_r values."""
        rows = [
            self._row(outcome="T2", net_r="1.50"),
            self._row(outcome="T2", net_r="2.00"),
        ]
        stats = journal_stats(rows)
        assert abs(stats["total_r"] - 3.50) < 0.01

    def test_profit_factor_calculated(self):
        """profit_factor = sum(wins) / sum(-losses)."""
        rows = [
            self._row(outcome="T2", net_r="2.00"),
            self._row(outcome="STOP", net_r="-1.00"),
        ]
        stats = journal_stats(rows)
        assert stats["profit_factor"] is not None
        assert abs(stats["profit_factor"] - 2.0) < 0.01

    def test_profit_factor_none_when_no_losses(self):
        """No losing trades → profit_factor is None."""
        rows = [self._row(outcome="T2", net_r="2.00")]
        stats = journal_stats(rows)
        assert stats["profit_factor"] is None

    def test_net_r_fallback_to_pnl_r(self):
        """When net_r is missing, falls back to pnl_r."""
        rows = [{"outcome": "T2", "pnl_r": "2.00", "pnl_budget": "10000", "pnl_rupees": "10000"}]
        stats = journal_stats(rows)
        assert stats["filled"] == 1
        assert abs(stats["avg_r"] - 2.0) < 0.01

    def test_net_rupees_sum(self):
        """net_rupees = sum of pnl_budget values."""
        rows = [
            self._row(outcome="T2", pnl_budget="5000"),
            self._row(outcome="T2", pnl_budget="3000"),
        ]
        stats = journal_stats(rows)
        assert abs(stats["net_rupees"] - 8000) < 1


# ─── _is_today() ─────────────────────────────────────────────────────────────

class TestIsToday:
    def test_none_returns_false(self):
        """None asof → False."""
        assert _is_today(None) is False

    def test_empty_string_returns_false(self):
        """Empty asof → False."""
        assert _is_today("") is False

    def test_today_returns_true(self):
        """Today's date → True."""
        today = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
        assert _is_today(today) is True

    def test_today_date_only_returns_true(self):
        """Today's date without time → True."""
        today = datetime.now(IST).strftime("%Y-%m-%d")
        assert _is_today(today) is True

    def test_yesterday_returns_false(self):
        """Yesterday → False."""
        from datetime import timedelta
        yesterday = (datetime.now(IST) - timedelta(days=1)).strftime("%Y-%m-%d")
        assert _is_today(yesterday) is False

    def test_future_date_returns_false(self):
        """Future date → False."""
        from datetime import timedelta
        tomorrow = (datetime.now(IST) + timedelta(days=1)).strftime("%Y-%m-%d")
        assert _is_today(tomorrow) is False


# ─── _read_json() ────────────────────────────────────────────────────────────

class TestReadJson:
    def test_valid_json_file(self, tmp_path):
        """Valid JSON file returns parsed dict."""
        p = tmp_path / "test.json"
        p.write_text('{"key": "value", "num": 42}')
        result = _read_json(p)
        assert result is not None
        assert result["key"] == "value"
        assert result["num"] == 42

    def test_missing_file_returns_none(self, tmp_path):
        """Missing file → None."""
        p = tmp_path / "nonexistent.json"
        result = _read_json(p)
        assert result is None

    def test_invalid_json_returns_none(self, tmp_path):
        """Invalid JSON → None."""
        p = tmp_path / "bad.json"
        p.write_text("{invalid json")
        result = _read_json(p)
        assert result is None

    def test_empty_file_returns_none(self, tmp_path):
        """Empty file → None."""
        p = tmp_path / "empty.json"
        p.write_text("")
        result = _read_json(p)
        assert result is None

    def test_nested_json(self, tmp_path):
        """Nested JSON structure is parsed correctly."""
        data = {"a": {"b": [1, 2, 3]}, "c": True}
        p = tmp_path / "nested.json"
        p.write_text(json.dumps(data))
        result = _read_json(p)
        assert result == data


# ─── _read_signal_history() ──────────────────────────────────────────────────

class TestReadSignalHistory:
    def test_invalid_date_returns_error(self, tmp_path):
        """Invalid date format → returns error."""
        result = _read_signal_history(tmp_path, "invalid-date")
        assert "error" in result
        assert result["file_count"] == 0

    def test_missing_date_returns_error(self, tmp_path):
        """Empty date → returns error."""
        result = _read_signal_history(tmp_path, "")
        assert "error" in result

    def test_sql_injection_safe(self, tmp_path):
        """Glob-injection attempt → returns error, not a crash."""
        result = _read_signal_history(tmp_path, "2026-12-07'; DROP TABLE--")
        assert "error" in result

    def test_valid_date_no_files(self, tmp_path):
        """Valid date with no matching files → empty history."""
        result = _read_signal_history(tmp_path, "2026-12-07")
        assert result["file_count"] == 0
        assert result["history"] == []
        assert "error" not in result

    def test_valid_date_with_matching_file(self, tmp_path):
        """Valid date with matching signals_YYYYMMDD_HHMM.json → one entry."""
        signal_data = {
            "asof": "2026-12-07 10:30",
            "LONG": [{"symbol": "RELIANCE"}],
            "SHORT": [],
            "INDEX": [],
        }
        (tmp_path / "signals_20261207_1030.json").write_text(json.dumps(signal_data))
        result = _read_signal_history(tmp_path, "2026-12-07")
        assert result["file_count"] == 1
        assert len(result["history"]) == 1
        assert result["history"][0]["time"] == "10:30"

    def test_multiple_files_sorted_by_name(self, tmp_path):
        """Multiple signal files → returned in sorted order."""
        for hhmm in ["1030", "0930", "1130"]:
            data = {"asof": f"2026-12-07 {hhmm[:2]}:{hhmm[2:]}", "LONG": [], "SHORT": [], "INDEX": []}
            (tmp_path / f"signals_20261207_{hhmm}.json").write_text(json.dumps(data))
        result = _read_signal_history(tmp_path, "2026-12-07")
        assert result["file_count"] == 3
        times = [h["time"] for h in result["history"]]
        assert times == sorted(times)


# ─── _read_jsonl_report() ────────────────────────────────────────────────────

class TestReadJsonlReport:
    def test_missing_report_file(self, tmp_path):
        """Missing JSONL file → empty events list."""
        result = _read_jsonl_report(tmp_path, "signals", "2026-12-07", "signals.jsonl")
        assert result["count"] == 0
        assert result["events"] == []

    def test_invalid_date_returns_error(self, tmp_path):
        """Invalid date → error."""
        result = _read_jsonl_report(tmp_path, "signals", "not-a-date", "signals.jsonl")
        assert "error" in result

    def test_valid_jsonl_file(self, tmp_path):
        """Valid JSONL file → parsed events."""
        # Create the directory structure
        d = tmp_path / "signals" / "2026" / "12" / "2026-12-07"
        d.mkdir(parents=True)
        events = [{"id": "1", "type": "SIGNAL"}, {"id": "2", "type": "CONFIRMED"}]
        (d / "signals.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
        result = _read_jsonl_report(tmp_path, "signals", "2026-12-07", "signals.jsonl")
        assert result["count"] == 2
        assert len(result["events"]) == 2

    def test_invalid_json_lines_skipped(self, tmp_path):
        """Invalid JSON lines are skipped gracefully."""
        d = tmp_path / "signals" / "2026" / "12" / "2026-12-07"
        d.mkdir(parents=True)
        content = '{"id": "1"}\ninvalid json\n{"id": "3"}\n'
        (d / "test.jsonl").write_text(content)
        result = _read_jsonl_report(tmp_path, "signals", "2026-12-07", "test.jsonl")
        assert result["count"] == 2  # only valid JSON lines counted


# ─── _list_daily_reports() ───────────────────────────────────────────────────

class TestListDailyReports:
    def test_no_reports_dir(self, tmp_path):
        """Missing reports directory → empty reports list (no 'total' key)."""
        import quantedge.dashboard as db_module
        orig_reports = db_module.REPORTS_ROOT
        db_module.REPORTS_ROOT = tmp_path / "nonexistent_reports"
        try:
            result = _list_daily_reports()
            # _list_daily_reports returns {"reports": []} when dir missing
            assert result.get("reports") == []
        finally:
            db_module.REPORTS_ROOT = orig_reports

    def test_with_daily_report(self, tmp_path):
        """Daily reports in correct structure are listed."""
        import quantedge.dashboard as db_module
        orig_reports = db_module.REPORTS_ROOT
        db_module.REPORTS_ROOT = tmp_path
        try:
            d = tmp_path / "daily" / "2026" / "12" / "2026-12-07"
            d.mkdir(parents=True)
            report_data = {
                "session_date": "2026-12-07",
                "total_trades": 5,
                "daily_net_pnl_rs": 3500,
                "win_rate": 0.6,
            }
            (d / "daily-report.json").write_text(json.dumps(report_data))
            result = _list_daily_reports()
            # Result has either "total" key or just "reports" list
            reports = result.get("reports", [])
            assert len(reports) >= 1
            assert reports[0]["session_date"] == "2026-12-07"
        finally:
            db_module.REPORTS_ROOT = orig_reports


# ─── _read_daily_report() ────────────────────────────────────────────────────

class TestReadDailyReport:
    def test_invalid_date_returns_none(self):
        """Invalid date → None."""
        result = _read_daily_report("not-a-date")
        assert result is None

    def test_missing_report_returns_none(self, tmp_path):
        """Missing daily report file → None."""
        import quantedge.dashboard as db_module
        orig_reports = db_module.REPORTS_ROOT
        db_module.REPORTS_ROOT = tmp_path
        try:
            result = _read_daily_report("2026-12-07")
            assert result is None
        finally:
            db_module.REPORTS_ROOT = orig_reports

    def test_existing_report_returned(self, tmp_path):
        """Existing daily report JSON is read and returned."""
        import quantedge.dashboard as db_module
        orig_reports = db_module.REPORTS_ROOT
        db_module.REPORTS_ROOT = tmp_path
        try:
            d = tmp_path / "daily" / "2026" / "12" / "2026-12-07"
            d.mkdir(parents=True)
            data = {"session_date": "2026-12-07", "net_pnl": 3500}
            (d / "daily-report.json").write_text(json.dumps(data))
            result = _read_daily_report("2026-12-07")
            assert result is not None
            assert result["net_pnl"] == 3500
        finally:
            db_module.REPORTS_ROOT = orig_reports

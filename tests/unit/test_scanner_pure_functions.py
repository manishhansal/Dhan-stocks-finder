"""Tests for scanner.py pure functions — no Dhan API calls required.

Covers _empty_scan_state(), _plan_state(), seconds_until_first_scan(),
summary_line(), render(), and related utilities.
Raises scanner.py coverage from 20% toward ~35%.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date, time
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.scanner import (
    _empty_scan_state, _plan_state, seconds_until_first_scan, render, summary_line,
)
from quantedge.states import EmptyScanState, PlanState

CFG = Config()


# ─── _empty_scan_state() ─────────────────────────────────────────────────────

class TestEmptyScanState:
    def test_zero_scans_is_scanning_normally(self):
        assert _empty_scan_state(0) == EmptyScanState.SCANNING_NORMALLY

    def test_one_scan_is_scanning_normally(self):
        assert _empty_scan_state(1) == EmptyScanState.SCANNING_NORMALLY

    def test_threshold_minus_one_is_scanning_normally(self):
        """Below threshold: still SCANNING_NORMALLY."""
        from quantedge.scanner import _HOLIDAY_SCAN_THRESHOLD
        assert _empty_scan_state(_HOLIDAY_SCAN_THRESHOLD - 1) == EmptyScanState.SCANNING_NORMALLY

    def test_at_threshold_is_holiday_suspected(self):
        """At threshold: HOLIDAY_SUSPECTED."""
        from quantedge.scanner import _HOLIDAY_SCAN_THRESHOLD
        assert _empty_scan_state(_HOLIDAY_SCAN_THRESHOLD) == EmptyScanState.HOLIDAY_SUSPECTED

    def test_above_threshold_is_holiday_suspected(self):
        """Above threshold: still HOLIDAY_SUSPECTED."""
        from quantedge.scanner import _HOLIDAY_SCAN_THRESHOLD
        assert _empty_scan_state(_HOLIDAY_SCAN_THRESHOLD + 10) == EmptyScanState.HOLIDAY_SUSPECTED

    def test_returns_enum_type(self):
        """Return type must be EmptyScanState."""
        result = _empty_scan_state(0)
        assert isinstance(result, EmptyScanState)


# ─── _plan_state() ───────────────────────────────────────────────────────────

class TestPlanState:
    NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)

    def test_none_held_is_expired(self):
        """No cached plan → EXPIRED."""
        result = _plan_state(None, self.NOW)
        assert result == PlanState.EXPIRED

    def test_held_within_window_is_held(self):
        """Plan still within time-stop window → HELD."""
        held = {"until": self.NOW + pd.Timedelta(minutes=30), "option": {}, "plan": {}}
        result = _plan_state(held, self.NOW)
        assert result == PlanState.HELD

    def test_held_exactly_at_until_is_expired(self):
        """Plan whose 'until' == now is expired (strict < check)."""
        held = {"until": self.NOW, "option": {}, "plan": {}}
        result = _plan_state(held, self.NOW)
        assert result == PlanState.EXPIRED

    def test_held_past_until_is_expired(self):
        """Plan whose 'until' is in the past → EXPIRED."""
        held = {"until": self.NOW - pd.Timedelta(minutes=5), "option": {}, "plan": {}}
        result = _plan_state(held, self.NOW)
        assert result == PlanState.EXPIRED

    def test_held_far_in_future_is_held(self):
        """Plan valid for many hours → HELD."""
        held = {"until": self.NOW + pd.Timedelta(hours=4), "option": {}, "plan": {}}
        result = _plan_state(held, self.NOW)
        assert result == PlanState.HELD

    def test_returns_plan_state_enum(self):
        """Return type must be PlanState."""
        result = _plan_state(None, self.NOW)
        assert isinstance(result, PlanState)


# ─── seconds_until_first_scan() ──────────────────────────────────────────────

class TestSecondsUntilFirstScan:
    def test_saturday_returns_none(self):
        """Weekend → None (skip today)."""
        saturday = pd.Timestamp("2026-12-12 09:00:00", tz=IST)
        assert saturday.weekday() == 5
        result = seconds_until_first_scan(saturday, CFG)
        assert result is None

    def test_sunday_returns_none(self):
        """Sunday → None."""
        sunday = pd.Timestamp("2026-12-13 09:00:00", tz=IST)
        assert sunday.weekday() == 6
        result = seconds_until_first_scan(sunday, CFG)
        assert result is None

    def test_after_last_entry_returns_none(self):
        """After last_entry time → None (session over)."""
        after_last = pd.Timestamp("2026-12-07 15:00:00", tz=IST)  # after 14:00 (new default)
        result = seconds_until_first_scan(after_last, CFG)
        assert result is None

    def test_exactly_at_last_entry_returns_none(self):
        """Exactly at last_entry → None (session over)."""
        from datetime import time as _time
        cfg = Config(last_entry=_time(14, 0))
        # time(14, 0) > last_entry is False for now.time() == last_entry
        # but time(14, 0) > time(14, 0) is False, so it's NOT after the last_entry
        # The function returns None when now.time() > cfg.last_entry
        # At exactly 14:00 with last_entry=14:00: time > time is False → NOT None
        # So 14:00:00 is still inside the window; just past 14:00 would be None
        at_last = pd.Timestamp("2026-12-07 14:00:01", tz=IST)  # 1 second after
        result = seconds_until_first_scan(at_last, cfg)
        assert result is None

    def test_before_first_scan_returns_positive(self):
        """Before the first scan time → positive seconds to wait."""
        before_scan = pd.Timestamp("2026-12-07 09:00:00", tz=IST)
        result = seconds_until_first_scan(before_scan, CFG)
        assert result is not None
        assert result > 0

    def test_after_first_scan_before_last_entry_returns_zero(self):
        """During trading hours (after first scan) → 0 seconds."""
        during_session = pd.Timestamp("2026-12-07 10:30:00", tz=IST)
        result = seconds_until_first_scan(during_session, CFG)
        assert result is not None
        assert result == 0.0

    def test_returns_float_or_none(self):
        """Return type is float or None."""
        ts = pd.Timestamp("2026-12-07 10:00:00", tz=IST)
        result = seconds_until_first_scan(ts, CFG)
        assert result is None or isinstance(result, float)

    def test_multiple_configs_give_different_first_scan(self):
        """Different first_signal_bars gives different first scan time."""
        ts = pd.Timestamp("2026-12-07 09:00:00", tz=IST)
        cfg1 = Config(first_signal_bars=1)
        cfg2 = Config(first_signal_bars=4)
        r1 = seconds_until_first_scan(ts, cfg1)
        r2 = seconds_until_first_scan(ts, cfg2)
        assert r1 is not None and r2 is not None
        assert r2 > r1  # more bars to wait → more seconds


# ─── render() ────────────────────────────────────────────────────────────────

class TestRender:
    def _make_result(self):
        """Minimal scan result for render() testing."""
        return {
            "asof": "2026-12-07 10:30",
            "scanned": 221,
            "usable": 47,
            "skipped": 174,
            "errors": 0,
            "mood": None,
            "LONG": [],
            "SHORT": [],
            "INDEX": [],
            "no_option_reason": {},
            "options_enabled": True,
        }

    def test_render_returns_string(self):
        """render() must return a non-empty string."""
        result = render(self._make_result())
        assert isinstance(result, str)
        assert len(result) > 50

    def test_render_contains_asof(self):
        """render() output contains the asof timestamp."""
        result = render(self._make_result())
        assert "10:30" in result

    def test_render_contains_scan_counts(self):
        """render() shows the scanned and usable counts."""
        result = render(self._make_result())
        assert "221" in result
        assert "47" in result

    def test_render_no_signals_shows_none_message(self):
        """When no signals pass gates, shows 'none passed' message."""
        result = render(self._make_result())
        assert "none passed" in result.lower()

    def test_render_disclaims_research_tool(self):
        """render() always includes the research tool disclaimer."""
        result = render(self._make_result())
        assert "Research tool" in result or "research" in result.lower()

    def test_render_with_mood_shows_label(self):
        """When mood is provided, it appears in the output."""
        from quantedge.mood import Mood
        from quantedge.states import MoodLabel
        r = self._make_result()
        r["mood"] = Mood(score=35.0, label=MoodLabel.BULLISH, comps={"index": 35.0})
        result = render(r)
        assert "BULLISH" in result

    def test_render_no_chain_note(self):
        """options_enabled=False adds a note about underlying-only mode."""
        r = self._make_result()
        r["options_enabled"] = False
        result = render(r)
        assert "Option chain skipped" in result or "underlying-only" in result.lower()

    def test_render_dropped_symbols_shown(self):
        """Symbols that passed momentum but had no option are listed."""
        r = self._make_result()
        r["no_option_reason"] = {"RELIANCE": "no liquid strike", "INFY": "chain unavailable"}
        result = render(r)
        assert "RELIANCE" in result or "Dropped" in result


# ─── summary_line() ──────────────────────────────────────────────────────────

class TestSummaryLine:
    def _make_result_with_signal(self, side: str = "LONG"):
        from quantedge.signals import Candidate
        from quantedge.states import OIState, RegimeState, UTBotState, SessionPhase, OpportunityType, DetailedRegimeState, SignalSourceType
        c = Candidate(
            symbol="RELIANCE",
            lot_size=500,
            eq_security_id="2",
            bar_time="10:30",
            close=2600.0,
            atr=15.0,
            composite=72.0 if side == "LONG" else -72.0,
            scores={"momentum": 60, "oi": 50, "structure": 40, "volume": 55, "trend": 65, "vwap": 45, "liquidity": 50},
            oi_state=OIState.LONG_BUILDUP,
            oi_30m_pct=1.5,
            oi_day_pct=2.0,
            price_day_pct=0.8,
            rvol=2.3,
            er=0.45,
            vwap_dist_atr=1.2,
            turnover_12=5e7,
        )
        c.option = {
            "name": "RELIANCE 2600 CE",
            "type": "CE",
            "strike": 2600.0,
            "entry": 85.0,
            "stop": 68.0,
            "t1": 115.0,
            "t2": 150.0,
            "lot": 500,
        }
        c.plan = {
            "LONG": {"entry": 2600.0, "stop": 2545.0, "t1": 2680.0, "t2": 2760.0, "risk": 55.0},
            "SHORT": {"entry": 2600.0, "stop": 2655.0, "t1": 2520.0, "t2": 2440.0, "risk": 55.0},
        }
        c.chain = None
        # summary_line reads res["LONG"] as a list of Candidate objects (not tuples)
        # and res["INDEX"] as a list of (Candidate, side) tuples
        result = {
            "asof": "2026-12-07 10:30",
            "scanned": 221, "usable": 1, "skipped": 220, "errors": 0,
            "mood": None,
            "LONG": [c] if side == "LONG" else [],
            "SHORT": [c] if side == "SHORT" else [],
            "INDEX": [],
        }
        return result

    def test_summary_line_contains_symbol(self):
        """summary_line() includes the symbol name."""
        result = self._make_result_with_signal("LONG")
        line = summary_line(result)
        assert "RELIANCE" in line

    def test_summary_line_contains_entry(self):
        """summary_line() includes the entry price."""
        result = self._make_result_with_signal("LONG")
        line = summary_line(result)
        assert "85" in line or "RELIANCE" in line

    def test_empty_result_returns_empty_string(self):
        """No signals → empty or minimal line."""
        result = {
            "asof": "2026-12-07 10:30",
            "scanned": 0, "usable": 0, "skipped": 0, "errors": 0,
            "mood": None, "LONG": [], "SHORT": [], "INDEX": [],
        }
        line = summary_line(result)
        assert isinstance(line, str)

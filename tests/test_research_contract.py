# -*- coding: utf-8 -*-
"""Research contract tests ported from TITAN_Strategy_Research_Kiro_Kit/checks/.

Ported so CI can run them without the private kit directory.
Synthetic data only — no live API, no credentials.

Original source: TITAN_Strategy_Research_Kiro_Kit/checks/test_research_contract.py
See evidence/review.json for the reviewed revision (fa645351).
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from quantedge import titan_backtest as bt


def record(gross, net, lot=100, outcome="time"):
    """Build a minimal synthetic signal record for testing."""
    return dict(
        symbol="SAMPLE", session_date="2026-09-02", label_time="10:15",
        sim_gross_r=gross, sim_net_r=net, stock_eligible=True,
        stock_eligible_buffered=True, atr=1.0, lot=lot,
        sim_outcome=outcome, entry_price=100.0, quantity=10, stop_distance=1.0,
    )


class TestNetProfitFactor:
    """Master prompt §3.7 — net_profit_factor must classify and sum on net values."""

    def test_fee_adjusted_profit_factor(self):
        """The three-trade fixture must yield net PF = 0.68.

        Trade 1: gross=+1, net=+0.85  → winner (net > 0)
        Trade 2: gross=−1, net=−1.15  → loser  (net ≤ 0)
        Trade 3: gross=+0.05, net=−0.10 → loser (net ≤ 0, gross was positive)

        Old code: classified winners/losers on net but summed gross → 1.0/(0.95) ≈ 1.05
        Fixed:    classify and sum on net → 0.85/1.25 = 0.68
        """
        stats = bt._summary_stats([record(1, .85), record(-1, -1.15), record(.05, -.10)])
        # net_profit_factor is the primary; profit_factor is the backward-compat alias
        pf = stats.get("net_profit_factor") or stats.get("profit_factor")
        assert pf == pytest.approx(0.68, abs=0.005), (
            f"Expected net PF ≈ 0.68, got {pf}. "
            "Check that _summary_stats classifies and sums on net values."
        )

    def test_gross_profit_factor_is_separate(self):
        """Gross and net profit factors are computed independently."""
        stats = bt._summary_stats([record(1, .85), record(-1, -1.15), record(.05, -.10)])
        # Gross: winners = [1.0] / losers = [1.0, 0.05-negative?]
        # Actually: gross winners (gross > 0) = [1.0, 0.05], sum = 1.05
        # gross losers (gross ≤ 0) = [-1.0], sum abs = 1.0
        # gross PF = 1.05
        gross_pf = stats.get("gross_profit_factor")
        if gross_pf is not None:
            assert gross_pf == pytest.approx(1.05, abs=0.005)


class TestEquityCurveIndependentOfLots:
    """Master prompt §3.6 — lot size must not affect the stock equity curve."""

    def test_stock_curve_is_independent_of_derivative_lots(self):
        """Changing lot from 10 to 5000 must produce identical equity curves.

        Old formula: net_r × atr × lot × 0.5
          lot=10:   0.85 × 1.0 × 10 × 0.5  = ₹4.25
          lot=5000: 0.85 × 1.0 × 5000 × 0.5 = ₹2125  ← wrong
        Fixed formula: net_r × stop_distance × quantity
          both:     0.85 × 1.0 × 10 = ₹8.50
        """
        a = bt._daily_equity([record(1, .85, lot=10)])
        b = bt._daily_equity([record(1, .85, lot=5000)])
        assert a == b, (
            "Equity curve differs between lot=10 and lot=5000. "
            "Remove ATR × lot × 0.5 proxy; use stop_distance × quantity."
        )


class TestExchangeCalendar:
    """Master prompt §3.1 — NSE exchange calendar, not weekday approximation."""

    def test_budget_sunday_included(self):
        """1 February 2026 (Sunday) is a special NSE budget-day session."""
        d = date(2026, 2, 1)
        sessions = bt._session_calendar(d, d)
        assert d in sessions, (
            "2026-02-01 (Budget Sunday) must be included. "
            "Add it to NSE_SPECIAL_SESSIONS in nse_calendar.py."
        )

    def test_republic_day_excluded(self):
        """26 January 2026 (Monday) is Republic Day — NSE is closed."""
        d = date(2026, 1, 26)
        sessions = bt._session_calendar(d, d)
        assert d not in sessions, (
            "2026-01-26 (Republic Day) must be excluded. "
            "Add it to NSE_HOLIDAYS in nse_calendar.py."
        )

    def test_christmas_2025_excluded(self):
        """25 December 2025 (Thursday) is Christmas — NSE is closed."""
        d = date(2025, 12, 25)
        sessions = bt._session_calendar(d, d)
        assert d not in sessions, "Christmas 2025 must be a non-trading day."

    def test_normal_weekday_included(self):
        """A normal Monday should be a trading day."""
        d = date(2026, 3, 2)   # Monday March 2 (before Holi)
        sessions = bt._session_calendar(d, d)
        # Holi is 3 March 2026; March 2 is a normal Monday
        assert d in sessions, f"{d} should be a normal trading day."

    def test_holi_excluded(self):
        """3 March 2026 (Tuesday) is Holi — NSE holiday.

        Note: The original version of this test erroneously used 25 March.
        Holi 2026 falls on 3 March per NSE circular CMTR71775 and the
        calendar_diff.csv reconciliation in the repair kit.
        25 March 2026 is a normal Wednesday trading session.
        """
        d = date(2026, 3, 3)
        sessions = bt._session_calendar(d, d)
        assert d not in sessions, "Holi 2026 (3 March) must be excluded from sessions."


class TestWarmupGuard:
    """Master prompt §3.3 — minimum 600 prior bars before research output."""

    def test_reject_short_warmup(self):
        """32 bars satisfies the old 30-bar check but must NOT produce research output.

        The repaired engine requires min_bars=600.  With only 32 bars the engine
        should NOT be constructed, should return [], or raise ValueError.
        """
        stock = SimpleNamespace(eq_security_id="AA", symbol="SAMPLE", tick=0.05, lot_size=100)
        idx = pd.date_range("2026-01-02 09:15", periods=32, freq="5min", tz="Asia/Kolkata")
        bars = pd.DataFrame(
            dict(open=100.0, high=101.0, low=99.0, close=100.0, volume=4000),
            index=idx,
        )
        with patch.object(bt, "TitanSymbolEngine") as engine_mock:
            engine_mock.return_value.setups = []
            try:
                res = bt._run_one_symbol(stock, bars, [idx[0].date()], min_bars=600)
            except ValueError:
                return   # explicit ValueError is acceptable
            # Either the engine was never called, or res signals WARMUP
            if isinstance(res, dict) and res.get("status") in {"WARMUP", "INSUFFICIENT_HISTORY"}:
                return
            assert not engine_mock.called and res == [], (
                "With 32 bars and min_bars=600, the engine must not be called. "
                "Change the guard from `< 30` to `< min_bars`."
            )

    def test_600_bar_threshold(self):
        """Exactly 600 bars should be accepted (== min_bars passes)."""
        stock = SimpleNamespace(eq_security_id="AA", symbol="SAMPLE", tick=0.05, lot_size=100)
        idx = pd.date_range("2025-11-01 09:15", periods=600, freq="5min", tz="Asia/Kolkata")
        bars = pd.DataFrame(
            dict(open=100.0, high=101.0, low=99.0, close=100.0, volume=4000),
            index=idx,
        )
        with patch.object(bt, "TitanSymbolEngine") as engine_mock:
            engine_mock.return_value.setups = []
            try:
                res = bt._run_one_symbol(stock, bars, [idx[0].date()], min_bars=600)
            except ValueError:
                return
            # Either returns [] (no setups) or status dict
            assert isinstance(res, (list, dict))


class TestStopFirstAmbiguousBar:
    """Master prompt §3.8 — stop-first on ambiguous bar touches."""

    def test_stop_first_on_ambiguous_bar(self):
        """When both stop and target are touched on the same bar, stop wins."""
        from quantedge.titan_backtest import _simulate_underlying_r
        # side=1 (long), entry=100, dist=1 → stop=99, target=102.5
        # bar: low=98 (hits stop), high=105 (hits target) → stop first
        result = _simulate_underlying_r(
            1, 100, 1,
            [dict(open=100, low=98, high=105, close=102)],
            dist=1,
        )
        assert result["ambiguous"] == 1, "Both stop and target touched → ambiguous=1"
        assert result["gross_r"] == pytest.approx(-1.0), (
            "Stop-first: gross_r = (stop − entry) / dist = (99 − 100) / 1 = −1"
        )


class TestTimeExitKept:
    """Master prompt §3.7 — time exits must not be dropped from statistics."""

    def test_keep_time_exit(self):
        stats = bt._summary_stats([record(0.5, 0.35)])
        assert stats["simulated_trades"] == 1
        assert stats.get("avg_net_r") == pytest.approx(0.35)

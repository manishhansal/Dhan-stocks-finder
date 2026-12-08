"""Phase 4 signal engine gate tests.

Tests for the new configurable gates added in Phase 4:
  - Time-of-day midday pause (no_trade_start / no_trade_end)
  - OI state filter (allowed_long_oi_states / allowed_short_oi_states)
  - Momentum age gate (signal_max_momentum_age_bars)
  - signal_lot_budget_rs / risk_per_trade backward compatibility
  - stock_signals documentation/validation
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date, time

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.signals import gate_fails
from quantedge.states import UTBotState, RegimeState

NOW_MORNING = pd.Timestamp("2026-12-07 10:00:00", tz=IST)
NOW_MIDDAY  = pd.Timestamp("2026-12-07 11:30:00", tz=IST)
NOW_AFTERNOON = pd.Timestamp("2026-12-07 13:00:00", tz=IST)


def _base_feats(composite: float = 70.0, side: str = "LONG") -> dict:
    """Minimal feats dict that passes all default gates for a given side."""
    s = 1.0 if side == "LONG" else -1.0
    return {
        "composite": s * composite,
        "vwap_dist": s * 0.5,
        "px_day": s * 0.005,
        "roc6": s * 1.0,
        "rvol": 1.5,
        "er": 0.4,
        "oi_score": s * 15.0,
        "turnover": 5e7,
        "min_turnover": 2e7,
        "early": 0.0,
        "regime": RegimeState.TREND,
        "atr_ratio": 1.0,
        "er_regime": 0.3,
        "ut_state": UTBotState.BULL if side == "LONG" else UTBotState.BEAR,
        "ut_long": 1.0 if side == "LONG" else 0.0,
        "ut_short": 0.0 if side == "LONG" else 1.0,
        "aligned_count": 5.0,
        "zlema_slope": s * 0.3,
        "ema_diff": s * 2.0,
        "n": 10,
    }


# ─── TOD-01: Time-of-day midday pause gate ───────────────────────────────────

class TestTimeOfDayGate:
    def test_midday_pause_blocks_entries_in_window(self):
        """With no_trade_start=11:00 and no_trade_end=12:30, entries at 11:30 should be blocked."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MIDDAY)
        assert any("midday pause" in f for f in fails), (
            f"Midday pause should block 11:30 entry. Fails: {fails}"
        )

    def test_midday_pause_allows_morning_entries(self):
        """Entries before no_trade_start should not be blocked by the midday gate."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        # Should not contain midday pause fail
        assert not any("midday pause" in f for f in fails), (
            f"10:00 should not be blocked by midday gate. Fails: {fails}"
        )

    def test_midday_pause_allows_afternoon_entries(self):
        """Entries after no_trade_end should not be blocked."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_AFTERNOON)
        assert not any("midday pause" in f for f in fails), (
            f"13:00 should not be blocked by midday gate. Fails: {fails}"
        )

    def test_midday_pause_disabled_by_default(self):
        """Default Config has no_trade_start=None, so the gate is disabled."""
        cfg = Config()
        assert cfg.no_trade_start is None
        assert cfg.no_trade_end is None
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MIDDAY)
        assert not any("midday pause" in f for f in fails), (
            "Default config should not have midday pause gate active"
        )

    def test_midday_gate_skipped_when_now_is_none(self):
        """gate_fails without `now` should not raise or add midday fails."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        # No `now` parameter — gate should be silently skipped
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP")
        assert not any("midday pause" in f for f in fails)

    def test_exact_start_boundary_blocked(self):
        """Entry exactly at no_trade_start should be blocked."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        exactly_start = pd.Timestamp("2026-12-07 11:00:00", tz=IST)
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=exactly_start)
        assert any("midday pause" in f for f in fails)

    def test_exact_end_boundary_allowed(self):
        """Entry exactly at no_trade_end should be allowed (end is exclusive)."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats()
        exactly_end = pd.Timestamp("2026-12-07 12:30:00", tz=IST)
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=exactly_end)
        assert not any("midday pause" in f for f in fails), (
            "12:30 (the end time) should not be blocked (exclusive end boundary)"
        )

    def test_short_side_also_blocked_in_midday(self):
        """Short signals should also be blocked in the midday pause window."""
        cfg = Config(no_trade_start=time(11, 0), no_trade_end=time(12, 30))
        feats = _base_feats(side="SHORT")
        fails = gate_fails(feats, "SHORT", cfg, "SHORT BUILDUP", now=NOW_MIDDAY)
        assert any("midday pause" in f for f in fails)


# ─── TOD-02: OI state filter ─────────────────────────────────────────────────

class TestOIStateFilter:
    def test_allowed_oi_states_long_pass(self):
        """Allowed OI state should not trigger the filter."""
        cfg = Config(allowed_long_oi_states=("LONG BUILDUP", "SHORT COVERING"))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert not any("OI state" in f for f in fails)

    def test_disallowed_oi_state_long_blocked(self):
        """Disallowed OI state should block the signal."""
        cfg = Config(allowed_long_oi_states=("LONG BUILDUP", "SHORT COVERING"))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "LONG UNWINDING", now=NOW_MORNING)
        assert any("OI state" in f for f in fails), (
            "LONG UNWINDING should be blocked when only LONG BUILDUP and SHORT COVERING are allowed"
        )

    def test_oi_filter_disabled_by_default(self):
        """Default Config allows all OI states."""
        cfg = Config()
        assert cfg.allowed_long_oi_states is None
        assert cfg.allowed_short_oi_states is None
        feats = _base_feats()
        for oi in ("LONG BUILDUP", "SHORT COVERING", "LONG UNWINDING", "NEUTRAL"):
            fails = gate_fails(feats, "LONG", cfg, oi, now=NOW_MORNING)
            assert not any("OI state" in f for f in fails), (
                f"Default config should not filter OI state {oi!r}"
            )

    def test_short_side_oi_filter(self):
        """Short side has its own OI state filter."""
        cfg = Config(allowed_short_oi_states=("SHORT BUILDUP",))
        feats = _base_feats(side="SHORT")
        # Allowed
        fails_ok = gate_fails(feats, "SHORT", cfg, "SHORT BUILDUP", now=NOW_MORNING)
        assert not any("OI state" in f for f in fails_ok)
        # Blocked
        fails_blocked = gate_fails(feats, "SHORT", cfg, "LONG UNWINDING", now=NOW_MORNING)
        assert any("OI state" in f for f in fails_blocked)

    def test_empty_oi_state_string_not_filtered(self):
        """Empty OI state string should not trigger the filter even when configured."""
        cfg = Config(allowed_long_oi_states=("LONG BUILDUP",))
        feats = _base_feats()
        fails = gate_fails(feats, "LONG", cfg, "", now=NOW_MORNING)
        # Empty string should pass (no OI data to filter against)
        assert not any("OI state" in f for f in fails)


# ─── TOD-03: Momentum age gate ───────────────────────────────────────────────

class TestMomentumAgeGate:
    def test_age_within_limit_passes(self):
        """Signal within momentum age limit should not be blocked."""
        cfg = Config(signal_max_momentum_age_bars=18)
        feats = _base_feats()
        feats["n"] = 10  # 10 bars today
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert not any("momentum age" in f for f in fails)

    def test_age_exceeding_limit_blocked(self):
        """Signal exceeding momentum age limit should be blocked."""
        cfg = Config(signal_max_momentum_age_bars=18)
        feats = _base_feats()
        feats["n"] = 25  # 25 bars = 2h5m into session
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert any("momentum age" in f for f in fails), (
            f"25 bars > 18 bar limit should block entry. Fails: {fails}"
        )

    def test_age_gate_disabled_by_default(self):
        """Default signal_max_momentum_age_bars=0 disables the gate."""
        cfg = Config()
        assert cfg.signal_max_momentum_age_bars == 0
        feats = _base_feats()
        feats["n"] = 50  # very many bars
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert not any("momentum age" in f for f in fails)

    def test_age_exact_boundary_passes(self):
        """Signal at exactly the limit should pass (not exceed)."""
        cfg = Config(signal_max_momentum_age_bars=18)
        feats = _base_feats()
        feats["n"] = 18  # exactly at limit
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert not any("momentum age" in f for f in fails)

    def test_age_one_over_limit_blocked(self):
        """One bar over the limit should be blocked."""
        cfg = Config(signal_max_momentum_age_bars=18)
        feats = _base_feats()
        feats["n"] = 19  # one over
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        assert any("momentum age" in f for f in fails)


# ─── TOD-04: signal_lot_budget_rs / risk_per_trade compatibility ─────────────

class TestLotBudgetCompatibility:
    def test_risk_per_trade_controls_lots_when_signal_lot_budget_not_set(self):
        """When only risk_per_trade is set, it controls lot sizing."""
        from quantedge.option_plan import pick_option
        from mocks.dhan import build_option_chain
        chain = build_option_chain(1000.0, "2026-12-25", "LONG", lot_size=500)
        # risk_per_trade=100 → fewer lots than risk_per_trade=5000
        cfg_small = Config(risk_per_trade=100)
        cfg_large = Config(risk_per_trade=5000)
        opt_small = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg_small)
        opt_large = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg_large)
        if opt_small and opt_large:
            assert opt_small["lots"] <= opt_large["lots"], (
                "Smaller budget should produce fewer or equal lots"
            )

    def test_signal_lot_budget_rs_overrides_when_smaller(self):
        """signal_lot_budget_rs takes effect when it's smaller than risk_per_trade."""
        from quantedge.option_plan import pick_option
        from mocks.dhan import build_option_chain
        chain = build_option_chain(1000.0, "2026-12-25", "LONG", lot_size=500)
        # signal_lot_budget_rs=100 < risk_per_trade=5000 → should use 100
        cfg = Config(risk_per_trade=5000, signal_lot_budget_rs=100)
        opt = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg)
        # Very small budget → 0 lots
        if opt:
            assert opt["lots"] == 0

    def test_both_equal_gives_same_result(self):
        """When signal_lot_budget_rs == risk_per_trade, behavior unchanged."""
        from quantedge.option_plan import pick_option
        from mocks.dhan import build_option_chain
        chain = build_option_chain(1000.0, "2026-12-25", "LONG", lot_size=500)
        cfg_a = Config(risk_per_trade=5000)
        cfg_b = Config(risk_per_trade=5000, signal_lot_budget_rs=5000)
        opt_a = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg_a)
        opt_b = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg_b)
        if opt_a and opt_b:
            assert opt_a["lots"] == opt_b["lots"]

    def test_risk_per_trade_zero_returns_zero_lots(self):
        """risk_per_trade=100 with large loss_per_lot returns 0 lots."""
        from quantedge.option_plan import pick_option
        from mocks.dhan import build_option_chain
        chain = build_option_chain(1000.0, "2026-12-25", "LONG", lot_size=500)
        cfg = Config(risk_per_trade=100)
        opt = pick_option(chain, "LONG", 20.0, 500, "2026-12-25", cfg)
        if opt:
            assert opt["lots"] == 0, f"Budget=100 should give 0 lots, got {opt['lots']}"


# ─── TOD-05: Combined gates ───────────────────────────────────────────────────

class TestCombinedGates:
    def test_all_phase4_gates_independent(self):
        """All three Phase 4 gates can fire independently and do not interfere."""
        cfg = Config(
            no_trade_start=time(11, 0), no_trade_end=time(12, 30),
            allowed_long_oi_states=("LONG BUILDUP",),
            signal_max_momentum_age_bars=15,
        )
        feats = _base_feats()
        feats["n"] = 20  # triggers age gate
        fails = gate_fails(feats, "LONG", cfg, "SHORT COVERING",  # bad OI state
                          now=NOW_MIDDAY)  # in midday window

        # All three gates should fire
        gate_names = " ".join(fails)
        assert "midday pause" in gate_names, f"Expected midday gate. Fails: {fails}"
        assert "OI state" in gate_names, f"Expected OI state gate. Fails: {fails}"
        assert "momentum age" in gate_names, f"Expected age gate. Fails: {fails}"

    def test_phase4_gates_all_pass_when_conditions_met(self):
        """When all conditions are met, Phase 4 gates should not block."""
        cfg = Config(
            no_trade_start=time(11, 0), no_trade_end=time(12, 30),
            allowed_long_oi_states=("LONG BUILDUP", "SHORT COVERING"),
            signal_max_momentum_age_bars=18,
        )
        feats = _base_feats()
        feats["n"] = 10  # within age limit
        fails = gate_fails(feats, "LONG", cfg, "LONG BUILDUP", now=NOW_MORNING)
        # Phase 4 gates should not fire
        for fail in fails:
            assert "midday pause" not in fail
            assert "OI state" not in fail
            assert "momentum age" not in fail

    def test_stock_signals_false_recommendation_documented(self):
        """Config.stock_signals = False is properly documented and functional."""
        cfg = Config(stock_signals=False)
        assert not cfg.stock_signals
        # Verify the backtester respects this
        from quantedge.backtest import production_variant
        v = production_variant(cfg)
        assert v.blocks == ("INDEX",), (
            f"stock_signals=False should produce INDEX-only variant, got {v.blocks}"
        )

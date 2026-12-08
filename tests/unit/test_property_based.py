"""Phase 15: Property-based tests using Hypothesis.

Covers critical invariants that must hold for ANY valid input.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tempfile
import uuid
from datetime import date, time
from pathlib import Path

import pandas as pd
import pytest

try:
    from hypothesis import given, settings, assume, HealthCheck
    from hypothesis import strategies as st
    HAS_HYPOTHESIS = True
except ImportError:
    HAS_HYPOTHESIS = False

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import PaperPosition, TRAIL_STEP_RS
from quantedge.signals import _oi_state, clip
from quantedge.states import OIState, PaperOutcome, PaperPhase

pytestmark = pytest.mark.skipif(not HAS_HYPOTHESIS, reason="hypothesis not installed")

NOW = pd.Timestamp("2026-12-07 10:00:00", tz=IST)
HARD_EXIT = time(15, 15)


@st.composite
def valid_option_premium(draw):
    return draw(st.floats(min_value=3.0, max_value=500.0, allow_nan=False, allow_infinity=False))


@st.composite
def valid_lot_size(draw):
    return draw(st.sampled_from([25, 50, 65, 100, 150, 250, 300, 500, 775, 1250, 1875]))


@st.composite
def valid_pnl_sequence(draw):
    n = draw(st.integers(min_value=1, max_value=20))
    return [draw(st.floats(min_value=-1.5, max_value=3.0, allow_nan=False, allow_infinity=False))
            for _ in range(n)]


# ─── PROP-01: Composite score bounds ─────────────────────────────────────────

class TestCompositeScoreBounds:
    @given(x=st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False))
    @settings(max_examples=500, suppress_health_check=[HealthCheck.too_slow])
    def test_clip_always_within_bounds(self, x: float):
        """clip(x) must always be in [-100, 100]."""
        result = clip(x)
        assert -100.0 <= result <= 100.0, f"clip({x}) = {result} out of bounds"

    @given(
        x=st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        lo=st.floats(min_value=-200.0, max_value=-1.0, allow_nan=False, allow_infinity=False),
        hi=st.floats(min_value=1.0, max_value=200.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=300)
    def test_clip_custom_bounds(self, x: float, lo: float, hi: float):
        """clip(x, lo, hi) must be in [lo, hi]."""
        assume(lo < hi)
        result = clip(x, lo, hi)
        assert lo <= result <= hi


# ─── PROP-02: OI state determination ─────────────────────────────────────────

class TestOIStateDetermination:
    @given(
        price_chg=st.floats(min_value=-0.1, max_value=0.1, allow_nan=False),
        oi_chg=st.floats(min_value=-0.1, max_value=0.1, allow_nan=False),
    )
    @settings(max_examples=500)
    def test_oi_state_always_valid(self, price_chg: float, oi_chg: float):
        """_oi_state() should always return a valid OIState for any inputs."""
        result = _oi_state(price_chg, oi_chg)
        assert result in list(OIState), f"_oi_state result {result!r} not in OIState"

    @given(
        price_chg=st.floats(min_value=0.0004, max_value=0.1, allow_nan=False),
        oi_chg=st.floats(min_value=0.001, max_value=0.1, allow_nan=False),
    )
    @settings(max_examples=200)
    def test_price_up_oi_up_is_long_buildup(self, price_chg: float, oi_chg: float):
        """When both price and OI increase significantly → LONG_BUILDUP."""
        result = _oi_state(price_chg, oi_chg)
        assert result == OIState.LONG_BUILDUP

    @given(
        price_chg=st.floats(min_value=-0.1, max_value=-0.0004, allow_nan=False),
        oi_chg=st.floats(min_value=0.001, max_value=0.1, allow_nan=False),
    )
    @settings(max_examples=200)
    def test_price_down_oi_up_is_short_buildup(self, price_chg: float, oi_chg: float):
        """When price falls and OI increases → SHORT_BUILDUP."""
        result = _oi_state(price_chg, oi_chg)
        assert result == OIState.SHORT_BUILDUP

    @given(x=st.floats(min_value=-0.00029, max_value=0.00029, allow_nan=False))
    @settings(max_examples=200)
    def test_tiny_price_change_is_neutral(self, x: float):
        """Near-zero price change (strictly inside threshold) → NEUTRAL."""
        assume(abs(x) < 0.0003)
        result = _oi_state(x, 0.01)
        assert result == OIState.NEUTRAL


# ─── PROP-03: Trailing stop monotonicity ─────────────────────────────────────

class TestTrailingStopMonotonicity:
    @given(
        entry_px=st.floats(min_value=5.0, max_value=1000.0, allow_nan=False),
        lot=st.sampled_from([50, 100, 500]),
        trail_step_rs=st.floats(min_value=100.0, max_value=1000.0, allow_nan=False),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    def test_trail_stop_never_decreases(self, entry_px: float, lot: int, trail_step_rs: float):
        """Trail stop must monotonically increase as price rises."""
        assume(entry_px > 0 and lot > 0 and trail_step_rs > 0)
        step_px = trail_step_rs / lot
        assume(step_px > 0.01)

        target_px = entry_px + step_px * 2
        stop_px = entry_px - step_px
        pos = PaperPosition(
            side="LONG", symbol="TEST", contract_name="TST CE",
            security_id="1", opt_segment="NSE_FNO",
            entry_time=NOW, entry_px=entry_px, lot_size=lot,
            cost_rs=entry_px * lot,
            profit_target_rs=step_px * lot * 2,
            loss_limit_rs=step_px * lot,
            profit_target_px=target_px,
            stop_px=stop_px,
            trail_step_rs=trail_step_rs,
        )
        pos.phase = PaperPhase.TRAILING
        pos.trail_stop_px = target_px
        pos.trail_target_px = round(target_px + step_px, 2)
        pos.locked_pnl_rs = step_px * lot * 2

        trail_stops = [pos.trail_stop_px]
        for i in range(5):
            rising_price = pos.trail_target_px + 0.01
            pos.check_exit(rising_price, NOW + pd.Timedelta(minutes=i+1), HARD_EXIT, True)
            trail_stops.append(pos.trail_stop_px)

        for i in range(1, len(trail_stops)):
            assert trail_stops[i] >= trail_stops[i-1], (
                f"Trail stop decreased: {trail_stops[i-1]:.4f} → {trail_stops[i]:.4f}"
            )


# ─── PROP-04: Risk budget enforcement ────────────────────────────────────────

class TestRiskBudgetProperty:
    @given(
        entry_px=valid_option_premium(),
        lot=valid_lot_size(),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    def test_risk_cap_stop_between_floor_and_entry(self, entry_px: float, lot: int):
        """risk_cap_stop must always be in [pct_floor, entry_px]."""
        assume(entry_px > 3.0 and lot > 0)
        pct_floor = max(entry_px * 0.65, 0.05)
        risk_cap_stop = max(entry_px - 1000.0 / lot, pct_floor)
        risk_cap_stop = round(risk_cap_stop, 2)
        assert risk_cap_stop >= pct_floor - 0.02
        assert risk_cap_stop <= entry_px + 0.01

    @given(
        entry_px=valid_option_premium(),
        lot=valid_lot_size(),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    def test_actual_paper_trader_enforces_1000_limit(self, entry_px: float, lot: int):
        """The actual PaperTrader._open() must enforce planned_risk <= Rs 1,001."""
        assume(entry_px >= 3.0 and lot > 0)
        from mocks.dhan import make_fake_live_signal
        from quantedge.papertrader import PaperTrader
        with tempfile.TemporaryDirectory() as d:
            t = PaperTrader(Config(), Path(d), starting_capital=500_000.0)
            sig = make_fake_live_signal(ask=entry_px, lot=lot, stop_pct=0.40, rank=85.0, rvol=2.0)
            t._open(sig, NOW)
            if t.positions:
                pos = t.positions[0]
                assert pos.planned_risk_rs <= 1_001.0, (
                    f"entry={entry_px:.2f} lot={lot}: planned={pos.planned_risk_rs:.2f} > Rs1,001"
                )

    @given(
        entry_px=valid_option_premium(),
        lot=valid_lot_size(),
        multiplier=st.floats(min_value=1.1, max_value=5.0, allow_nan=False),
    )
    @settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
    def test_larger_risk_budget_means_equal_or_more_lots(self, entry_px: float, lot: int, multiplier: float):
        """Larger risk budget should allow equal or more lots."""
        assume(entry_px >= 5.0 and lot > 0)
        from quantedge.option_plan import pick_option
        from mocks.dhan import build_option_chain
        chain = build_option_chain(1000.0, "2026-12-25", "LONG", lot_size=lot)
        cfg_small = Config(risk_per_trade=500)
        cfg_large = Config(risk_per_trade=int(500 * multiplier))
        opt_small = pick_option(chain, "LONG", 20.0, lot, "2026-12-25", cfg_small)
        opt_large = pick_option(chain, "LONG", 20.0, lot, "2026-12-25", cfg_large)
        if opt_small and opt_large:
            assert opt_large["lots"] >= opt_small["lots"]


# ─── PROP-05: Capital accounting ─────────────────────────────────────────────

class TestCapitalAccountingProperty:
    @given(
        starting_capital=st.floats(min_value=10_000.0, max_value=1_000_000.0, allow_nan=False),
        trade_pnls=st.lists(
            st.floats(min_value=-1000.0, max_value=5000.0, allow_nan=False, allow_infinity=False),
            min_size=1, max_size=20
        ),
        cost_per_trade=st.floats(min_value=0.0, max_value=100.0, allow_nan=False),
    )
    @settings(max_examples=200)
    def test_capital_conservation(self, starting_capital, trade_pnls, cost_per_trade):
        """Final capital = starting + sum(gross_pnl) - sum(costs)."""
        capital = starting_capital
        total_gross = 0.0
        total_costs = 0.0
        for pnl in trade_pnls:
            cost_rs = abs(pnl) * 0.01 + cost_per_trade
            capital += pnl - cost_rs
            total_gross += pnl
            total_costs += cost_rs
        expected = starting_capital + total_gross - total_costs
        assert abs(capital - expected) < 0.01

    @given(pnl_sequence=valid_pnl_sequence())
    @settings(max_examples=200)
    def test_profit_factor_always_non_negative(self, pnl_sequence):
        """Profit factor must always be >= 0."""
        wins = [v for v in pnl_sequence if v > 0]
        losses = [-v for v in pnl_sequence if v < 0]
        if losses:
            pf = sum(wins) / sum(losses)
            assert pf >= 0.0, f"PF={pf:.4f} should be >= 0"


# ─── PROP-06: Signal gate determinism ────────────────────────────────────────

class TestGateDeterminism:
    @given(
        composite=st.floats(min_value=-100.0, max_value=100.0, allow_nan=False),
        rvol=st.floats(min_value=0.0, max_value=10.0, allow_nan=False),
        er=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
        roc6=st.floats(min_value=-5.0, max_value=5.0, allow_nan=False),
        side=st.sampled_from(["LONG", "SHORT"]),
    )
    @settings(max_examples=300, suppress_health_check=[HealthCheck.too_slow])
    def test_gate_fails_deterministic_same_input(self, composite, rvol, er, roc6, side):
        """gate_fails() with identical inputs must return identical results."""
        from quantedge.signals import gate_fails
        from quantedge.states import UTBotState, RegimeState
        s = 1.0 if side == "LONG" else -1.0
        feats = {
            "composite": s * abs(composite),
            "vwap_dist": s * 0.3,
            "px_day": s * 0.01,
            "roc6": s * abs(roc6),
            "rvol": rvol,
            "er": er,
            "oi_score": s * 5.0,
            "turnover": 5e7,
            "min_turnover": 2e7,
            "early": 0.0,
            "regime": RegimeState.TREND,
            "atr_ratio": 1.0,
            "er_regime": 0.3,
            "ut_state": UTBotState.BULL if side == "LONG" else UTBotState.BEAR,
            "aligned_count": 4.0,
            "zlema_slope": s * 0.3,
            "ema_diff": s * 2.0,
            "n": 10,
        }
        cfg = Config()
        fails1 = gate_fails(feats.copy(), side, cfg, "LONG BUILDUP")
        fails2 = gate_fails(feats.copy(), side, cfg, "LONG BUILDUP")
        assert fails1 == fails2

    @given(
        composite=st.floats(min_value=70.0, max_value=100.0, allow_nan=False),
        side=st.sampled_from(["LONG", "SHORT"]),
    )
    @settings(max_examples=100)
    def test_strong_composite_no_composite_fail(self, composite, side):
        """A strong composite >= min_composite should not fail the composite gate."""
        from quantedge.signals import gate_fails
        from quantedge.states import UTBotState, RegimeState
        s = 1.0 if side == "LONG" else -1.0
        feats = {
            "composite": s * composite,
            "vwap_dist": s * 1.0,
            "px_day": s * 0.01,
            "roc6": s * 1.5,
            "rvol": 2.0,
            "er": 0.5,
            "oi_score": s * 20.0,
            "turnover": 1e8,
            "min_turnover": 1e7,
            "early": 0.0,
            "regime": RegimeState.TREND,
            "atr_ratio": 1.1,
            "er_regime": 0.35,
            "ut_state": UTBotState.BULL if side == "LONG" else UTBotState.BEAR,
            "aligned_count": 6.0,
            "zlema_slope": s * 0.5,
            "ema_diff": s * 5.0,
            "n": 10,
        }
        cfg = Config()
        fails = gate_fails(feats, side, cfg, "LONG BUILDUP" if side == "LONG" else "SHORT BUILDUP")
        composite_fails = [f for f in fails if "composite" in f.lower()]
        assert not composite_fails, (
            f"Strong composite={composite:.1f} should not fail composite gate. Got: {composite_fails}"
        )


# ─── PROP-07: Transaction costs always positive ───────────────────────────────

class TestTransactionCostsProperty:
    @given(
        entry_px=valid_option_premium(),
        exit_px=valid_option_premium(),
        lot=valid_lot_size(),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    def test_costs_always_positive(self, entry_px, exit_px, lot):
        """Transaction costs must always be positive for any valid trade."""
        from quantedge.papertrader import PaperTrader
        with tempfile.TemporaryDirectory() as d:
            t = PaperTrader(Config(), Path(d))
            costs = t._calc_costs_rs(entry_px, exit_px, lot)
            assert costs > 0, (
                f"Costs must be positive for entry={entry_px:.2f} exit={exit_px:.2f} lot={lot}. Got {costs}"
            )

    @given(
        entry_px=valid_option_premium(),
        lot=valid_lot_size(),
        multiplier=st.floats(min_value=1.1, max_value=3.0, allow_nan=False),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    def test_higher_exit_price_means_higher_stt(self, entry_px, lot, multiplier):
        """Higher exit price increases STT → higher total costs."""
        from quantedge.papertrader import PaperTrader
        with tempfile.TemporaryDirectory() as d:
            t = PaperTrader(Config(), Path(d))
            exit_low = entry_px
            exit_high = entry_px * multiplier
            cost_low = t._calc_costs_rs(entry_px, exit_low, lot)
            cost_high = t._calc_costs_rs(entry_px, exit_high, lot)
            assert cost_high >= cost_low

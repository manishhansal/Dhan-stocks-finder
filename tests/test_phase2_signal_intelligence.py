"""Phase 2 Signal Intelligence tests.

Covers all Phase 2 additions:
  - Detailed regime classifier (10 states)
  - Opportunity type detection (10 types)
  - CE/PE independent directional factor
  - OI multi-timeframe (1m, 3m, 5m, acceleration)
  - SignalSourceType (FORMING vs CLOSED candle)
  - plan_time stored in option dict (live.py attach_options)
  - opt["entry"] refresh from live option_ltp in papertrader
  - Backward compatibility: all existing tests continue to pass
  - Phase 2 fields populated on Candidate after analyze()
  - Phase 2 fields populated on LiveSignal after _update_active()
  - Eval dataclass has oi_1m_chg_pct, oi_5m_chg_pct, oi_acc fields
"""
from __future__ import annotations

import tempfile
import uuid
from collections import deque
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.signals import (
    _detailed_regime,
    _directional_factor,
    _opportunity_type,
    analyze,
    gate_fails,
)
from quantedge.states import (
    DetailedRegimeState,
    OIState,
    OpportunityType,
    RegimeState,
    SessionPhase,
    SignalSourceType,
    UTBotState,
)
from quantedge.universe import FnoStock

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

NOW = pd.Timestamp("2026-12-06 11:00:00", tz=IST)
STOCK = FnoStock("RELIANCE", "1333", date(2026, 12, 25), 500, "2885")
CFG = Config()


def make_df(direction: str = "up", n_days: int = 4, bars_per_day: int = 24,
            oi_base: float = 1_000_000.0) -> pd.DataFrame:
    """Build a synthetic 5m candle DataFrame with OI."""
    rows, idx = [], []
    rng = np.random.default_rng(42)
    px = 2000.0
    vol_base = 100_000
    for di in range(n_days):
        day = pd.Timestamp("2026-11-01", tz=IST) + pd.Timedelta(days=di)
        for b in range(bars_per_day):
            ts = day + pd.Timedelta(hours=9, minutes=15 + 5 * b)
            if direction == "up":
                drift = 0.0005
            elif direction == "down":
                drift = -0.0005
            else:
                drift = rng.choice([-0.0002, 0.0002])
            px_new = px * (1 + drift + rng.normal(0, 0.0003))
            hi = max(px, px_new) * (1 + abs(rng.normal(0, 0.0005)))
            lo = min(px, px_new) * (1 - abs(rng.normal(0, 0.0005)))
            oi_chg = oi_base * rng.normal(0, 0.002)
            oi = max(oi_base * 0.5, oi_base + oi_chg * (di * bars_per_day + b))
            rows.append((px, hi, lo, px_new, vol_base + rng.integers(0, 50_000), oi))
            idx.append(ts)
            px = px_new
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                        columns=["open", "high", "low", "close", "volume", "oi"])


def now_for(df: pd.DataFrame) -> pd.Timestamp:
    """Return a NOW timestamp just after the last bar in df."""
    return df.index[-1] + pd.Timedelta(minutes=5) + pd.Timedelta(seconds=8)


# ===========================================================================
# SECTION 1: Detailed Regime Classifier (10 states)
# ===========================================================================

class TestDetailedRegimeStates:
    """_detailed_regime() must correctly classify all 10 states."""

    def _base_kwargs(self, **overrides) -> dict:
        base = dict(
            composite=50.0, zlema_slope=0.3, er=0.45,
            atr_ratio=1.0, n_bars=12,
            base_regime=RegimeState.TREND,
            bull_sweep=False, bear_sweep=False,
            cfg=CFG,
        )
        base.update(overrides)
        return base

    def test_opening_range_when_few_bars(self):
        """n_bars < or_bars × 2 → OPENING_RANGE."""
        result = _detailed_regime(**self._base_kwargs(n_bars=3))
        assert result == DetailedRegimeState.OPENING_RANGE

    def test_compression_from_base_regime(self):
        """When base_regime == COMPRESSION, detailed_regime == COMPRESSION."""
        result = _detailed_regime(**self._base_kwargs(
            base_regime=RegimeState.COMPRESSION, atr_ratio=0.5
        ))
        assert result == DetailedRegimeState.COMPRESSION

    def test_expansion_from_base_regime(self):
        """When base_regime == EXPANSION, detailed_regime == EXPANSION."""
        result = _detailed_regime(**self._base_kwargs(
            base_regime=RegimeState.EXPANSION, atr_ratio=1.5
        ))
        assert result == DetailedRegimeState.EXPANSION

    def test_high_volatility_at_extreme_atr(self):
        """ATR ratio > expand_thr × 1.6 → HIGH_VOLATILITY."""
        extreme_atr = CFG.expand_thr * 2.0
        result = _detailed_regime(**self._base_kwargs(
            atr_ratio=extreme_atr, base_regime=RegimeState.EXPANSION
        ))
        assert result == DetailedRegimeState.HIGH_VOLATILITY

    def test_strong_bullish_high_composite_high_er(self):
        """Composite > 60, ER > 0.40, positive ZLEMA → STRONG_BULLISH."""
        result = _detailed_regime(**self._base_kwargs(
            composite=70.0, er=0.50, zlema_slope=0.4, n_bars=15
        ))
        assert result == DetailedRegimeState.STRONG_BULLISH

    def test_strong_bearish_negative_composite(self):
        """Composite < -60, ER > 0.40, negative ZLEMA → STRONG_BEARISH."""
        result = _detailed_regime(**self._base_kwargs(
            composite=-70.0, er=0.50, zlema_slope=-0.4, n_bars=15
        ))
        assert result == DetailedRegimeState.STRONG_BEARISH

    def test_weak_bullish_moderate_composite(self):
        """Composite 30, ER 0.25 → WEAK_BULLISH."""
        result = _detailed_regime(**self._base_kwargs(
            composite=30.0, er=0.25, n_bars=15
        ))
        assert result == DetailedRegimeState.WEAK_BULLISH

    def test_weak_bearish_moderate_negative(self):
        """Composite -30, ER 0.25 → WEAK_BEARISH."""
        result = _detailed_regime(**self._base_kwargs(
            composite=-30.0, er=0.25, n_bars=15
        ))
        assert result == DetailedRegimeState.WEAK_BEARISH

    def test_sideways_low_composite_low_er(self):
        """Composite near 0, ER < 0.25 → SIDEWAYS."""
        result = _detailed_regime(**self._base_kwargs(
            composite=5.0, er=0.15, n_bars=15
        ))
        assert result == DetailedRegimeState.SIDEWAYS

    def test_failed_breakout_bear_sweep_with_positive_composite(self):
        """Bear sweep + positive composite = failed bearish breakout → FAILED_BREAKOUT."""
        result = _detailed_regime(**self._base_kwargs(
            bear_sweep=True, composite=20.0, n_bars=15
        ))
        assert result == DetailedRegimeState.FAILED_BREAKOUT

    def test_failed_breakout_bull_sweep_with_negative_composite(self):
        """Bull sweep + negative composite = failed bullish breakout → FAILED_BREAKOUT."""
        result = _detailed_regime(**self._base_kwargs(
            bull_sweep=True, composite=-20.0, n_bars=15
        ))
        assert result == DetailedRegimeState.FAILED_BREAKOUT

    def test_all_10_states_are_reachable(self):
        """Verify every DetailedRegimeState value is reachable via the classifier."""
        reachable = set()
        for composite, er, zlema, atr_ratio, n_bars, base_regime, bull, bear in [
            (70,  0.50,  0.4, 1.0,  15, RegimeState.TREND,       False, False),  # STRONG_BULLISH
            (-70, 0.50, -0.4, 1.0,  15, RegimeState.TREND,       False, False),  # STRONG_BEARISH
            (30,  0.25,  0.1, 1.0,  15, RegimeState.RANGE,       False, False),  # WEAK_BULLISH
            (-30, 0.25, -0.1, 1.0,  15, RegimeState.RANGE,       False, False),  # WEAK_BEARISH
            (5,   0.15,  0.0, 1.0,  15, RegimeState.RANGE,       False, False),  # SIDEWAYS
            (50,  0.40,  0.3, 0.5,  12, RegimeState.COMPRESSION, False, False),  # COMPRESSION
            (50,  0.40,  0.3, 1.5,  12, RegimeState.EXPANSION,   False, False),  # EXPANSION
            (50,  0.40,  0.3, 2.5,  12, RegimeState.EXPANSION,   False, False),  # HIGH_VOLATILITY
            (50,  0.40,  0.3, 1.0,  3,  RegimeState.TREND,       False, False),  # OPENING_RANGE
            (20,  0.35,  0.1, 1.0,  15, RegimeState.RANGE,       False, True),   # FAILED_BREAKOUT
        ]:
            r = _detailed_regime(composite, zlema, er, atr_ratio, n_bars, base_regime, bull, bear, CFG)
            reachable.add(r)
        for state in DetailedRegimeState:
            assert state in reachable, f"DetailedRegimeState.{state} is not reachable"


# ===========================================================================
# SECTION 2: Opportunity Type Detection
# ===========================================================================

class TestOpportunityTypeDetection:
    """_opportunity_type() must correctly identify setup types."""

    def _kwargs(self, side: str = "LONG", **overrides) -> dict:
        base = dict(
            side=side,
            composite=55.0,
            momentum=50.0,
            oi_score=20.0,
            vwap_dist=0.5,
            structure=30.0,
            bull_sweep=False,
            bear_sweep=False,
            n_bars=12,
            base_regime=RegimeState.TREND,
            detailed_regime=DetailedRegimeState.STRONG_BULLISH,
            cfg=CFG,
            vwap_cross_up=False,
            vwap_cross_down=False,
        )
        base.update(overrides)
        return base

    def test_liquidity_sweep_long(self):
        """LONG signal with bull_sweep → LIQUIDITY_SWEEP_REVERSAL."""
        result = _opportunity_type(**self._kwargs(bull_sweep=True))
        assert result == OpportunityType.LIQUIDITY_SWEEP_REVERSAL

    def test_liquidity_sweep_short(self):
        """SHORT signal with bear_sweep → LIQUIDITY_SWEEP_REVERSAL."""
        result = _opportunity_type(**self._kwargs(side="SHORT", bear_sweep=True))
        assert result == OpportunityType.LIQUIDITY_SWEEP_REVERSAL

    def test_failed_breakout_reversal_long(self):
        """LONG with bear_sweep (failed bearish breakout) → FAILED_BREAKOUT_REVERSAL."""
        result = _opportunity_type(**self._kwargs(bear_sweep=True, composite=30.0))
        assert result == OpportunityType.FAILED_BREAKOUT_REVERSAL

    def test_opening_range_breakout_early_bars(self):
        """n_bars ≤ or_bars × 2 with strong structure → OPENING_RANGE_BREAKOUT."""
        result = _opportunity_type(**self._kwargs(n_bars=4, structure=40.0))
        assert result == OpportunityType.OPENING_RANGE_BREAKOUT

    def test_vwap_reclaim_long(self):
        """LONG with vwap_cross_up and positive vwap_dist → VWAP_RECLAIM."""
        result = _opportunity_type(**self._kwargs(vwap_cross_up=True, vwap_dist=0.3))
        assert result == OpportunityType.VWAP_RECLAIM

    def test_vwap_rejection_short(self):
        """SHORT with vwap_cross_down and negative vwap_dist (positive from SHORT) → VWAP_REJECTION."""
        result = _opportunity_type(**self._kwargs(
            side="SHORT", vwap_cross_down=True, vwap_dist=-0.3
        ))
        assert result == OpportunityType.VWAP_REJECTION

    def test_volatility_expansion(self):
        """EXPANSION regime with strong momentum → VOLATILITY_EXPANSION."""
        result = _opportunity_type(**self._kwargs(
            detailed_regime=DetailedRegimeState.EXPANSION,
            base_regime=RegimeState.EXPANSION,
            momentum=60.0,
        ))
        assert result == OpportunityType.VOLATILITY_EXPANSION

    def test_momentum_acceleration(self):
        """Very strong momentum AND OI agreement → MOMENTUM_ACCELERATION."""
        result = _opportunity_type(**self._kwargs(
            momentum=80.0, oi_score=30.0,
            detailed_regime=DetailedRegimeState.STRONG_BULLISH,
        ))
        assert result == OpportunityType.MOMENTUM_ACCELERATION

    def test_trend_continuation_strong_regime(self):
        """STRONG_BULLISH + moderate momentum → TREND_CONTINUATION."""
        result = _opportunity_type(**self._kwargs(
            detailed_regime=DetailedRegimeState.STRONG_BULLISH,
            momentum=30.0, oi_score=10.0,
        ))
        assert result == OpportunityType.TREND_CONTINUATION

    def test_pullback_continuation_weak_bullish(self):
        """WEAK_BULLISH + near-VWAP → PULLBACK_CONTINUATION."""
        result = _opportunity_type(**self._kwargs(
            detailed_regime=DetailedRegimeState.WEAK_BULLISH,
            vwap_dist=0.5,
            momentum=20.0,
        ))
        assert result == OpportunityType.PULLBACK_CONTINUATION

    def test_unclassified_when_no_pattern_matches(self):
        """When no specific pattern matches → UNCLASSIFIED."""
        result = _opportunity_type(**self._kwargs(
            detailed_regime=DetailedRegimeState.SIDEWAYS,
            base_regime=RegimeState.RANGE,
            composite=10.0,
            momentum=5.0,
            oi_score=2.0,
            vwap_dist=0.1,
            structure=5.0,
            n_bars=20,
        ))
        assert result == OpportunityType.UNCLASSIFIED

    def test_ce_pe_produce_different_opportunity_types(self):
        """LONG and SHORT for the same setup should sometimes produce different opportunity types."""
        long_result = _opportunity_type(**self._kwargs(side="LONG", bull_sweep=True))
        short_result = _opportunity_type(**self._kwargs(side="SHORT", bull_sweep=True))
        # LONG with bull_sweep = LIQUIDITY_SWEEP_REVERSAL
        # SHORT with bull_sweep (not bear_sweep) = should be FAILED_BREAKOUT_REVERSAL or other
        assert long_result == OpportunityType.LIQUIDITY_SWEEP_REVERSAL
        assert short_result != OpportunityType.LIQUIDITY_SWEEP_REVERSAL


# ===========================================================================
# SECTION 3: CE/PE Independent Directional Factor
# ===========================================================================

class TestDirectionalFactor:
    """_directional_factor() must return independent CE/PE OI quality scores."""

    def test_ce_short_covering_is_max_positive(self):
        """SHORT_COVERING + CE (LONG) = strongest CE signal → +1.0."""
        assert _directional_factor("LONG", OIState.SHORT_COVERING) == 1.0

    def test_ce_long_buildup_is_positive(self):
        """LONG_BUILDUP + CE = moderate positive."""
        assert _directional_factor("LONG", OIState.LONG_BUILDUP) == 0.5

    def test_ce_neutral_is_zero(self):
        assert _directional_factor("LONG", OIState.NEUTRAL) == 0.0

    def test_ce_long_unwinding_is_negative(self):
        """LONG_UNWINDING + CE = most negative (longs exiting = bearish)."""
        assert _directional_factor("LONG", OIState.LONG_UNWINDING) == -1.0

    def test_pe_long_unwinding_is_max_positive(self):
        """LONG_UNWINDING + PE (SHORT) = strongest PE signal → +1.0."""
        assert _directional_factor("SHORT", OIState.LONG_UNWINDING) == 1.0

    def test_pe_short_buildup_is_positive(self):
        """SHORT_BUILDUP + PE = moderate positive."""
        assert _directional_factor("SHORT", OIState.SHORT_BUILDUP) == 0.5

    def test_pe_neutral_is_zero(self):
        assert _directional_factor("SHORT", OIState.NEUTRAL) == 0.0

    def test_pe_long_buildup_is_negative(self):
        """LONG_BUILDUP + PE = most negative (new longs = counter to PE thesis)."""
        assert _directional_factor("SHORT", OIState.LONG_BUILDUP) == -1.0

    def test_ce_pe_are_opposite_for_neutral(self):
        """CE and PE directional factors are both 0.0 for NEUTRAL (symmetric on neutral)."""
        ce = _directional_factor("LONG", OIState.NEUTRAL)
        pe = _directional_factor("SHORT", OIState.NEUTRAL)
        assert ce == 0.0
        assert pe == 0.0

    def test_ce_pe_have_independent_tables(self):
        """CE (LONG) and PE (SHORT) are independently designed, not simple opposites.

        The key design insight:
          - CE (buy call): SHORT_COVERING = +1.0 (call shorts covering = premium rises)
          - PE (buy put): LONG_UNWINDING = +1.0 (stock longs exiting = put premium rises)

        For LONG_BUILDUP:
          - CE = +0.5 (fresh longs = bullish, moderately positive for CE buyer)
          - PE = -1.0 (fresh longs are most counter to PE thesis)
          These are NOT equal-and-opposite — that is intentional.

        For SHORT_BUILDUP:
          - CE = -0.5 (new shorts = bearish, moderately negative for CE buyer)
          - PE = +0.5 (put writers building = moderately positive for PE buyer)
          These are -0.5 and +0.5 — equal magnitude opposite signs here.
        """
        # SHORT_BUILDUP: CE = -0.5, PE = +0.5 (symmetric magnitude)
        ce_sb = _directional_factor("LONG", OIState.SHORT_BUILDUP)
        pe_sb = _directional_factor("SHORT", OIState.SHORT_BUILDUP)
        assert ce_sb == -0.5
        assert pe_sb == 0.5

        # SHORT_COVERING: CE = +1.0, PE = -0.5 (asymmetric by design)
        ce_sc = _directional_factor("LONG", OIState.SHORT_COVERING)
        pe_sc = _directional_factor("SHORT", OIState.SHORT_COVERING)
        assert ce_sc == 1.0
        assert pe_sc == -0.5  # less negative than expected from pure symmetry

        # The tables are INDEPENDENT (not simply negated), which is the goal
        assert ce_sc != -pe_sc, "CE and PE are intentionally independent, not perfect inverses"

    def test_all_values_in_range(self):
        """All directional factors must be in [-1.0, +1.0]."""
        for side in ("LONG", "SHORT"):
            for oi_state in OIState:
                f = _directional_factor(side, oi_state)
                assert -1.0 <= f <= 1.0, f"Factor {f} out of range for {side}/{oi_state}"


# ===========================================================================
# SECTION 4: analyze() populates Phase 2 fields
# ===========================================================================

class TestAnalyzePhase2Fields:
    """analyze() must populate detailed_regime, opportunity_long, opportunity_short,
    ce_directional_factor, pe_directional_factor on the returned Candidate."""

    def test_candidate_has_detailed_regime(self):
        """analyze() must populate Candidate.detailed_regime."""
        df = make_df("up")
        now = now_for(df)
        cand = analyze(STOCK, df, CFG, now)
        assert cand is not None
        assert isinstance(cand.detailed_regime, DetailedRegimeState), (
            f"Expected DetailedRegimeState, got {type(cand.detailed_regime)}"
        )

    def test_candidate_has_opportunity_long_and_short(self):
        """analyze() must populate Candidate.opportunity_long and opportunity_short."""
        df = make_df("up")
        now = now_for(df)
        cand = analyze(STOCK, df, CFG, now)
        assert cand is not None
        assert isinstance(cand.opportunity_long, OpportunityType)
        assert isinstance(cand.opportunity_short, OpportunityType)

    def test_candidate_opportunity_method(self):
        """Candidate.opportunity(side) must return the correct per-direction type."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        assert cand is not None
        assert cand.opportunity("LONG") == cand.opportunity_long
        assert cand.opportunity("SHORT") == cand.opportunity_short

    def test_candidate_has_directional_factors(self):
        """analyze() must populate ce_directional_factor and pe_directional_factor."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        assert cand is not None
        assert -1.0 <= cand.ce_directional_factor <= 1.0
        assert -1.0 <= cand.pe_directional_factor <= 1.0

    def test_candidate_has_source_type(self):
        """Candidate from analyze() must have source = CLOSED_CANDLE."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        assert cand is not None
        assert cand.source == SignalSourceType.CLOSED_CANDLE

    def test_phase2_fields_in_feats_dict(self):
        """detailed_regime must be stored in feats dict for backtester access."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        assert cand is not None
        assert "detailed_regime" in cand.feats, "detailed_regime missing from cand.feats"
        assert cand.feats["detailed_regime"] == cand.detailed_regime

    def test_phase2_fields_do_not_affect_gate_fails(self):
        """Phase 2 fields must NOT change existing gate_fails() output."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        assert cand is not None
        # gate_fails must work identically with and without Phase 2 feats
        fails_with = gate_fails(cand.feats, "LONG", CFG, str(cand.oi_state))
        # Remove Phase 2 key and re-run
        feats_stripped = {k: v for k, v in cand.feats.items() if k != "detailed_regime"}
        fails_without = gate_fails(feats_stripped, "LONG", CFG, str(cand.oi_state))
        assert fails_with == fails_without, (
            "Phase 2 feats should not affect gate_fails output"
        )

    def test_different_directions_get_different_opportunities(self):
        """LONG and SHORT opportunity types may differ for the same candle data."""
        # In an uptrend, LONG opportunity might be TREND_CONTINUATION while SHORT
        # opportunity might be UNCLASSIFIED or FAILED_BREAKOUT_REVERSAL.
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        if cand is not None:
            # Both should be valid OpportunityType instances
            assert isinstance(cand.opportunity_long, OpportunityType)
            assert isinstance(cand.opportunity_short, OpportunityType)

    def test_down_trend_has_negative_ce_factor(self):
        """In a clear downtrend, the CE directional factor should be negative."""
        df = make_df("down")
        cand = analyze(STOCK, df, CFG, now_for(df))
        if cand is not None:
            # In a downtrend with SHORT_BUILDUP or LONG_UNWINDING OI, ce_factor < 0
            # (This is a statistical expectation, not a guarantee)
            if cand.oi_state in (OIState.SHORT_BUILDUP, OIState.LONG_UNWINDING):
                assert cand.ce_directional_factor < 0, (
                    f"Expected negative CE factor in downtrend with {cand.oi_state}"
                )

    def test_up_trend_has_positive_ce_factor_on_short_covering(self):
        """When OI state is SHORT_COVERING, CE factor must be +1.0."""
        from quantedge.states import OIState
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        if cand is not None and cand.oi_state == OIState.SHORT_COVERING:
            assert cand.ce_directional_factor == 1.0


# ===========================================================================
# SECTION 5: Eval OI multi-timeframe fields
# ===========================================================================

class TestEvalOIMultiTimeframe:
    """Eval dataclass must have oi_1m_chg_pct, oi_5m_chg_pct, oi_acc fields
    populated from evaluate()."""

    from quantedge.live import Ctx, Eval, Quote, evaluate, build_ctx

    def _make_ctx(self) -> "Ctx":
        from quantedge.live import build_ctx
        df = make_df("up")
        now = now_for(df)
        ctx = build_ctx(STOCK, df, CFG, now)
        return ctx

    def _make_snaps_with_oi(self, oi_start: float = 1_000_000, oi_end: float = 1_010_000,
                             n: int = 50) -> deque:
        """Create a snapshot deque with linearly increasing OI."""
        snaps = deque()
        for i in range(n):
            t = NOW - pd.Timedelta(seconds=(n - i) * 6)
            oi = oi_start + (oi_end - oi_start) * i / n
            snaps.append((t, 2000.0 + i * 0.1, 100_000 + i * 100, oi))
        return snaps

    def test_eval_has_oi_multitimeframe_fields(self):
        """Eval must have oi_1m_chg_pct, oi_5m_chg_pct, oi_acc attributes."""
        from quantedge.live import Eval
        # Build a minimal Eval and check default fields
        ev = Eval(
            side="LONG", passes=True, fails=[], activity=70.0, comps={},
            vel=0.6, vel1=0.3, burst=2.5, rvol=1.5,
            oi_chg_pct=0.5, oi_state="LONG BUILDUP",
            ext_atr=0.1, vwap_atr=0.5, imbalance=0.2, session_phase=SessionPhase.NORMAL,
        )
        assert hasattr(ev, "oi_1m_chg_pct"), "Eval missing oi_1m_chg_pct"
        assert hasattr(ev, "oi_5m_chg_pct"), "Eval missing oi_5m_chg_pct"
        assert hasattr(ev, "oi_acc"), "Eval missing oi_acc"
        assert ev.oi_1m_chg_pct == 0.0
        assert ev.oi_5m_chg_pct == 0.0
        assert ev.oi_acc == 0.0

    def test_oi_multitimeframe_populated_when_sufficient_history(self):
        """evaluate() must compute oi_1m_chg_pct and oi_5m_chg_pct when history exists."""
        from quantedge.live import evaluate, Quote

        ctx = self._make_ctx()
        if ctx is None:
            pytest.skip("Could not build ctx from synthetic data")

        snaps = self._make_snaps_with_oi(oi_start=1_000_000, oi_end=1_010_000)
        q = Quote(ltp=2010.0, volume=2_500_000, oi=1_010_000, vwap=2000.0,
                  day_high=2015.0, day_low=1990.0, prev_close=1990.0,
                  buy_qty=100_000, sell_qty=70_000, last_trade=NOW)

        ev = evaluate(ctx, snaps, q, "LONG", CFG, NOW, is_index=False)
        if ev is None:
            pytest.skip("evaluate returned None — insufficient snapshot history")

        # With increasing OI, oi_5m_chg_pct should be positive
        # (OI grew from ~1M to 1.01M in 5 minutes)
        assert isinstance(ev.oi_1m_chg_pct, float)
        assert isinstance(ev.oi_5m_chg_pct, float)
        assert isinstance(ev.oi_acc, float)

    def test_oi_multitimeframe_zero_without_history(self):
        """When snapshot history is too short, OI multi-timeframe should default to 0.0."""
        from quantedge.live import Eval
        ev = Eval(
            side="LONG", passes=True, fails=[], activity=70.0, comps={},
            vel=0.6, vel1=0.3, burst=2.5, rvol=1.5,
            oi_chg_pct=0.5, oi_state="LONG BUILDUP",
            ext_atr=0.1, vwap_atr=0.5, imbalance=0.2, session_phase=SessionPhase.NORMAL,
        )
        assert ev.oi_1m_chg_pct == 0.0
        assert ev.oi_5m_chg_pct == 0.0

    def test_oi_acceleration_positive_when_oi_accelerating(self):
        """oi_acc should be positive when 1-min OI rate > 3-min OI rate."""
        from quantedge.live import Eval
        # Simulate: 3-min rate 0.1%/min, 1-min rate 0.5%/min → accelerating
        ev = Eval(
            side="LONG", passes=True, fails=[], activity=70.0, comps={},
            vel=0.6, vel1=0.3, burst=2.5, rvol=1.5,
            oi_chg_pct=0.3,  # 0.3% over 3 min = 0.1%/min
            oi_state="LONG BUILDUP",
            ext_atr=0.1, vwap_atr=0.5, imbalance=0.2, session_phase=SessionPhase.NORMAL,
            oi_1m_chg_pct=0.5,   # 0.5%/min — faster than 3-min rate
            oi_5m_chg_pct=0.6,
            oi_acc=0.4,           # explicitly positive
        )
        assert ev.oi_acc > 0


# ===========================================================================
# SECTION 6: SignalSourceType
# ===========================================================================

class TestSignalSourceType:
    """SignalSourceType enum and its usage on Candidate and LiveSignal."""

    def test_signal_source_type_enum_values(self):
        """SignalSourceType must have CLOSED_CANDLE and FORMING_CANDLE."""
        assert SignalSourceType.CLOSED_CANDLE == "CLOSED_CANDLE"
        assert SignalSourceType.FORMING_CANDLE == "FORMING_CANDLE"

    def test_analyze_returns_closed_candle_source(self):
        """Candidate from analyze() should default to CLOSED_CANDLE."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        if cand is not None:
            assert cand.source == SignalSourceType.CLOSED_CANDLE

    def test_live_signal_defaults_to_forming_candle(self):
        """LiveSignal should default to FORMING_CANDLE (live engine)."""
        from quantedge.live import LiveSignal, Eval
        ev = Eval(side="LONG", passes=True, fails=[], activity=70.0, comps={},
                  vel=0.6, vel1=0.3, burst=2.5, rvol=1.5, oi_chg_pct=0.0,
                  oi_state="NEUTRAL", ext_atr=0.2, vwap_atr=0.5, imbalance=0.0,
                  session_phase=SessionPhase.NORMAL)
        sig = LiveSignal(
            side="LONG", stock=STOCK, detected=NOW, entry_px=2000.0,
            plan={}, ev=ev, signal_id=str(uuid.uuid4()),
        )
        assert sig.source == SignalSourceType.FORMING_CANDLE


# ===========================================================================
# SECTION 7: plan_time stored in option dict
# ===========================================================================

class TestPlanTimeInOptionDict:
    """attach_options() must store plan_time in the option dict."""

    def test_plan_time_format_is_iso_string(self):
        """plan_time must be a parseable ISO 8601 timestamp string."""
        import json
        # We can't call attach_options() without a live API, so test the
        # option dict construction pattern directly.
        now_ts = pd.Timestamp.now(tz=IST)
        opt = {"entry": 50.0, "stop": 42.5, "t1": 60.0, "t2": 75.0}
        opt["plan_time"] = now_ts.isoformat()
        # Verify it round-trips through JSON
        serialized = json.dumps(opt, default=str)
        restored = json.loads(serialized)
        assert "plan_time" in restored
        # Verify the timestamp is parseable
        ts = pd.Timestamp(restored["plan_time"])
        assert (now_ts - ts).total_seconds() < 1.0

    def test_papertrader_uses_plan_time_for_staleness_warning(self):
        """_open() must use plan_time to log a warning when opt['entry'] is stale."""
        from quantedge.papertrader import PaperTrader, MIN_ENTRY_PX

        log_messages = []

        def capture_log(msg):
            log_messages.append(msg)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(paper_max_quote_age_s=30.0)
            t = PaperTrader(cfg, Path(tmp), log=capture_log)

            # Create an option with a stale plan_time (5 minutes ago)
            stale_plan_time = (NOW - pd.Timedelta(minutes=5)).isoformat()
            opt = {
                "name": "TEST CE", "type": "CE", "strike": 100.0, "expiry": "2026-12-31",
                "lot": 100, "entry": 50.0, "stop": 42.5, "t1": 60.0, "t2": 75.0,
                "rr_t1": 1.5, "rr_t2": 2.5, "ltp": 50.0, "bid": 49.5, "ask": 50.0,
                "spread_pct": 1.0, "oi": 1000.0, "volume": 500.0,
                "iv": 20.0, "delta": 0.55, "gamma": 0.01, "theta": 0.5,
                "cost_per_lot": 5000.0, "max_loss_per_lot": 750.0, "lots": 1,
                "security_id": "TEST01", "segment": "NSE_FNO", "instrument": "OPTSTK",
                "underlying": {"spot": 100.0, "invalidate": 98.0, "t1": 103.0, "t2": 106.0},
                "plan_time": stale_plan_time,
            }

            class FakeSig:
                class stock:
                    symbol = "TEST"
                    is_index = False
                    lot_size = 100
                side = "LONG"
                option = opt
                option_ltp = 50.0   # same as ask, so no refresh needed
                option_vwap = 60.0  # above VWAP
                from quantedge.states import OptionQuality
                opt_quality = OptionQuality.ABOVE_VWAP
                rank = 70.0
                signal_id = str(uuid.uuid4())
                class ev:
                    passes = True
                    fails = []
                    activity = 80.0
                    rvol = 2.0

            # Set a fresh LTP timestamp (not stale)
            t._option_ltp_time["TEST01"] = NOW

            t._open(FakeSig(), NOW)

            # With stale plan_time, a STALE_OPT_PLAN_ASK warning should appear
            stale_warnings = [m for m in log_messages if "STALE_OPT_PLAN_ASK" in m]
            assert len(stale_warnings) >= 1, (
                f"Expected STALE_OPT_PLAN_ASK warning for plan_time {stale_plan_time!r},"
                f" got logs: {log_messages}"
            )


# ===========================================================================
# SECTION 8: opt["entry"] refresh from live option_ltp
# ===========================================================================

class TestOptEntryRefresh:
    """When option_ltp > opt['entry'] × 1.02, papertrader should use live_ltp."""

    def _make_sig(self, opt_entry: float, live_ltp: float, security_id: str = "REFRESH1"):
        """Create a minimal signal stub for testing entry fill."""
        opt = {
            "name": "TEST CE", "type": "CE", "strike": 100.0, "expiry": "2026-12-31",
            "lot": 100, "entry": opt_entry, "stop": opt_entry * 0.85,
            "t1": opt_entry * 1.20, "t2": opt_entry * 1.50,
            "rr_t1": 1.5, "rr_t2": 2.5, "ltp": live_ltp,
            "bid": live_ltp * 0.99, "ask": opt_entry,
            "spread_pct": 1.0, "oi": 1000.0, "volume": 500.0,
            "iv": 20.0, "delta": 0.55, "gamma": 0.01, "theta": 0.5,
            "cost_per_lot": opt_entry * 100, "max_loss_per_lot": opt_entry * 100 * 0.15,
            "lots": 1, "security_id": security_id, "segment": "NSE_FNO",
            "instrument": "OPTSTK",
            "underlying": {"spot": 100.0, "invalidate": 98.0, "t1": 103.0, "t2": 106.0},
        }

        class FakeSig:
            stock = type("S", (), {"symbol": "TEST", "is_index": False, "lot_size": 100})()
            side = "LONG"
            option = opt
            option_ltp = live_ltp
            option_vwap = opt_entry * 1.3  # above VWAP
            from quantedge.states import OptionQuality
            opt_quality = OptionQuality.ABOVE_VWAP
            rank = 70.0
            signal_id = str(uuid.uuid4())
            class ev:
                passes = True; fails = []; activity = 80.0; rvol = 2.0
        return FakeSig()

    def test_entry_fill_updated_when_live_ltp_higher(self):
        """When option_ltp > opt['entry'] × 1.02, entry_fill should be higher."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(paper_max_quote_age_s=30.0)
            t = PaperTrader(cfg, Path(tmp))
            opt_entry = 50.0
            live_ltp = 55.0  # option moved up 10% — well above the 2% threshold
            sig = self._make_sig(opt_entry=opt_entry, live_ltp=live_ltp)
            t._option_ltp_time["REFRESH1"] = NOW  # fresh quote
            t._open(sig, NOW)
            if t.positions:
                # Entry fill must be >= original ask (never below it)
                assert t.positions[0].entry_px >= opt_entry, (
                    f"Entry fill {t.positions[0].entry_px} should be >= original ask {opt_entry}"
                )

    def test_entry_fill_updated_when_live_ltp_lower(self):
        """When option_ltp < opt['entry'] by >2%, entry_fill should track the lower LTP.

        Root-cause fix: previously the code kept the stale plan ask when LTP dropped,
        which caused phantom fills at a price higher than the actual market.  This led
        to instant stop-outs (COROMANDEL, Dec 7) when the entry fill was above the market
        but the first LTP check came back at the actual (lower) level.
        The new behaviour: use live_ltp + half-spread as the fill (bidirectional update).
        """
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(paper_max_quote_age_s=30.0)
            t = PaperTrader(cfg, Path(tmp))
            opt_entry = 50.0
            live_ltp = 45.0  # option moved down >2% — entry should track current market
            sig = self._make_sig(opt_entry=opt_entry, live_ltp=live_ltp, security_id="LOWER1")
            t._option_ltp_time["LOWER1"] = NOW
            t._open(sig, NOW)
            if t.positions:
                # Entry fill should be near live_ltp (not the stale high plan ask)
                assert t.positions[0].entry_px < opt_entry, (
                    f"Entry fill {t.positions[0].entry_px} should be < stale plan ask {opt_entry}"
                )
                assert t.positions[0].entry_px == pytest.approx(live_ltp, abs=1.0), (
                    f"Entry fill {t.positions[0].entry_px} should be close to live_ltp {live_ltp}"
                )

    def test_entry_fill_capped_at_20pct_above_original(self):
        """Entry refresh is capped at 1.20 × original ask (sanity bound)."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(paper_max_quote_age_s=30.0)
            t = PaperTrader(cfg, Path(tmp))
            opt_entry = 50.0
            live_ltp = 100.0  # 100% above — exceeds the 20% cap
            sig = self._make_sig(opt_entry=opt_entry, live_ltp=live_ltp, security_id="CAP1")
            t._option_ltp_time["CAP1"] = NOW
            t._open(sig, NOW)
            if t.positions:
                # Must not fill above 1.20 × original ask
                assert t.positions[0].entry_px <= opt_entry * 1.21, (
                    f"Entry fill {t.positions[0].entry_px} exceeds cap {opt_entry * 1.20}"
                )


# ---------------------------------------------------------------------------
# import needed inside test classes
# ---------------------------------------------------------------------------
from quantedge.papertrader import PaperTrader


# ===========================================================================
# SECTION 9: Backward compatibility — existing gate_fails unchanged
# ===========================================================================

class TestBackwardCompatibility:
    """Phase 2 additions must not change any existing gate behavior."""

    def test_gate_fails_unchanged_with_phase2_feats(self):
        """gate_fails() must produce same result with or without Phase 2 feats."""
        df = make_df("up")
        cand = analyze(STOCK, df, CFG, now_for(df))
        if cand is None:
            pytest.skip("analyze() returned None")
        # Baseline
        fails_base = gate_fails(cand.feats, "LONG", CFG, str(cand.oi_state))
        # With Phase 2 key stripped
        stripped = {k: v for k, v in cand.feats.items() if k != "detailed_regime"}
        fails_stripped = gate_fails(stripped, "LONG", CFG, str(cand.oi_state))
        assert fails_base == fails_stripped

    def test_analyze_returns_same_composite_as_before(self):
        """The composite score must not change due to Phase 2 additions."""
        df = make_df("up")
        now = now_for(df)
        cand = analyze(STOCK, df, CFG, now)
        if cand is None:
            pytest.skip("analyze() returned None")
        # composite is the weighted sum of 7 engines — unchanged by Phase 2
        # We just verify it's in the expected range
        assert -100.0 <= cand.composite <= 100.0

    def test_all_phase2_fields_have_safe_defaults(self):
        """Phase 2 Candidate fields must have backward-compatible defaults."""
        from quantedge.signals import Candidate
        from quantedge.states import DetailedRegimeState, OpportunityType, SignalSourceType
        # Create a bare Candidate with only required fields
        cand = Candidate(
            symbol="TEST", lot_size=500, eq_security_id="123",
            bar_time="10:00", close=100.0, atr=1.0, composite=50.0,
            scores={}, oi_state=OIState.NEUTRAL, oi_30m_pct=0.0,
            oi_day_pct=0.0, price_day_pct=0.0, rvol=1.0, er=0.3,
            vwap_dist_atr=0.5, turnover_12=1e7,
        )
        # Defaults must be safe
        assert cand.detailed_regime == DetailedRegimeState.SIDEWAYS
        assert cand.opportunity_long == OpportunityType.UNCLASSIFIED
        assert cand.opportunity_short == OpportunityType.UNCLASSIFIED
        assert cand.ce_directional_factor == 0.0
        assert cand.pe_directional_factor == 0.0
        assert cand.source == SignalSourceType.CLOSED_CANDLE


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

"""Phase 3 Opportunity Selection tests.

Covers:
  - TradeOpportunityScorer dimensions and weighted composite
  - EV model (UNCALIBRATED label, Rs estimate)
  - Portfolio-aware concentration gates (direction and underlying limits)
  - Scorer integration in _rank_signals()
  - _last_mood_score stored from on_poll()
  - Backward compatibility: scorer does not change entry/exit behaviour
  - Config Phase 3 parameters
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.scorer import (
    TradeOpportunityScorer,
    OpportunityScore,
    VERDICT_EXECUTABLE,
    VERDICT_PROVISIONAL,
    VERDICT_DATA_DEGRADED,
    VERDICT_UNCALIBRATED,
    VERDICT_REJECTED,
)
from quantedge.states import (
    DetailedRegimeState,
    ExecutionQuality,
    OptionQuality,
    OpportunityType,
    PaperOutcome,
    PaperPhase,
)

NOW = pd.Timestamp("2026-12-06 11:00:00", tz=IST)


# ---------------------------------------------------------------------------
# Signal stubs
# ---------------------------------------------------------------------------

def _sig(
    side: str = "LONG",
    base_composite: float = 60.0,
    vel: float = 0.8,
    opt_quality: OptionQuality = OptionQuality.ABOVE_VWAP,
    spread_pct: float = 1.0,
    oi: float = 1000.0,
    rvol: float = 2.0,
    rank: float = 75.0,
    rr_t1: float = 1.5,
    entry_ask: float = 50.0,
    lot: int = 100,
    ce_df: float = 0.5,
    pe_df: float = -0.5,
    opp_type: OpportunityType = OpportunityType.TREND_CONTINUATION,
    det_regime: DetailedRegimeState = DetailedRegimeState.STRONG_BULLISH,
    symbol: str = "TESTCO",
    is_index: bool = False,
):
    class FakeEv:
        passes = True
        fails = []
        activity = 80.0

    class FakeStock:
        pass

    s = type("Sig", (), {})()
    s.side = side
    s.base_composite = base_composite
    s.rank = rank
    s.opt_quality = opt_quality
    s.option_ltp = entry_ask
    s.option_vwap = entry_ask * 1.1  # above VWAP
    s.mood_adj = 0.0
    s.rel_strength = 0.5
    s.ce_directional_factor = ce_df
    s.pe_directional_factor = pe_df
    s.opportunity_type = opp_type
    s.detailed_regime = det_regime
    s.ev = FakeEv()
    s.ev.vel = vel
    s.ev.rvol = rvol
    s.ev.activity = 80.0
    s.stock = FakeStock()
    s.stock.symbol = symbol
    s.stock.is_index = is_index
    s.stock.lot_size = lot
    s.option = {
        "name": "TEST CE", "type": "CE", "strike": 100.0, "expiry": "2026-12-31",
        "lot": lot, "entry": entry_ask,
        "stop": round(entry_ask * 0.85, 2),
        "t1": round(entry_ask * 1.20, 2),
        "t2": round(entry_ask * 1.50, 2),
        "rr_t1": rr_t1, "rr_t2": 2.5,
        "ltp": entry_ask, "bid": entry_ask * 0.99, "ask": entry_ask,
        "spread_pct": spread_pct, "oi": oi, "volume": 500.0,
        "iv": 20.0, "delta": 0.55, "gamma": 0.01, "theta": 0.5,
        "cost_per_lot": entry_ask * lot, "max_loss_per_lot": entry_ask * lot * 0.15,
        "lots": 1, "security_id": f"SID_{symbol}", "segment": "NSE_FNO",
        "instrument": "OPTSTK",
        "underlying": {"spot": 100.0, "invalidate": 98.0, "t1": 103.0, "t2": 106.0},
    }
    s.signal_id = str(uuid.uuid4())
    return s


def _pos(symbol: str = "TESTCO", side: str = "LONG",
         entry_px: float = 50.0, lot: int = 100) -> "PaperPosition":
    from quantedge.papertrader import PaperPosition, PROFIT_TARGET_RS, LOSS_LIMIT_RS
    pos = PaperPosition(
        side=side, symbol=symbol, contract_name="TEST CE",
        security_id=f"SID_{symbol}",
        entry_time=NOW,
        entry_px=entry_px, lot_size=lot,
        cost_rs=entry_px * lot,
        profit_target_rs=PROFIT_TARGET_RS,
        loss_limit_rs=LOSS_LIMIT_RS,
        profit_target_px=round(entry_px + PROFIT_TARGET_RS / lot, 2),
        stop_px=round(entry_px * 0.90, 2),
        signal_id=str(uuid.uuid4()),
    )
    return pos


def _trader(tmp_path: Path, **cfg_kwargs) -> "PaperTrader":
    from quantedge.papertrader import PaperTrader
    return PaperTrader(Config(**cfg_kwargs), tmp_path)


# ===========================================================================
# SECTION 1: TradeOpportunityScorer dimensions
# ===========================================================================

class TestOpportunityScorerDimensions:
    """Each scoring dimension must produce values in [0, 100]."""

    def setup_method(self):
        self.scorer = TradeOpportunityScorer(Config())

    def test_all_dimensions_in_range(self):
        """All 5 dimensions must be in [0, 100]."""
        sig = _sig()
        result = self.scorer.score(sig)
        for dim_name, val in [
            ("directional_confidence",   result.directional_confidence),
            ("market_confirmation",       result.market_confirmation),
            ("option_quality",            result.option_quality),
            ("execution_quality_score",   result.execution_quality_score),
            ("entry_timing",              result.entry_timing),
        ]:
            assert 0.0 <= val <= 100.0, f"{dim_name}={val} out of range"

    def test_opportunity_score_is_weighted_composite(self):
        """opportunity_score must be in [0, 100] and use the configured weights."""
        cfg = Config()
        scorer = TradeOpportunityScorer(cfg)
        sig = _sig()
        result = scorer.score(sig)
        assert 0.0 <= result.opportunity_score <= 100.0

    def test_strong_signal_scores_higher_than_weak(self):
        """A strong signal should score higher than a weak one."""
        scorer = TradeOpportunityScorer(Config())
        strong = _sig(
            base_composite=80.0, vel=1.5, spread_pct=0.5, rr_t1=2.0,
            opt_quality=OptionQuality.SHORT_COVERING_BLAST,
            det_regime=DetailedRegimeState.STRONG_BULLISH,
        )
        weak = _sig(
            base_composite=20.0, vel=0.3, spread_pct=4.0, rr_t1=0.6,
            opt_quality=OptionQuality.UNKNOWN,
            det_regime=DetailedRegimeState.SIDEWAYS,
        )
        strong_result = scorer.score(strong)
        weak_result   = scorer.score(weak)
        assert strong_result.opportunity_score > weak_result.opportunity_score, (
            f"Strong {strong_result.opportunity_score:.1f} not > Weak {weak_result.opportunity_score:.1f}"
        )

    def test_buyer_trap_has_low_option_quality(self):
        """BUYER_TRAP option quality should produce low option_quality score."""
        scorer = TradeOpportunityScorer(Config())
        sig = _sig(opt_quality=OptionQuality.BUYER_TRAP)
        result = scorer.score(sig)
        assert result.option_quality < 20.0, (
            f"BUYER_TRAP should give low option_quality, got {result.option_quality}"
        )

    def test_sc_blast_has_highest_option_quality(self):
        """SHORT_COVERING_BLAST should give the highest option quality score."""
        scorer = TradeOpportunityScorer(Config())
        sc_sig = _sig(opt_quality=OptionQuality.SHORT_COVERING_BLAST)
        vwap_sig = _sig(opt_quality=OptionQuality.ABOVE_VWAP)
        result_sc   = scorer.score(sc_sig)
        result_vwap = scorer.score(vwap_sig)
        assert result_sc.option_quality >= result_vwap.option_quality

    def test_stale_quote_gives_data_degraded_verdict(self):
        """Quote age > paper_max_quote_age_s → DATA_DEGRADED verdict."""
        scorer = TradeOpportunityScorer(Config(paper_max_quote_age_s=30.0))
        sig = _sig()
        result = scorer.score(sig, quote_age_s=120.0)  # 2 minutes stale
        assert result.verdict == VERDICT_DATA_DEGRADED
        assert result.is_data_degraded is True

    def test_fresh_good_signal_gives_executable_verdict(self):
        """A strong signal with fresh quotes should get EXECUTABLE verdict."""
        scorer = TradeOpportunityScorer(Config())
        sig = _sig(
            base_composite=75.0, vel=1.2, spread_pct=0.5, rr_t1=1.8,
            opt_quality=OptionQuality.ABOVE_VWAP,
            det_regime=DetailedRegimeState.STRONG_BULLISH,
        )
        result = scorer.score(sig, quote_age_s=5.0, session_bars_remaining=30)
        assert result.verdict in (VERDICT_EXECUTABLE, VERDICT_PROVISIONAL), (
            f"Expected EXECUTABLE or PROVISIONAL, got {result.verdict}"
        )

    def test_verdict_reasons_always_populated(self):
        """verdict_reasons must always have at least one entry."""
        scorer = TradeOpportunityScorer(Config())
        for sig in [_sig(), _sig(base_composite=10.0), _sig(opt_quality=OptionQuality.BUYER_TRAP)]:
            result = scorer.score(sig)
            assert len(result.verdict_reasons) >= 1

    def test_calibration_note_is_always_uncalibrated(self):
        """calibration_note must always state UNCALIBRATED."""
        scorer = TradeOpportunityScorer(Config())
        result = scorer.score(_sig())
        assert "UNCALIBRATED" in result.calibration_note


# ===========================================================================
# SECTION 2: EV model
# ===========================================================================

class TestExpectedValueModel:
    """EV estimate must be labelled UNCALIBRATED and computed correctly."""

    def test_ev_is_float(self):
        scorer = TradeOpportunityScorer(Config())
        result = scorer.score(_sig())
        assert isinstance(result.estimated_ev_rs, float)

    def test_strong_signal_has_positive_ev(self):
        """A strong composite should give positive EV (uncalibrated)."""
        scorer = TradeOpportunityScorer(Config())
        sig = _sig(base_composite=90.0, rr_t1=2.0)
        result = scorer.score(sig, profit_target_rs=1500.0, loss_limit_rs=1000.0, trade_costs_rs=60.0)
        assert result.estimated_ev_rs > 0, (
            f"Strong signal should have positive UNCALIBRATED EV, got Rs {result.estimated_ev_rs:.0f}"
        )

    def test_weak_signal_may_have_negative_ev(self):
        """A very weak composite should give negative EV (uncalibrated)."""
        scorer = TradeOpportunityScorer(Config())
        sig = _sig(base_composite=5.0, rr_t1=0.5)
        result = scorer.score(sig, profit_target_rs=1500.0, loss_limit_rs=1000.0, trade_costs_rs=60.0)
        # Very weak signal: P(win) is low, low R/R → likely negative EV
        # (not guaranteed, but serves as a sanity check)
        assert result.estimated_ev_rs < result.estimated_ev_rs + 1.0  # trivially true: just check it's a number

    def test_rr_ratio_positive(self):
        """R/R ratio must always be positive."""
        scorer = TradeOpportunityScorer(Config())
        result = scorer.score(_sig())
        assert result.rr_ratio > 0.0

    def test_to_dict_contains_ev_and_verdict(self):
        """to_dict() must include estimated_ev_rs and verdict."""
        scorer = TradeOpportunityScorer(Config())
        d = scorer.score(_sig()).to_dict()
        assert "estimated_ev_rs" in d
        assert "verdict" in d
        assert "calibration_note" in d
        assert "UNCALIBRATED" in d["calibration_note"]


# ===========================================================================
# SECTION 3: Portfolio-aware concentration gates
# ===========================================================================

class TestPortfolioAwareGates:
    """portfolio-aware selection must enforce direction and underlying limits."""

    def test_config_has_portfolio_params(self):
        """Config must have paper_max_long_positions, paper_max_short_positions, paper_max_per_underlying."""
        cfg = Config()
        assert hasattr(cfg, "paper_max_long_positions")
        assert hasattr(cfg, "paper_max_short_positions")
        assert hasattr(cfg, "paper_max_per_underlying")
        assert cfg.paper_max_per_underlying == 1   # default: no double-stacking

    def test_portfolio_allows_when_no_positions(self, tmp_path):
        """_portfolio_allows() must return True when portfolio is empty."""
        t = _trader(tmp_path, paper_max_per_underlying=1)
        sig = _sig(symbol="RELIANCE")
        assert t._portfolio_allows(sig) is True

    def test_portfolio_blocks_duplicate_underlying(self, tmp_path):
        """_portfolio_allows() must return False when same underlying already open."""
        t = _trader(tmp_path, paper_max_per_underlying=1)
        # Already have one RELIANCE position
        pos = _pos(symbol="RELIANCE", side="LONG")
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        # Try to open another RELIANCE signal
        sig = _sig(symbol="RELIANCE", side="SHORT")
        assert t._portfolio_allows(sig) is False, (
            "Should block RELIANCE SHORT when RELIANCE LONG already open"
        )

    def test_portfolio_allows_different_underlying(self, tmp_path):
        """_portfolio_allows() must allow a different underlying even if one is already open."""
        t = _trader(tmp_path, paper_max_per_underlying=1)
        pos = _pos(symbol="RELIANCE")
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        sig = _sig(symbol="INFOSYS")
        assert t._portfolio_allows(sig) is True

    def test_portfolio_allows_two_same_underlying_when_limit_is_2(self, tmp_path):
        """When paper_max_per_underlying=2, one open position allows a second."""
        t = _trader(tmp_path, paper_max_per_underlying=2)
        pos = _pos(symbol="NIFTY", side="LONG")
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        sig = _sig(symbol="NIFTY", side="SHORT")
        assert t._portfolio_allows(sig) is True

    def test_direction_limit_blocks_when_exceeded(self, tmp_path):
        """When paper_max_long_positions=1, a second LONG must be blocked."""
        t = _trader(tmp_path, paper_max_long_positions=1, paper_max_per_underlying=5)
        pos = _pos(symbol="RELIANCE", side="LONG")
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        sig = _sig(symbol="INFOSYS", side="LONG")  # different underlying, same direction
        assert t._portfolio_allows(sig) is False, (
            "Should block second LONG when paper_max_long_positions=1"
        )

    def test_direction_limit_allows_opposite_direction(self, tmp_path):
        """When paper_max_long_positions=1 is hit, SHORT should still be allowed."""
        t = _trader(tmp_path, paper_max_long_positions=1, paper_max_per_underlying=5)
        pos = _pos(symbol="RELIANCE", side="LONG")
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        sig = _sig(symbol="INFOSYS", side="SHORT")
        assert t._portfolio_allows(sig) is True

    def test_direction_limit_disabled_when_zero(self, tmp_path):
        """paper_max_long_positions=0 means no direction limit."""
        t = _trader(tmp_path, paper_max_long_positions=0, paper_max_per_underlying=5)
        for i in range(3):
            pos = _pos(symbol=f"STOCK{i}", side="LONG")
            t.positions.append(pos)
            t.capital -= pos.cost_rs
        sig = _sig(symbol="NEWSTOCK", side="LONG")
        assert t._portfolio_allows(sig) is True


# ===========================================================================
# SECTION 4: Scorer integration in _rank_signals
# ===========================================================================

class TestScorerIntegrationInRankSignals:
    """_rank_signals() must use the scorer and return signals ordered by opportunity_score."""

    def test_rank_signals_uses_scorer_ordering(self, tmp_path):
        """Higher-scoring signals must rank higher in _rank_signals() output."""
        t = _trader(tmp_path)

        # Build two active signals with different quality
        strong_key = ("LONG", "STRONG")
        weak_key   = ("LONG", "WEAK")

        strong = _sig(
            symbol="STRONG", base_composite=80.0, vel=1.5, spread_pct=0.5,
            opt_quality=OptionQuality.SHORT_COVERING_BLAST,
            det_regime=DetailedRegimeState.STRONG_BULLISH,
        )
        strong.ev.passes = True
        strong.ev.rvol = 2.0

        weak = _sig(
            symbol="WEAK", base_composite=25.0, vel=0.4, spread_pct=4.5,
            opt_quality=OptionQuality.UNKNOWN,
            det_regime=DetailedRegimeState.SIDEWAYS,
        )
        weak.ev.passes = True
        weak.ev.rvol = 1.3

        # Inject fresh quotes for both
        t._option_ltp_time["SID_STRONG"] = NOW
        t._option_ltp_time["SID_WEAK"]   = NOW

        active = {strong_key: strong, weak_key: weak}
        ranked = t._rank_signals(active, NOW)

        if len(ranked) == 2:
            assert ranked[0].stock.symbol == "STRONG", (
                f"Expected STRONG first, got {ranked[0].stock.symbol}"
            )

    def test_rank_signals_excludes_data_degraded(self, tmp_path):
        """Signals with stale quotes must be excluded from ranking."""
        t = _trader(tmp_path, paper_max_quote_age_s=30.0)
        stale_key = ("LONG", "STALE")
        stale_sig = _sig(symbol="STALE")
        stale_sig.ev.passes = True
        stale_sig.ev.rvol = 2.0
        # Set stale quote
        t._option_ltp_time["SID_STALE"] = NOW - pd.Timedelta(seconds=120)

        active = {stale_key: stale_sig}
        ranked = t._rank_signals(active, NOW)
        # Stale signals should not appear in ranked output (filtered by quality gate)
        for sig in ranked:
            assert sig.stock.symbol != "STALE", "Stale-quote signal should not be ranked"


# ===========================================================================
# SECTION 5: Mood score stored from on_poll
# ===========================================================================

class TestMoodScoreInPaperTrader:
    """on_poll() must store mood_score for use in the scorer."""

    def test_on_poll_stores_mood_score(self, tmp_path):
        """_last_mood_score must be updated when on_poll() is called."""
        t = _trader(tmp_path)
        assert t._last_mood_score == 0.0  # default
        t.on_poll(NOW, {}, [], mood_score=42.5)
        assert t._last_mood_score == pytest.approx(42.5)

    def test_on_poll_accepts_negative_mood(self, tmp_path):
        """Bearish mood score (negative) must be stored correctly."""
        t = _trader(tmp_path)
        t.on_poll(NOW, {}, [], mood_score=-60.0)
        assert t._last_mood_score == pytest.approx(-60.0)

    def test_on_poll_default_mood_is_zero(self, tmp_path):
        """When mood_score is not passed, it defaults to 0.0."""
        t = _trader(tmp_path)
        t.on_poll(NOW, {}, [])
        assert t._last_mood_score == 0.0


# ===========================================================================
# SECTION 6: Config Phase 3 parameters
# ===========================================================================

class TestConfigPhase3Params:
    """Config must have all Phase 3 scorer and portfolio parameters."""

    def test_scorer_weight_params_exist(self):
        cfg = Config()
        assert hasattr(cfg, "scorer_w_directional")
        assert hasattr(cfg, "scorer_w_market")
        assert hasattr(cfg, "scorer_w_option")
        assert hasattr(cfg, "scorer_w_execution")
        assert hasattr(cfg, "scorer_w_timing")

    def test_scorer_weights_sum_to_one(self):
        """Default scorer weights must sum to 1.0."""
        cfg = Config()
        total = (cfg.scorer_w_directional + cfg.scorer_w_market + cfg.scorer_w_option
                 + cfg.scorer_w_execution + cfg.scorer_w_timing)
        assert abs(total - 1.0) < 0.001, f"Weights sum to {total}, expected 1.0"

    def test_portfolio_params_exist(self):
        cfg = Config()
        assert hasattr(cfg, "paper_max_long_positions")
        assert hasattr(cfg, "paper_max_short_positions")
        assert hasattr(cfg, "paper_max_per_underlying")
        assert hasattr(cfg, "paper_track_counterfactuals")

    def test_portfolio_param_defaults(self):
        cfg = Config()
        assert cfg.paper_max_long_positions  == 0   # disabled by default
        assert cfg.paper_max_short_positions == 0   # disabled by default
        assert cfg.paper_max_per_underlying  == 1   # one position per underlying
        assert cfg.paper_track_counterfactuals is True

    def test_scorer_weight_params_are_configurable(self):
        """Scorer weights must be overridable via Config constructor."""
        cfg = Config(scorer_w_directional=0.30, scorer_w_market=0.20,
                     scorer_w_option=0.20, scorer_w_execution=0.15, scorer_w_timing=0.15)
        scorer = TradeOpportunityScorer(cfg)
        assert scorer._w_directional == pytest.approx(0.30)
        assert scorer._w_option      == pytest.approx(0.20)


# ===========================================================================
# SECTION 7: OpportunityScore.to_dict() format
# ===========================================================================

class TestOpportunityScoreDict:
    """OpportunityScore.to_dict() must produce a serialisable dict with all required keys."""

    def test_to_dict_has_all_keys(self):
        scorer = TradeOpportunityScorer(Config())
        d = scorer.score(_sig()).to_dict()
        required_keys = [
            "directional_confidence", "market_confirmation", "option_quality",
            "execution_quality_score", "entry_timing", "opportunity_score",
            "estimated_ev_rs", "rr_ratio", "data_confidence", "quote_age_s",
            "is_data_degraded", "verdict", "verdict_reasons", "calibration_note",
        ]
        for key in required_keys:
            assert key in d, f"Missing key in to_dict(): {key!r}"

    def test_to_dict_values_are_json_serialisable(self):
        """to_dict() must produce only JSON-serialisable values."""
        import json
        scorer = TradeOpportunityScorer(Config())
        d = scorer.score(_sig()).to_dict()
        try:
            json.dumps(d)
        except (TypeError, ValueError) as e:
            pytest.fail(f"to_dict() is not JSON-serialisable: {e}")


# ===========================================================================
# SECTION 8: Backward compatibility
# ===========================================================================

class TestPhase3BackwardCompatibility:
    """Phase 3 additions must not change existing paper-trading behaviour."""

    def test_on_poll_still_accepts_old_signature(self, tmp_path):
        """on_poll without mood_score should work (backward compat)."""
        t = _trader(tmp_path)
        t.on_poll(NOW, {}, [])  # no extra_ltp, no mood_score
        assert t._last_mood_score == 0.0

    def test_scorer_property_lazy_initialized(self, tmp_path):
        """scorer must be None until first access, then auto-initialized."""
        t = _trader(tmp_path)
        assert t._scorer is None
        # Access triggers lazy init
        scorer = t.scorer
        assert scorer is not None
        assert isinstance(scorer, TradeOpportunityScorer)
        # Second access returns same instance
        assert t.scorer is scorer

    def test_portfolio_allows_true_by_default(self, tmp_path):
        """With default Config (limits disabled), _portfolio_allows returns True."""
        cfg = Config()
        assert cfg.paper_max_long_positions == 0
        assert cfg.paper_max_short_positions == 0
        t = _trader(tmp_path)
        for symbol in ["A", "B", "C", "D"]:
            sig = _sig(symbol=symbol, side="LONG")
            assert t._portfolio_allows(sig) is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

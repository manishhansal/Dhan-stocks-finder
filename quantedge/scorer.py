"""TradeOpportunityScorer — structured quality assessment for live paper-trade candidates.

Phase 3 Signal Intelligence.

IMPORTANT DISCLAIMER
--------------------
No probability estimates in this module are calibrated against historical outcomes.
All "probability" and "expected value" figures are uncalibrated heuristics derived
from the signal composite score. They are labelled UNCALIBRATED.

A score of 70 does NOT mean 70% probability of winning.
Only chronological out-of-sample validation with ≥200 paper trades per category
can establish a calibrated probability estimate.

Usage
-----
    scorer = TradeOpportunityScorer(cfg)
    result = scorer.score(sig, paper_state)

Output dimensions
-----------------
  directional_confidence  : underlying directional edge              (0-100)
  market_confirmation     : market regime + mood compatibility       (0-100)
  option_quality          : option demand, spread, OI, VWAP         (0-100)
  execution_quality_score : quote freshness, spread, entry fill      (0-100)
  entry_timing            : timing, R/R, extension from key levels   (0-100)
  opportunity_score       : weighted composite (initial weights only) (0-100)
  estimated_ev_rs         : UNCALIBRATED expected value in Rs        (float)
  data_confidence         : data quality assessment                   (0-100)
  verdict                 : EXECUTABLE / PROVISIONAL / UNCALIBRATED / DATA_DEGRADED / REJECTED

Initial research weights (configurable, must be validated via walk-forward):
  Underlying directional edge : 25%
  Market confirmation         : 20%
  Option demand and quality   : 25%
  Execution quality           : 15%
  Entry timing and R/R        : 15%
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import pandas as pd

from .config import Config
from .states import DetailedRegimeState, OptionQuality, OpportunityType


# ---------------------------------------------------------------------------
# Score verdict labels
# ---------------------------------------------------------------------------

VERDICT_EXECUTABLE        = "EXECUTABLE"        # all gates pass, EV positive
VERDICT_PROVISIONAL       = "PROVISIONAL"       # passes most gates, minor caveats
VERDICT_UNCALIBRATED      = "UNCALIBRATED"      # score computed but EV unverified
VERDICT_DATA_DEGRADED     = "DATA_DEGRADED"     # stale quote or missing data
VERDICT_REJECTED          = "REJECTED"          # fails one or more hard gates


# ---------------------------------------------------------------------------
# Opportunity score result
# ---------------------------------------------------------------------------

@dataclass
class OpportunityScore:
    """Structured quality result for a single trade candidate.

    All probability and EV figures are labelled UNCALIBRATED until a minimum
    of 200 out-of-sample paper trades per category provide calibration evidence.
    """
    # Individual dimension scores (0-100)
    directional_confidence:  float = 0.0
    market_confirmation:     float = 0.0
    option_quality:          float = 0.0
    execution_quality_score: float = 0.0
    entry_timing:            float = 0.0

    # Weighted composite (0-100)
    opportunity_score: float = 0.0

    # EV estimate — UNCALIBRATED
    estimated_ev_rs:   float = 0.0   # Rs; positive = favourable (not a guarantee)
    rr_ratio:          float = 0.0   # T1_distance / stop_distance on the option

    # Data quality
    data_confidence:   float = 100.0
    quote_age_s:       float = 0.0
    is_data_degraded:  bool  = False

    # Verdict
    verdict:           str   = VERDICT_UNCALIBRATED
    verdict_reasons:   list[str] = field(default_factory=list)

    # Calibration metadata
    calibration_note:  str   = "UNCALIBRATED — no historical validation yet"

    def to_dict(self) -> dict:
        return {
            "directional_confidence" : round(self.directional_confidence, 1),
            "market_confirmation"    : round(self.market_confirmation, 1),
            "option_quality"         : round(self.option_quality, 1),
            "execution_quality_score": round(self.execution_quality_score, 1),
            "entry_timing"           : round(self.entry_timing, 1),
            "opportunity_score"      : round(self.opportunity_score, 1),
            "estimated_ev_rs"        : round(self.estimated_ev_rs, 1),
            "rr_ratio"               : round(self.rr_ratio, 2),
            "data_confidence"        : round(self.data_confidence, 1),
            "quote_age_s"            : round(self.quote_age_s, 1),
            "is_data_degraded"       : self.is_data_degraded,
            "verdict"                : self.verdict,
            "verdict_reasons"        : self.verdict_reasons,
            "calibration_note"       : self.calibration_note,
        }


# ---------------------------------------------------------------------------
# Scorer
# ---------------------------------------------------------------------------

class TradeOpportunityScorer:
    """Score live signal candidates for paper-trade entry quality.

    Initial research weights (all configurable via Config, must be validated):
      Underlying directional edge : 25%  (cfg.scorer_w_directional)
      Market confirmation         : 20%  (cfg.scorer_w_market)
      Option demand and quality   : 25%  (cfg.scorer_w_option)
      Execution quality           : 15%  (cfg.scorer_w_execution)
      Entry timing and R/R        : 15%  (cfg.scorer_w_timing)

    These weights are INITIAL RESEARCH VALUES. They must be validated through
    walk-forward testing before being relied upon for trading decisions.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        # Initial weights — read from Config if present, else hard-coded research defaults
        self._w_directional = getattr(cfg, "scorer_w_directional", 0.25)
        self._w_market      = getattr(cfg, "scorer_w_market",      0.20)
        self._w_option      = getattr(cfg, "scorer_w_option",      0.25)
        self._w_execution   = getattr(cfg, "scorer_w_execution",   0.15)
        self._w_timing      = getattr(cfg, "scorer_w_timing",      0.15)

    # ── Dimension 1: Underlying directional edge ──────────────────────────────

    def _score_directional(self, sig) -> float:
        """Score the underlying's directional conviction.

        Inputs: composite, velocity (ATR), ER, engine alignment, CE/PE factor.
        """
        ev = sig.ev
        base = sig.base_composite  # 5m candle composite (±100)
        s = 1.0 if sig.side == "LONG" else -1.0

        # 1. Composite alignment (0-50)
        comp_score = max(0.0, min(50.0, s * base * 0.5))

        # 2. Live velocity (0-25)
        vel_score = max(0.0, min(25.0, ev.vel / self.cfg.live_full_vel_atr * 25))

        # 3. CE/PE directional factor bonus/penalty (-10..+10)
        dir_factor = getattr(sig, "ce_directional_factor", 0.0) if sig.side == "LONG" \
                     else getattr(sig, "pe_directional_factor", 0.0)
        factor_score = dir_factor * 10.0

        # 4. 15m trend alignment bonus (0 or 10)
        # ctx.base.feats has the ZLEMA slope; use it as a rough alignment check
        trend_bonus = 0.0
        # 15m trend alignment bonus: use live velocity as the best available proxy
        # (the engine reference is unavailable at scoring time).
        if ev.vel > 0 and s > 0:
            trend_bonus = 10.0
        elif ev.vel < 0 and s < 0:
            trend_bonus = 10.0

        return max(0.0, min(100.0, comp_score + vel_score + factor_score + trend_bonus))

    # ── Dimension 2: Market confirmation ─────────────────────────────────────

    def _score_market(self, sig, mood_score: float = 0.0) -> float:
        """Score market-regime compatibility.

        Inputs: detailed_regime, mood alignment, market session phase.
        """
        s = 1.0 if sig.side == "LONG" else -1.0
        det_regime = getattr(sig, "detailed_regime", None)

        # 1. Detailed regime compatibility (0-50)
        regime_score_map = {
            DetailedRegimeState.STRONG_BULLISH:  50.0 if s > 0 else 10.0,
            DetailedRegimeState.STRONG_BEARISH:  50.0 if s < 0 else 10.0,
            DetailedRegimeState.WEAK_BULLISH:    35.0 if s > 0 else 20.0,
            DetailedRegimeState.WEAK_BEARISH:    35.0 if s < 0 else 20.0,
            DetailedRegimeState.EXPANSION:       40.0,   # both directions work in expansion
            DetailedRegimeState.SIDEWAYS:        15.0,
            DetailedRegimeState.COMPRESSION:      5.0,  # blocked by regime gate normally
            DetailedRegimeState.OPENING_RANGE:   30.0,  # early session, some uncertainty
            DetailedRegimeState.FAILED_BREAKOUT: 25.0,  # reversal setup, moderate confidence
            DetailedRegimeState.HIGH_VOLATILITY: 10.0,  # unreliable
        }
        regime_score = regime_score_map.get(det_regime, 25.0) if det_regime else 25.0

        # 2. Mood alignment (0-30)
        mood_abs = abs(mood_score)
        if mood_abs < self.cfg.mood_neutral_band:
            mood_sc = 20.0   # neutral mood: neither bonus nor penalty
        elif s * mood_score > 0:
            mood_sc = 20.0 + min(10.0, mood_abs / 100 * 10)   # aligned: bonus up to 10
        else:
            mood_sc = max(0.0, 20.0 - mood_abs / 100 * 20)    # counter: penalty

        # 3. Activity + RVOL (0-20)
        activity_sc = min(20.0, ev_act * 0.2) if (ev_act := sig.ev.activity) else 0.0

        return max(0.0, min(100.0, regime_score + mood_sc + activity_sc))

    # ── Dimension 3: Option demand and quality ────────────────────────────────

    def _score_option_quality(self, sig, quote_age_s: float = float("inf")) -> float:
        """Score the option contract's quality.

        Inputs: opt_quality (VWAP position), spread, OI, volume, CE/PE OI state.
        """
        opt = sig.option or {}

        # 1. Option VWAP quality (0-40)
        oq = sig.opt_quality
        vwap_score_map = {
            OptionQuality.SHORT_COVERING_BLAST: 40.0,
            OptionQuality.ABOVE_VWAP:           30.0,
            OptionQuality.UNKNOWN:              15.0,   # early session, benefit of doubt
            OptionQuality.BUYER_TRAP:            0.0,   # hard block elsewhere
        }
        vwap_sc = vwap_score_map.get(oq, 15.0)

        # 2. Spread quality (0-25): tighter = better
        spread = opt.get("spread_pct", 999)
        if spread <= 0.5:
            spread_sc = 25.0
        elif spread <= 1.0:
            spread_sc = 20.0
        elif spread <= 2.0:
            spread_sc = 15.0
        elif spread <= 3.0:
            spread_sc = 8.0
        else:
            spread_sc = 0.0

        # 3. OI coverage (0-20)
        oi = opt.get("oi", 0)
        lot = opt.get("lot", 1)
        min_oi = self.cfg.opt_min_oi_lots * lot
        if oi >= min_oi * 5:
            oi_sc = 20.0
        elif oi >= min_oi * 2:
            oi_sc = 15.0
        elif oi >= min_oi:
            oi_sc = 10.0
        else:
            oi_sc = 0.0

        # 4. Quote freshness (0-15)
        if quote_age_s == float("inf"):
            fresh_sc = 10.0  # LTP_ONLY: some uncertainty
        elif quote_age_s <= 5.0:
            fresh_sc = 15.0
        elif quote_age_s <= 15.0:
            fresh_sc = 12.0
        elif quote_age_s <= 30.0:
            fresh_sc = 8.0
        else:
            fresh_sc = 0.0  # stale — entry blocked elsewhere

        total = max(0.0, min(100.0, vwap_sc + spread_sc + oi_sc + fresh_sc))

        # Apply heavy penalty for BUYER_TRAP: institutional selling evident.
        # This signals must still produce a score (for logging/audit purposes)
        # but should rank very low relative to other options.
        if oq == OptionQuality.BUYER_TRAP:
            total = total * 0.25   # 75% penalty

        return total

    # ── Dimension 4: Execution quality ───────────────────────────────────────

    def _score_execution(self, sig, quote_age_s: float = float("inf")) -> float:
        """Score execution quality: quote freshness, spread vs stop, liquidity."""
        opt = sig.option or {}
        entry = opt.get("entry", 0.0)
        stop  = opt.get("stop", entry * 0.85)
        spread_pct = opt.get("spread_pct", 999)
        lot   = opt.get("lot", 1)

        if entry <= 0:
            return 0.0

        stop_dist = entry - stop
        spread_rs = (spread_pct / 100.0) * entry

        # 1. Quote age (0-40)
        if quote_age_s <= 5.0:
            age_sc = 40.0
        elif quote_age_s <= 15.0:
            age_sc = 30.0
        elif quote_age_s <= 30.0:
            age_sc = 20.0
        elif quote_age_s == float("inf"):
            age_sc = 15.0
        else:
            age_sc = 0.0

        # 2. Stop vs spread ratio (0-30): stop should be much wider than spread
        if stop_dist > 0 and spread_rs > 0:
            ratio = stop_dist / spread_rs
            if ratio >= 5.0:
                ratio_sc = 30.0
            elif ratio >= 3.0:
                ratio_sc = 22.0
            elif ratio >= 2.0:
                ratio_sc = 15.0
            elif ratio >= 1.5:
                ratio_sc = 8.0
            else:
                ratio_sc = 0.0
        else:
            ratio_sc = 15.0  # unknown spread; assume acceptable

        # 3. Volume at time of entry (0-30)
        vol = opt.get("volume", 0)
        min_vol = self.cfg.opt_min_vol_lots * lot
        if vol >= min_vol * 10:
            vol_sc = 30.0
        elif vol >= min_vol * 3:
            vol_sc = 22.0
        elif vol >= min_vol:
            vol_sc = 15.0
        else:
            vol_sc = 0.0

        return max(0.0, min(100.0, age_sc + ratio_sc + vol_sc))

    # ── Dimension 5: Entry timing and R/R ────────────────────────────────────

    def _score_entry_timing(self, sig, session_bars_remaining: int = 24) -> float:
        """Score entry timing: remaining session, R/R, extension from key levels.

        Inputs: RR ratio from option plan, session time remaining, VWAP extension.
        """
        opt = sig.option or {}
        rr1 = opt.get("rr_t1", 0.0)
        entry = opt.get("entry", 0.0)
        stop  = opt.get("stop", entry * 0.85)
        t1    = opt.get("t1", entry)

        # 1. R/R quality (0-40)
        if rr1 >= 2.0:
            rr_sc = 40.0
        elif rr1 >= 1.5:
            rr_sc = 30.0
        elif rr1 >= 1.0:
            rr_sc = 20.0
        elif rr1 >= 0.8:
            rr_sc = 10.0
        else:
            rr_sc = 0.0

        # 2. Session time remaining (0-30): enough time for the trade to mature
        time_stop_bars = self.cfg.opt_time_stop_bars   # e.g. 24 bars = 2 hours
        if session_bars_remaining >= time_stop_bars * 1.5:
            time_sc = 30.0
        elif session_bars_remaining >= time_stop_bars:
            time_sc = 22.0
        elif session_bars_remaining >= time_stop_bars * 0.5:
            time_sc = 12.0
        else:
            time_sc = 0.0

        # 3. Opportunity type bonus (0-30)
        opp = getattr(sig, "opportunity_type", OpportunityType.UNCLASSIFIED)
        opp_score_map = {
            OpportunityType.LIQUIDITY_SWEEP_REVERSAL : 30.0,  # highest conviction
            OpportunityType.OPENING_RANGE_BREAKOUT   : 25.0,
            OpportunityType.VWAP_RECLAIM             : 25.0,
            OpportunityType.MOMENTUM_ACCELERATION    : 22.0,
            OpportunityType.TREND_CONTINUATION       : 20.0,
            OpportunityType.VOLATILITY_EXPANSION     : 20.0,
            OpportunityType.PULLBACK_CONTINUATION    : 18.0,
            OpportunityType.VWAP_REJECTION           : 18.0,
            OpportunityType.FAILED_BREAKOUT_REVERSAL : 15.0,
            OpportunityType.UNCLASSIFIED             : 10.0,
        }
        opp_sc = opp_score_map.get(opp, 10.0)

        return max(0.0, min(100.0, rr_sc + time_sc + opp_sc))

    # ── EV estimate (UNCALIBRATED) ────────────────────────────────────────────

    def _estimate_ev_rs(
        self,
        sig,
        profit_target_rs: float,
        loss_limit_rs: float,
        trade_costs_rs: float,
    ) -> tuple[float, float]:
        """Estimate expected value in Rs — UNCALIBRATED.

        Uses composite score as an uncalibrated proxy for P(win).
        Never present this to the user as a true probability.

        Returns: (ev_rs, rr_ratio)
        """
        s = 1.0 if sig.side == "LONG" else -1.0
        composite = sig.base_composite if sig.base_composite != 0 else sig.rank

        # Uncalibrated P(win) proxy: map composite (0..100 range) to 0.4..0.75
        # This is a heuristic only. No historical evidence supports these exact values.
        raw_score = max(0.0, min(100.0, s * composite))
        p_win_uncal = 0.40 + (raw_score / 100.0) * 0.35   # 0.40 at 0, 0.75 at 100

        avg_win  =  profit_target_rs - trade_costs_rs
        avg_loss = -(loss_limit_rs   + trade_costs_rs)
        ev = p_win_uncal * avg_win + (1 - p_win_uncal) * avg_loss

        opt = sig.option or {}
        entry = opt.get("entry", 1.0)
        stop  = opt.get("stop", entry * 0.85)
        t1    = opt.get("t1", entry)
        lot   = opt.get("lot", 1)
        stop_dist = max(0.01, (entry - stop) * lot)
        t1_dist   = max(0.01, (t1 - entry) * lot)
        rr = t1_dist / stop_dist

        return ev, rr

    # ── Main scoring interface ─────────────────────────────────────────────────

    def score(
        self,
        sig,
        *,
        mood_score: float = 0.0,
        quote_age_s: float = float("inf"),
        session_bars_remaining: int = 24,
        profit_target_rs: float | None = None,
        loss_limit_rs: float | None = None,
        trade_costs_rs: float = 60.0,
    ) -> OpportunityScore:
        """Compute a structured quality score for a live signal candidate.

        Parameters
        ----------
        sig                   : LiveSignal with .ev, .option, .opt_quality, etc.
        mood_score            : market mood score (-100..+100)
        quote_age_s           : age of the option LTP quote in seconds
        session_bars_remaining: estimated 5m bars remaining in the session
        profit_target_rs      : Rs profit target (from PaperTrader; default cfg)
        loss_limit_rs         : Rs stop loss budget (from PaperTrader; default cfg)
        trade_costs_rs        : estimated round-trip transaction costs in Rs

        Returns
        -------
        OpportunityScore with verdict and all dimension scores.
        """
        cfg = self.cfg
        pt_rs = profit_target_rs or 1_500.0
        sl_rs = loss_limit_rs    or cfg.paper_max_loss_per_trade_rs

        # Compute dimensions
        d1 = self._score_directional(sig)
        d2 = self._score_market(sig, mood_score)
        d3 = self._score_option_quality(sig, quote_age_s)
        d4 = self._score_execution(sig, quote_age_s)
        d5 = self._score_entry_timing(sig, session_bars_remaining)

        # Weighted composite
        opportunity_score = (
            self._w_directional  * d1
            + self._w_market     * d2
            + self._w_option     * d3
            + self._w_execution  * d4
            + self._w_timing     * d5
        )

        ev_rs, rr = self._estimate_ev_rs(sig, pt_rs, sl_rs, trade_costs_rs)

        # Data confidence
        # NOTE: float("inf") must be checked FIRST — inf > any finite number is True,
        # so placing the stale check first makes the inf branch unreachable (a silent bug
        # that marks every no-timestamp signal as DATA_DEGRADED and blocks all entries).
        data_conf = 100.0
        is_degraded = False
        if quote_age_s == float("inf"):
            data_conf = 60.0  # LTP_ONLY — no timestamp yet; uncertain but not stale
        elif quote_age_s > cfg.paper_max_quote_age_s:
            data_conf = 20.0
            is_degraded = True
        elif quote_age_s > cfg.paper_max_quote_age_s * 0.5:
            data_conf = 70.0

        # Verdict
        reasons: list[str] = []
        if is_degraded:
            verdict = VERDICT_DATA_DEGRADED
            reasons.append(f"quote age {quote_age_s:.0f}s exceeds limit {cfg.paper_max_quote_age_s:.0f}s")
        elif ev_rs < 0:
            verdict = VERDICT_PROVISIONAL
            reasons.append(f"UNCALIBRATED EV estimate Rs {ev_rs:+.0f} (may not reflect true expectancy)")
        elif opportunity_score >= 60.0 and d3 >= 25.0 and not is_degraded:
            verdict = VERDICT_EXECUTABLE
            reasons.append(f"score {opportunity_score:.0f} ≥ 60, option quality {d3:.0f} ≥ 25")
        elif opportunity_score >= 45.0:
            verdict = VERDICT_PROVISIONAL
            reasons.append(f"score {opportunity_score:.0f} acceptable but below EXECUTABLE threshold")
        else:
            verdict = VERDICT_UNCALIBRATED
            reasons.append(f"score {opportunity_score:.0f} below minimum quality threshold")

        return OpportunityScore(
            directional_confidence  = round(d1, 1),
            market_confirmation     = round(d2, 1),
            option_quality          = round(d3, 1),
            execution_quality_score = round(d4, 1),
            entry_timing            = round(d5, 1),
            opportunity_score       = round(opportunity_score, 1),
            estimated_ev_rs         = round(ev_rs, 1),
            rr_ratio                = round(rr, 2),
            data_confidence         = round(data_conf, 1),
            quote_age_s             = round(quote_age_s if quote_age_s != float("inf") else -1.0, 1),
            is_data_degraded        = is_degraded,
            verdict                 = verdict,
            verdict_reasons         = reasons,
            calibration_note        = "UNCALIBRATED — no historical validation yet",
        )

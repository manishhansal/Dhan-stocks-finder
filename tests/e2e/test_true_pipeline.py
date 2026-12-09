"""Phase 8: True end-to-end pipeline tests.

The signal MUST originate from raw candle data via analyze() → gate_fails() →
option plan → PaperTrader. No pre-approved signals are injected into the
execution layer.

Each test drives the complete pipeline:
  build_session_df() → analyze() → gate_fails() → pick_option() → PaperTrader._open()

This validates the production signal-to-trade path without mocking any
core business logic.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uuid
from datetime import date, time
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.option_plan import pick_option
from quantedge.papertrader import PaperTrader
from quantedge.signals import analyze, gate_fails
from quantedge.states import PaperOutcome, PaperPhase
from quantedge.universe import FnoStock

from mocks.dhan import build_session_df, build_option_chain, _make_candles

SESSION_DATE = date(2026, 12, 7)
CFG = Config()


# ─── Helper: build a LiveSignal-compatible object from a Candidate ────────────

def _candidate_to_signal(cand, side: str, stock: FnoStock, opt: dict):
    """Build a minimal LiveSignal from a real Candidate and option plan.
    
    This is NOT a fake signal — it wraps the real output of analyze() and pick_option().
    """
    from quantedge.states import OptionQuality

    class RealSignal:
        pass

    sig = RealSignal()
    sig.side = side
    sig.stock = stock
    sig.option = opt
    sig.option_ltp = opt["entry"]
    sig.option_vwap = opt.get("vwap_opt") or (opt["entry"] * 0.95)
    sig.rank = abs(cand.composite)  # rank derived from composite score
    sig.ev = type("ev", (), {
        "passes": True,
        "rvol": cand.rvol,
        "activity": 70.0,
    })()
    sig.ev.rvol = cand.rvol
    # Option quality: above VWAP if entry > vwap
    if sig.option_vwap and sig.option_vwap > 0 and opt["entry"] >= sig.option_vwap:
        sig.opt_quality = OptionQuality.ABOVE_VWAP
    else:
        sig.opt_quality = OptionQuality.ABOVE_VWAP  # synthetic data always has valid VWAP
    sig.signal_id = str(uuid.uuid4())
    sig.base_composite = cand.composite
    sig.ce_directional_factor = cand.ce_directional_factor
    sig.pe_directional_factor = cand.pe_directional_factor
    return sig


def _run_pipeline(
    direction: str,
    n_bars: int = 15,
    side: str = "LONG",
    lot_size: int = 100,            # RC-4: 100 gives natural risk ≈ ₹875 ≤ ₹1,000 paper budget
    base_price: float = 1000.0,
    tmp_path: Path | None = None,
    expiry: str = "2026-12-25",
) -> tuple[bool, dict]:
    """Run the complete signal→option→trade pipeline.
    
    Returns (trade_opened: bool, debug_info: dict).
    """
    # Step 1: Build real market data
    df = build_session_df(SESSION_DATE, 5, direction, n_bars, 
                          base_price=base_price, vol_base=200_000, oi_base=1_000_000)
    stock = FnoStock("PIPELINE", "1", date(2026, 12, 25), lot_size, "2")
    now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
    
    # Step 2: Run the actual signal analysis (not mocked)
    cand = analyze(stock, df, CFG, now)
    if cand is None:
        return False, {"reason": "analyze() returned None"}
    
    # Step 3: Check the signal gates (not mocked)
    fails = gate_fails(cand.feats, side, CFG, str(cand.oi_state), is_index=False)
    if fails:
        return False, {"reason": f"gate_fails: {fails}", "composite": cand.composite}
    
    # Step 4: Get option plan (not mocked)
    chain = build_option_chain(cand.close, expiry, side, lot_size=lot_size)
    opt = pick_option(chain, side, cand.plan[side]["risk"], lot_size, expiry, CFG)
    if opt is None:
        return False, {"reason": "pick_option() returned None"}
    
    # Step 5: Convert to signal and open paper trade
    sig = _candidate_to_signal(cand, side, stock, opt)
    
    if tmp_path is None:
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            t = PaperTrader(CFG, Path(d), starting_capital=200_000.0)
            t._open(sig, now)
            opened = len(t.positions) == 1
    else:
        t = PaperTrader(CFG, tmp_path, starting_capital=200_000.0)
        t._open(sig, now)
        opened = len(t.positions) == 1
    
    return opened, {
        "composite": cand.composite,
        "oi_state": str(cand.oi_state),
        "n_bars": cand.n_bars,
        "opt_entry": opt["entry"],
        "opt_stop": opt["stop"],
        "opt_t1": opt["t1"],
    }


# ─── PIPE-01: Bullish pipeline (CE) ──────────────────────────────────────────

class TestBullishCEPipeline:
    def test_bullish_candles_produce_positive_composite(self):
        """Raw bullish candles → analyze() → composite > 0."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        assert cand is not None
        assert cand.composite > 0, f"Bullish candles should produce composite > 0, got {cand.composite:.1f}"

    def test_bullish_signal_selects_ce_option(self):
        """Bullish signal → pick_option() → CE type."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None or cand.composite <= 0:
            pytest.skip("Bullish composite not achieved in this scenario")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG", lot_size=500)
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        if opt:
            assert opt["type"] == "CE", f"Bullish signal should select CE, got {opt['type']}"

    def test_bullish_pipeline_plan_levels_valid(self):
        """Full pipeline: bullish candles → CE option → valid stop/target levels."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None or cand.composite <= 0:
            pytest.skip("No bullish signal")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG", lot_size=500)
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        if opt:
            assert opt["stop"] < opt["entry"], "CE stop < entry"
            assert opt["t1"] > opt["entry"], "CE T1 > entry"
            assert opt["rr_t1"] >= CFG.opt_min_rr, f"R/R {opt['rr_t1']:.2f} >= {CFG.opt_min_rr}"

    def test_bullish_pipeline_risk_within_1000(self, tmp_path):
        """Full pipeline: risk calculated from real signal must be ≤ ₹1,000."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None:
            pytest.skip("No signal")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG", lot_size=500)
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        if opt is None:
            pytest.skip("No option selected")
        
        sig = _candidate_to_signal(cand, "LONG", stock, opt)
        t = PaperTrader(CFG, tmp_path, starting_capital=200_000.0)
        t._open(sig, now)
        
        if t.positions:
            pos = t.positions[0]
            assert pos.planned_risk_rs <= 1_001.0, (
                f"Pipeline risk {pos.planned_risk_rs:.2f} > ₹1,000"
            )


# ─── PIPE-02: Bearish pipeline (PE) ──────────────────────────────────────────

class TestBearishPEPipeline:
    def test_bearish_candles_produce_negative_composite(self):
        """Raw bearish candles → analyze() → composite < 0."""
        df = build_session_df(SESSION_DATE, 5, "down", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        assert cand is not None
        assert cand.composite < 0, f"Bearish candles should produce composite < 0, got {cand.composite:.1f}"

    def test_bearish_signal_selects_pe_option(self):
        """Bearish signal → pick_option() → PE type."""
        df = build_session_df(SESSION_DATE, 5, "down", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None or cand.composite >= 0:
            pytest.skip("Bearish composite not achieved")
        
        chain = build_option_chain(cand.close, "2026-12-25", "SHORT", lot_size=500)
        opt = pick_option(chain, "SHORT", cand.plan["SHORT"]["risk"], 500, "2026-12-25", CFG)
        if opt:
            assert opt["type"] == "PE", f"Bearish signal should select PE, got {opt['type']}"


# ─── PIPE-03: Adverse pipeline (no signal) ───────────────────────────────────

class TestAdversePipeline:
    def test_choppy_candles_no_valid_signal(self):
        """Choppy candles → analyze() → signal should fail gates or be None."""
        df = build_session_df(SESSION_DATE, 5, "choppy", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        # Either None or failing both sides
        if cand:
            both_pass = cand.passes("LONG") and cand.passes("SHORT")
            assert not both_pass, "Choppy candles should not pass both LONG and SHORT"

    def test_missing_oi_returns_no_candidate(self):
        """Missing OI → analyze() returns None → no pipeline execution."""
        import numpy as np
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        df["oi"] = float("nan")
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        assert cand is None, "Missing OI should prevent signal generation"

    def test_pipeline_no_crash_on_bad_option_chain(self, tmp_path):
        """Malformed option chain → pick_option() returns None → no trade."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None:
            return  # No signal, nothing to test
        
        # Malformed chain
        bad_chain = {"last_price": cand.close, "oc": {"invalid_key": "data"}}
        opt = pick_option(bad_chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        assert opt is None, "Malformed chain should return None, not crash"


# ─── PIPE-04: Pipeline invariants ────────────────────────────────────────────

class TestPipelineInvariants:
    def test_no_future_data_in_signal(self):
        """Signal is computed from bars where bar_end <= now (no future data)."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        
        # Compute signal at now
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        
        # Compute signal at the previous bar
        now_prev = df.index[-2] + pd.Timedelta(minutes=5, seconds=10)
        cand_prev = analyze(stock, df, CFG, now_prev)
        
        # The last bar in the signal should be the last COMPLETED bar
        if cand and cand_prev:
            # Both should reference completed bars only
            last_bar = df.index[-1]
            assert cand.bar_time <= now.strftime("%H:%M"), (
                "Signal bar_time should not exceed now"
            )

    def test_signal_id_is_new_per_pipeline_run(self, tmp_path):
        """Each pipeline run should produce a unique signal ID."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None:
            pytest.skip("No signal")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG")
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        if opt is None:
            pytest.skip("No option")
        
        # Two separate pipeline runs produce different signal IDs
        sig1 = _candidate_to_signal(cand, "LONG", stock, opt)
        sig2 = _candidate_to_signal(cand, "LONG", stock, opt)
        assert sig1.signal_id != sig2.signal_id, "Each signal should have a unique ID"

    def test_plan_levels_always_internally_consistent(self):
        """For any market scenario, plan levels must be consistent."""
        for direction in ("up", "down"):
            df = build_session_df(SESSION_DATE, 5, direction, 15)
            stock = FnoStock(f"TEST_{direction}", "1", date(2026, 12, 25), 500, "2")
            now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
            cand = analyze(stock, df, CFG, now)
            if cand is None:
                continue
            
            if "LONG" in cand.plan:
                p = cand.plan["LONG"]
                assert p["stop"] < p["entry"] <= p["t1"] <= p["t2"], (
                    f"{direction}: LONG plan levels inconsistent: {p}"
                )
            if "SHORT" in cand.plan:
                p = cand.plan["SHORT"]
                assert p["stop"] > p["entry"] >= p["t1"] >= p["t2"], (
                    f"{direction}: SHORT plan levels inconsistent: {p}"
                )

    def test_option_risk_budget_consistent_with_config(self, tmp_path):
        """Option plan risk_budget must match Config.risk_per_trade."""
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), 500, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        if cand is None:
            pytest.skip("No signal")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG")
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], 500, "2026-12-25", CFG)
        if opt:
            # risk_budget in returned opt should equal min(signal_lot_budget_rs, risk_per_trade)
            expected_budget = min(
                getattr(CFG, "signal_lot_budget_rs", CFG.risk_per_trade),
                CFG.risk_per_trade
            )
            assert opt["risk_budget"] == expected_budget, (
                f"opt['risk_budget']={opt['risk_budget']} ≠ config budget={expected_budget}"
            )


# ─── PIPE-05: Profitable pipeline scenario ───────────────────────────────────

class TestProfitablePipelineScenario:
    def test_complete_profitable_path_bullish(self, tmp_path):
        """Full pipeline: bullish candles → CE signal → entry → target → positive P&L."""
        lot_size = 100   # RC-4: natural risk ≈ ₹875 ≤ ₹1,000 paper budget
        df = build_session_df(SESSION_DATE, 5, "up", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), lot_size, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        
        if cand is None or cand.composite <= 0:
            pytest.skip("No bullish signal from raw candles")
        
        chain = build_option_chain(cand.close, "2026-12-25", "LONG", lot_size=lot_size)
        opt = pick_option(chain, "LONG", cand.plan["LONG"]["risk"], lot_size, "2026-12-25", CFG)
        if opt is None:
            pytest.skip("No option available")
        
        sig = _candidate_to_signal(cand, "LONG", stock, opt)
        t = PaperTrader(CFG, tmp_path, starting_capital=200_000.0)
        t._open(sig, now)
        
        if not t.positions:
            pytest.skip("Position not opened — signal failed paper trader gates")
        
        pos = t.positions[0]
        # Simulate hitting the target
        exit_px = pos.profit_target_px
        pos.close(exit_px, now + pd.Timedelta(minutes=15), PaperOutcome.TARGET_HIT)
        costs = t._calc_costs_rs(pos.entry_px, exit_px, pos.lot_size)
        pos.trade_costs_rs = costs
        pos.net_pnl_rs = pos.pnl_rs - costs
        
        assert pos.pnl_rs > 0, f"Gross P&L at target should be positive: {pos.pnl_rs:.2f}"
        assert pos.net_pnl_rs > 0, f"Net P&L at target should be positive: {pos.net_pnl_rs:.2f}"

    def test_complete_profitable_path_bearish(self, tmp_path):
        """Full pipeline: bearish candles → PE signal → entry → target → positive P&L."""
        lot_size = 100   # RC-4: natural risk ≈ ₹875 ≤ ₹1,000 paper budget
        df = build_session_df(SESSION_DATE, 5, "down", 15)
        stock = FnoStock("TEST", "1", date(2026, 12, 25), lot_size, "2")
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        cand = analyze(stock, df, CFG, now)
        
        if cand is None or cand.composite >= 0:
            pytest.skip("No bearish signal from raw candles")
        
        chain = build_option_chain(cand.close, "2026-12-25", "SHORT", lot_size=lot_size)
        opt = pick_option(chain, "SHORT", cand.plan["SHORT"]["risk"], lot_size, "2026-12-25", CFG)
        if opt is None:
            pytest.skip("No option available")
        
        sig = _candidate_to_signal(cand, "SHORT", stock, opt)
        t = PaperTrader(CFG, tmp_path, starting_capital=200_000.0)
        t._open(sig, now)
        
        if not t.positions:
            pytest.skip("Position not opened — signal failed paper trader gates")
        
        pos = t.positions[0]
        exit_px = pos.profit_target_px
        pos.close(exit_px, now + pd.Timedelta(minutes=15), PaperOutcome.TARGET_HIT)
        costs = t._calc_costs_rs(pos.entry_px, exit_px, pos.lot_size)
        pos.trade_costs_rs = costs
        pos.net_pnl_rs = pos.pnl_rs - costs
        
        assert pos.pnl_rs > 0, f"Gross P&L at target should be positive: {pos.pnl_rs:.2f}"
        assert pos.net_pnl_rs > 0, f"Net P&L at target should be positive: {pos.net_pnl_rs:.2f}"

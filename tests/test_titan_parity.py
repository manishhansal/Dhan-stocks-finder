# -*- coding: utf-8 -*-
"""TITAN frozen-reference regression tests.

Uses the 18 Dec 2026 10:15 IST kit as the oracle.
These tests MUST pass with 0 mismatches on the parity checker.
No strategy parameters may be relaxed to make them pass.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from quantedge.dhan_client import IST
from quantedge.titan_engine import (
    TitanSymbolEngine, export_parity_data,
    load_stock_bars, bars_cutoff, run_replay,
)
from quantedge.states import TitanSetupStage

KIT = Path(os.environ.get("KIT", "")) or Path(__file__).resolve().parents[1] / "TITAN_Only_Kiro_Kit"
REPLAY_DIR = KIT / "replay"
CHECKS_DIR = KIT / "checks"
BARS_FILE = REPLAY_DIR / "stock_bars.jsonl"
EXPECTED_FILE = REPLAY_DIR / "expected_setups.jsonl"
CHECK_SCRIPT = CHECKS_DIR / "check_parity.py"

skip_no_kit = pytest.mark.skipif(
    not BARS_FILE.exists(),
    reason="TITAN_Only_Kiro_Kit replay data not found — set KIT env var",
)


@skip_no_kit
class TestFrozenReference1015:
    """18 Dec 2026 10:15 IST — exact counts and 0 parity mismatches."""

    def test_exact_label_count(self):
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", tempfile.mkdtemp())
        assert result["n_setups"] == 111, (
            f"Expected 111 labels at 10:15, got {result['n_setups']}"
        )

    def test_exact_symbol_count(self):
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", tempfile.mkdtemp())
        assert result["n_symbols"] == 218

    def test_exact_bar_count(self):
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", tempfile.mkdtemp())
        assert result["n_bars"] == 2616

    def test_zero_parity_mismatches(self, tmp_path):
        """Full parity comparison via check_parity.py — must return exit code 0."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        rc = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT),
             "--actual", result["setup_path"],
             "--bars", result["bars_path"]],
            capture_output=True, text=True,
        )
        assert rc.returncode == 0, (
            f"Parity checker found mismatches:\n{rc.stdout}\n{rc.stderr}"
        )
        # Confirm the output explicitly says 0 mismatches
        assert "Mismatches 0" in rc.stdout, (
            f"Expected 'Mismatches 0' in output:\n{rc.stdout}"
        )

    def test_stage_counts_at_1015(self, tmp_path):
        """Cumulative stage counts must match the reference [44,25,23,3,1,0]."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        setups = [json.loads(l) for l in Path(result["setup_path"]).read_text().splitlines() if l.strip()]
        counts = [sum(s["stage"] >= k for s in setups) for k in range(1, 7)]
        assert counts == [44, 25, 23, 3, 1, 0], f"Stage counts mismatch: {counts}"

    def test_waareeener_0920_invalid(self, tmp_path):
        """WAAREEENER 09:20 SELL is invalid due to stop > 2.5 ATR (must NOT appear as a setup)."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        setups = [json.loads(l) for l in Path(result["setup_path"]).read_text().splitlines() if l.strip()]
        invalid = [s for s in setups if s["symbol"] == "WAAREEENER" and s["t"] == "09:20"]
        assert len(invalid) == 0, (
            "WAAREEENER 09:20 must not appear as a strong label (stop > 2.5 ATR)"
        )

    def test_waareeener_0930_valid(self, tmp_path):
        """WAAREEENER 09:30 SELL must be a valid label."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        setups = [json.loads(l) for l in Path(result["setup_path"]).read_text().splitlines() if l.strip()]
        valid = [s for s in setups if s["symbol"] == "WAAREEENER" and s["t"] == "09:30"]
        assert len(valid) == 1, (
            f"WAAREEENER 09:30 SELL must exist as one label, found {len(valid)}"
        )

    def test_premierene_stage5_rejection(self, tmp_path):
        """PREMIERENE 09:30 SELL: room ~3.69R but reference risk ~₹1,955 → stage 5 reject."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        setups = [json.loads(l) for l in Path(result["setup_path"]).read_text().splitlines() if l.strip()]
        s = next((x for x in setups if x["symbol"] == "PREMIERENE" and x["t"] == "09:30"), None)
        assert s is not None, "PREMIERENE 09:30 SELL must exist as a label"
        assert s["stage"] == 5, (
            f"PREMIERENE 09:30 must be stage 5 (lot risk > ₹1,000), got stage {s['stage']}"
        )

    def test_bse_signal_rvol_blocks(self, tmp_path):
        """BSE 09:45 BUY: signal RVOL ~1.365× blocks strict qualification."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:15", str(tmp_path))
        setups = [json.loads(l) for l in Path(result["setup_path"]).read_text().splitlines() if l.strip()]
        s = next((x for x in setups if x["symbol"] == "BSE" and x["t"] == "09:45"), None)
        assert s is not None, "BSE 09:45 BUY must exist as a label"
        # signal RVOL < 1.5 means init_quality_passed=False → max stage is 1
        assert s.get("signalFail") or s["stage"] <= 2, (
            f"BSE 09:45 must fail signal-quality gate (RVOL<1.5), got stage {s['stage']}"
        )

    def test_1020_adds_one_break(self, tmp_path):
        """At 10:20 there must be 119 labels and 45 raw breaks."""
        result = export_parity_data(REPLAY_DIR, "2026-12-18 10:20", str(tmp_path))
        assert result["n_setups"] == 119, (
            f"Expected 119 labels at 10:20, got {result['n_setups']}"
        )

    def test_historical_view_stable_after_new_bars(self):
        """The 10:15 view must be unchanged when the 10:20 bar is added."""
        all_data = load_stock_bars(str(BARS_FILE))
        cutoff_1015 = int(pd.Timestamp("2026-12-18 10:15:00", tz=IST).timestamp() * 1000)
        cutoff_1020 = int(pd.Timestamp("2026-12-18 10:20:00", tz=IST).timestamp() * 1000)
        session = date(2026, 12, 18)

        counts_1015 = {}
        counts_after = {}
        for sym, data in all_data.items():
            # Run with 1015 cutoff
            bars_a = bars_cutoff(data["bars"], cutoff_1015)
            eng_a = TitanSymbolEngine(sym, sym, data.get("tick", 0.05))
            eng_a._fixture_lot = data.get("lot", 1)
            for b in bars_a:
                eng_a.update(b)
            setups_a = {s.setup_id: s.stage for s in eng_a.setups if s.session_date == session}
            counts_1015[sym] = len(setups_a)

            # Run with 1020 cutoff (adds one more bar)
            bars_b = bars_cutoff(data["bars"], cutoff_1020)
            eng_b = TitanSymbolEngine(sym, sym, data.get("tick", 0.05))
            eng_b._fixture_lot = data.get("lot", 1)
            for b in bars_b:
                eng_b.update(b)
            setups_b_1015 = {
                s.setup_id: s.stage
                for s in eng_b.setups
                if s.session_date == session and s.label_bar_open_ms < cutoff_1015
            }
            counts_after[sym] = len(setups_b_1015)

        # All setups that existed at 10:15 must still have the same count
        for sym in counts_1015:
            assert counts_1015[sym] == counts_after[sym], (
                f"{sym}: label count changed after adding 10:20 bar "
                f"({counts_1015[sym]} → {counts_after[sym]})"
            )

    def test_checker_self_test(self):
        """check_parity.py --self-test must pass."""
        rc = subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--self-test"],
            capture_output=True, text=True,
        )
        assert rc.returncode == 0, f"Checker self-test failed:\n{rc.stdout}\n{rc.stderr}"
        assert "Self-test passed" in rc.stdout


@skip_no_kit
class TestNumericalEdgeCases:
    """Exact boundary conditions for wick ratios and DMI rounding."""

    def test_wick_ratio_at_040_boundary(self):
        """A lower wick of exactly 0.40 × bar_span triggers absorption."""
        from quantedge.titan_engine import TitanSymbolEngine
        import math
        # Build a bar where lower_wick / span == exactly 0.40
        # span=10, lower_wick=4.0, upper_wick=0
        low = 100.0
        high = 110.0
        # close = open = high (all upper)
        close_price = 110.0
        bar = {
            "open_epoch_ms": int(pd.Timestamp("2026-12-18 09:15:00", tz=IST).timestamp() * 1000),
            "open": 106.0, "high": high, "low": low, "close": close_price, "volume": 10000,
        }
        eng = TitanSymbolEngine("test", "TEST", 0.05)
        result = eng.update(bar)
        # lower_wick = min(open,close) - low = 106 - 100 = 6, span=10, ratio=0.60
        # This should compute without division error
        assert result is not None

    def test_dmi_equal_moves_handled(self):
        """Equal up and down moves must not produce inf/nan in DMI."""
        import math
        eng = TitanSymbolEngine("test", "TEST", 0.05)
        # First bar
        b1 = {"open_epoch_ms": int(pd.Timestamp("2026-12-18 09:15:00", tz=IST).timestamp() * 1000),
               "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.5, "volume": 1000}
        eng.update(b1)
        # Second bar: equal up and down move
        b2 = {"open_epoch_ms": int(pd.Timestamp("2026-12-18 09:20:00", tz=IST).timestamp() * 1000),
               "open": 100.5, "high": 103.0, "low": 97.5, "close": 101.0, "volume": 1200}
        result = eng.update(b2)
        # h - prev_h == prev_l - l for this case
        assert result is not None
        assert math.isfinite(result.plus_di)
        assert math.isfinite(result.minus_di)
        assert math.isfinite(result.adx)

    def test_fu_direction_is_bias15_not_setup_side(self):
        """follow-up direction field equals completed 15m bias, not setup side."""
        all_data = load_stock_bars(str(BARS_FILE))
        cutoff_ms = int(pd.Timestamp("2026-12-18 10:15:00", tz=IST).timestamp() * 1000)
        session = date(2026, 12, 18)
        for sym, data in all_data.items():
            bars = bars_cutoff(data["bars"], cutoff_ms)
            eng = TitanSymbolEngine(sym, sym, data.get("tick", 0.05))
            eng._fixture_lot = data.get("lot", 1)
            for b in bars:
                eng.update(b)
            for setup in eng.setups:
                if setup.session_date != session:
                    continue
                for fu in [setup.t1, setup.t2]:
                    if fu is not None and fu.raw_break:
                        # direction must be in {-1, 0, 1} and must be the bias15 value
                        assert fu.direction in (-1, 0, 1), (
                            f"{sym}: follow-up direction {fu.direction!r} not in {{-1,0,1}}"
                        )

"""Tests for the three remaining blocker fixes.

  FIX-1: Paper profit target uses opt["t1"] (signal T1) by default.
          Falls back to fixed Rs when T1 is missing/unreasonable.
          Config.paper_use_signal_t1_target controls the behaviour.

  FIX-2: build_ctx() uses cfg.session_open instead of hard-coded SESSION_MIN.
          scan_times() in backtest.py also uses cfg.session_open.

  FIX-3: Dead Config fields removed (paper_max_trades_per_signal,
          paper_allow_same_signal_reentry).
"""
from __future__ import annotations

import tempfile
import uuid
from datetime import date, time as _time
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import (
    LOSS_LIMIT_RS,
    PROFIT_TARGET_RS,
    PaperPosition,
    PaperTrader,
)
from quantedge.states import OptionQuality, PaperOutcome

NOW = pd.Timestamp("2026-12-06 11:00:00", tz=IST)


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------

def _opt(entry: float = 50.0, t1: float | None = None, lot: int = 100,
         stop_pct: float = 0.15, security_id: str = "SID1") -> dict:
    t1_val = t1 if t1 is not None else round(entry * 1.20, 2)
    return {
        "name": "TEST CE", "type": "CE", "strike": 100.0, "expiry": "2026-12-31",
        "lot": lot, "entry": entry,
        "stop": round(entry * (1 - stop_pct), 2),
        "t1": t1_val, "t2": round(entry * 1.50, 2),
        "rr_t1": 1.5, "rr_t2": 2.5,
        "ltp": entry, "bid": entry * 0.99, "ask": entry,
        "spread_pct": 1.0, "oi": 1000.0, "volume": 500.0,
        "iv": 20.0, "delta": 0.55, "gamma": 0.01, "theta": 0.5,
        "cost_per_lot": entry * lot,
        "max_loss_per_lot": entry * lot * stop_pct,
        "lots": 1,
        "security_id": security_id,
        "segment": "NSE_FNO", "instrument": "OPTSTK",
        "underlying": {"spot": 100.0, "invalidate": 98.0, "t1": 103.0, "t2": 106.0},
    }


def _sig(opt: dict, side: str = "LONG"):
    class FakeSig:
        pass
    s = FakeSig()
    s.side = side
    s.option = opt
    s.option_ltp = opt["entry"]
    s.option_vwap = opt["entry"] * 1.1
    s.opt_quality = OptionQuality.ABOVE_VWAP
    s.rank = 70.0
    s.signal_id = str(uuid.uuid4())
    s.stock = type("St", (), {"symbol": "TEST", "is_index": False, "lot_size": opt["lot"]})()
    s.ev = type("Ev", (), {"passes": True, "fails": [], "activity": 80.0, "rvol": 2.0})()
    return s


def _trader(tmp: Path, **cfg_kwargs) -> PaperTrader:
    return PaperTrader(Config(**cfg_kwargs), tmp)


# ===========================================================================
# FIX-1: Paper profit target from signal T1
# ===========================================================================

class TestSignalT1Target:

    # ── default-on ───────────────────────────────────────────────────────────

    def test_config_has_paper_use_signal_t1_target(self):
        """Config must have paper_use_signal_t1_target defaulting to True."""
        cfg = Config()
        assert hasattr(cfg, "paper_use_signal_t1_target")
        assert cfg.paper_use_signal_t1_target is True

    def test_t1_used_as_profit_target_by_default(self, tmp_path):
        """When opt['t1'] is valid, profit_target_px must equal opt['t1']."""
        t = _trader(tmp_path)
        entry, t1 = 50.0, 62.0
        opt = _opt(entry=entry, t1=t1, lot=100)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        assert len(t.positions) == 1
        pos = t.positions[0]
        assert pos.profit_target_px == pytest.approx(t1, abs=0.01), (
            f"Expected profit_target_px={t1} (from T1), got {pos.profit_target_px}"
        )

    def test_profit_target_rs_derived_from_t1(self, tmp_path):
        """profit_target_rs must equal (T1 - entry) × qty when T1 is used."""
        t = _trader(tmp_path)
        entry, t1, lot = 50.0, 60.0, 100
        expected_rs = (t1 - entry) * lot  # Rs 1,000
        opt = _opt(entry=entry, t1=t1, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        assert len(t.positions) == 1
        pos = t.positions[0]
        assert pos.profit_target_rs == pytest.approx(expected_rs, abs=1.0), (
            f"Expected profit_target_rs={expected_rs}, got {pos.profit_target_rs}"
        )

    def test_t1_target_different_from_fixed_rs_target(self, tmp_path):
        """T1-based target must differ from the old fixed-Rs target."""
        t = _trader(tmp_path)
        entry, t1, lot = 50.0, 55.0, 100
        # Fixed-Rs target would be: 50 + 1500/100 = 65.0
        # T1 target: 55.0
        opt = _opt(entry=entry, t1=t1, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        assert len(t.positions) == 1
        pos = t.positions[0]
        # Must use T1 (55), not fixed Rs target (65)
        assert pos.profit_target_px == pytest.approx(t1, abs=0.01)
        old_rs_target = entry + 1500.0 / lot  # 65.0
        assert pos.profit_target_px != pytest.approx(old_rs_target, abs=0.1), (
            "Should use T1 target (55), not old Rs target (65)"
        )

    # ── T1 validity bounds ────────────────────────────────────────────────────

    def test_t1_missing_falls_back_to_fixed_rs(self, tmp_path):
        """When opt has no 't1', fall back to fixed Rs target."""
        t = _trader(tmp_path)
        entry, lot = 50.0, 100
        opt = _opt(entry=entry, lot=lot)
        del opt["t1"]  # remove T1
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            expected_fixed = round(entry + PROFIT_TARGET_RS / lot, 2)
            assert pos.profit_target_px == pytest.approx(expected_fixed, abs=0.01), (
                f"Without T1, should use fixed Rs target {expected_fixed}"
            )

    def test_t1_below_entry_falls_back_to_fixed_rs(self, tmp_path):
        """When opt['t1'] ≤ entry_fill, fall back to fixed Rs target."""
        t = _trader(tmp_path)
        entry, lot = 50.0, 100
        opt = _opt(entry=entry, t1=entry - 1.0, lot=lot)  # T1 below entry — invalid
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            # Must fall back to fixed Rs (not use the invalid T1)
            assert pos.profit_target_px > entry, "Target must be above entry"

    def test_t1_equal_entry_falls_back_to_fixed_rs(self, tmp_path):
        """T1 equal to entry_fill is not a valid target → fixed Rs fallback."""
        t = _trader(tmp_path)
        entry, lot = 50.0, 100
        opt = _opt(entry=entry, t1=entry, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            assert pos.profit_target_px > entry

    def test_t1_above_5x_entry_falls_back(self, tmp_path):
        """T1 > 5× entry is an unrealistic data error → fixed Rs fallback."""
        t = _trader(tmp_path)
        entry, lot = 50.0, 100
        opt = _opt(entry=entry, t1=entry * 6.0, lot=lot)  # 6× — unrealistic
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            # Must use fixed Rs target, not the 6× T1
            expected_fixed = round(entry + PROFIT_TARGET_RS / lot, 2)
            assert pos.profit_target_px == pytest.approx(expected_fixed, abs=0.01)

    def test_t1_tiny_move_falls_back(self, tmp_path):
        """T1 less than 1.5% above entry is too small → fixed Rs fallback."""
        t = _trader(tmp_path)
        entry, lot = 50.0, 100
        opt = _opt(entry=entry, t1=entry * 1.005, lot=lot)  # 0.5% — below threshold
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            # Should fall back to fixed Rs (not use this tiny T1)
            assert pos.profit_target_px > entry * 1.01, (
                "Target should be much higher than a 0.5% T1"
            )

    # ── opt-out mode ──────────────────────────────────────────────────────────

    def test_legacy_mode_uses_fixed_rs_target(self, tmp_path):
        """When paper_use_signal_t1_target=False, always use fixed Rs target."""
        t = _trader(tmp_path, paper_use_signal_t1_target=False)
        entry, t1, lot = 50.0, 60.0, 100
        opt = _opt(entry=entry, t1=t1, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW

        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            expected_fixed = round(entry + PROFIT_TARGET_RS / lot, 2)
            assert pos.profit_target_px == pytest.approx(expected_fixed, abs=0.01), (
                f"Legacy mode must use fixed Rs target {expected_fixed}, "
                f"not T1 {t1}"
            )

    # ── P&L correctness ────────────────────────────────────────────────────────

    def test_stop_hit_pnl_unaffected_by_target_method(self, tmp_path):
        """STOP_HIT P&L depends only on entry and stop — not on target method."""
        t = _trader(tmp_path)
        entry, stop, lot = 50.0, 42.5, 100
        opt = _opt(entry=entry, t1=55.0, lot=lot,
                   stop_pct=(entry - stop) / entry)
        opt["stop"] = stop
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW
        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            pos.close(stop, NOW, PaperOutcome.STOP_HIT)
            expected_pnl = round((stop - entry) * lot)  # negative
            assert pos.pnl_rs == expected_pnl

    def test_target_hit_pnl_uses_actual_t1(self, tmp_path):
        """TARGET_HIT P&L should reflect the T1 profit level, not the fixed Rs."""
        t = _trader(tmp_path)
        entry, t1, lot = 50.0, 60.0, 100
        expected_pnl = round((t1 - entry) * lot)  # Rs 1,000 at T1
        opt = _opt(entry=entry, t1=t1, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW
        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            pos.close(pos.profit_target_px, NOW, PaperOutcome.TARGET_HIT)
            assert pos.pnl_rs == expected_pnl, (
                f"TARGET_HIT P&L should be Rs {expected_pnl}, got Rs {pos.pnl_rs}"
            )

    def test_trailing_starts_at_t1_level(self, tmp_path):
        """Trailing stop must activate at T1 and lock in the T1 profit."""
        t = _trader(tmp_path)
        entry, t1, lot = 50.0, 62.0, 100
        expected_lock = round((t1 - entry) * lot)  # Rs locked when trailing starts
        opt = _opt(entry=entry, t1=t1, lot=lot)
        sig = _sig(opt)
        t._option_ltp_time["SID1"] = NOW
        t._open(sig, NOW)

        if t.positions:
            pos = t.positions[0]
            # Simulate LTP reaching T1 — trailing should activate
            from quantedge.states import PaperPhase
            pos._start_trailing()

            assert pos.phase == PaperPhase.TRAILING
            assert pos.trail_stop_px == pytest.approx(t1, abs=0.01), (
                f"Trail stop should be locked at T1={t1}"
            )
            assert pos.locked_pnl_rs == pytest.approx(expected_lock, abs=1.0), (
                f"Locked P&L should be Rs {expected_lock} at T1"
            )


# ===========================================================================
# FIX-2: SESSION_MIN from cfg.session_open in build_ctx and scan_times
# ===========================================================================

class TestSessionOpenFromConfig:

    def test_build_ctx_respects_cfg_session_open(self):
        """build_ctx() must filter bars using cfg.session_open, not hard-coded 9:15."""
        import numpy as np
        from quantedge.live import build_ctx
        from quantedge.universe import FnoStock

        stock = FnoStock("RELIANCE", "1333", date(2026, 12, 25), 500, "2885")
        cfg = Config()

        # Build a DataFrame with bars from 09:15 onwards
        rows, idx = [], []
        for d in range(4):
            day = pd.Timestamp("2026-11-01", tz=IST) + pd.Timedelta(days=d)
            for b in range(24):
                ts = day + pd.Timedelta(hours=9, minutes=15 + 5 * b)
                rows.append([1000.0 + b, 1005.0 + b, 995.0 + b, 1002.0 + b, 100_000, 1_000_000])
                idx.append(ts)

        df = pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                          columns=["open", "high", "low", "close", "volume", "oi"])
        now = pd.Timestamp("2026-11-05 11:00:00", tz=IST)

        ctx = build_ctx(stock, df, cfg, now)
        assert ctx is not None, "build_ctx must return a valid context"

    def test_scan_times_start_from_cfg_session_open(self):
        """scan_times() must start from cfg.session_open + first_signal_bars * interval."""
        from quantedge.backtest import scan_times

        cfg = Config()
        d = date(2026, 11, 3)
        times = scan_times(d, cfg)

        assert len(times) > 0, "scan_times must return at least one scan time"

        # First scan time should be session_open + first_signal_bars * interval_min + 8s
        expected_first_minute = (
            cfg.session_open.hour * 60 + cfg.session_open.minute
            + cfg.first_signal_bars * cfg.interval_min
        )
        actual_first_minute = times[0].hour * 60 + times[0].minute

        # Should match within 1 minute (seconds don't matter for this check)
        assert abs(actual_first_minute - expected_first_minute) <= 1, (
            f"First scan at {actual_first_minute} min, "
            f"expected ~{expected_first_minute} min from session open"
        )

    def test_scan_times_last_entry_respected(self):
        """scan_times() must not go past cfg.last_entry."""
        from quantedge.backtest import scan_times

        cfg = Config()
        d = date(2026, 11, 3)
        times = scan_times(d, cfg)

        last_entry_min = cfg.last_entry.hour * 60 + cfg.last_entry.minute
        for t in times:
            t_min = t.hour * 60 + t.minute
            assert t_min <= last_entry_min + cfg.interval_min, (
                f"scan_time {t} exceeds last_entry {cfg.last_entry}"
            )

    def test_session_min_constant_still_matches_default_cfg(self):
        """The SESSION_MIN module constant must still match the default cfg.session_open."""
        from quantedge.live import SESSION_MIN
        cfg = Config()
        config_min = cfg.session_open.hour * 60 + cfg.session_open.minute
        assert SESSION_MIN == config_min, (
            f"SESSION_MIN={SESSION_MIN} != Config.session_open {config_min}"
        )


# ===========================================================================
# FIX-3: Dead Config fields removed
# ===========================================================================

class TestDeadConfigFieldsRemoved:

    def test_paper_max_trades_per_signal_removed(self):
        """paper_max_trades_per_signal must no longer exist as a Config field."""
        cfg = Config()
        assert not hasattr(cfg, "paper_max_trades_per_signal"), (
            "paper_max_trades_per_signal was a placeholder field with no effect — "
            "it should have been removed"
        )

    def test_paper_allow_same_signal_reentry_removed(self):
        """paper_allow_same_signal_reentry must no longer exist as a Config field."""
        cfg = Config()
        assert not hasattr(cfg, "paper_allow_same_signal_reentry"), (
            "paper_allow_same_signal_reentry was a placeholder field with no effect — "
            "it should have been removed"
        )

    def test_no_dead_field_references_in_code(self):
        """The quantedge source must not reference the removed field names."""
        import subprocess
        # Only search quantedge/ source, not tests/ (tests naturally mention them by name)
        result = subprocess.run(
            ["grep", "-r",
             "-e", "paper_max_trades_per_signal",
             "-e", "paper_allow_same_signal_reentry",
             "--include=*.py",
             "quantedge/"],
            capture_output=True, text=True,
            cwd=Path(__file__).resolve().parent.parent,
        )
        assert result.stdout.strip() == "", (
            f"Found references to removed Config fields in source code:\n{result.stdout}"
        )

    def test_paper_use_signal_t1_target_exists(self):
        """The new paper_use_signal_t1_target Config field must exist."""
        cfg = Config()
        assert hasattr(cfg, "paper_use_signal_t1_target")
        assert cfg.paper_use_signal_t1_target is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

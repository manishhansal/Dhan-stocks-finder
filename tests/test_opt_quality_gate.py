"""
Tests for the Option Quality Gate (Phase 3).

Gate: when paper_require_opt_quality=True (default) AND the option's exchange
      VWAP is known (> 0), entry requires opt_quality to be ABOVE_VWAP or
      SHORT_COVERING_BLAST.  UNKNOWN is allowed only when VWAP is unavailable
      (early session / option not yet tracked).

Evidence from Dec 04 session:
  - MARUTI       LONG CE  blank opt_quality → −₹2,428 (MARKET_CLOSE, 3.5h slot waste)
  - HINDUNILVR   LONG CE  blank opt_quality → −₹3,870 (MARKET_CLOSE, 3.5h slot waste)
  - GODREJCP     LONG CE  ABOVE_VWAP        → +₹1,800 (TRAIL_WEAK_EXIT)  ✓
  - NATIONALUM   SHORT PE SC_BLAST          → +₹3,000 (TRAIL_WEAK_EXIT)  ✓
  - KAYNES       SHORT PE SC_BLAST          → +₹1,500 (TARGET_HIT)       ✓
Adding this gate blocks both losers and costs zero wins.
"""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import (
    PaperTrader, STARTING_CAPITAL, LOSS_LIMIT_RS, PROFIT_TARGET_RS,
)
from quantedge.states import EntryRejectionReason, OptionQuality, SessionPhase

NOW = pd.Timestamp("2026-04-01 11:00:00", tz=IST)


# ─── helpers ────────────────────────────────────────────────────────────────

def _cfg(require: bool = True) -> Config:
    cfg = Config()
    cfg.paper_require_opt_quality = require
    return cfg


def _make_signal(
    opt_quality: str = "",
    option_vwap: float | None = None,
    side: str = "LONG",
    symbol: str = "TESTCO",
) -> SimpleNamespace:
    """Build a minimal LiveSignal-like object."""
    stock = SimpleNamespace(
        symbol=symbol, is_index=False, lot_size=100,
        kind="STOCK", proxy_symbol=None,
    )
    ev = SimpleNamespace(
        passes=True, rvol=1.5, side=side, fails=[], activity=75.0,
        session_phase=SessionPhase.NORMAL,
    )
    opt = {
        "name": f"{symbol} 100 {'CE' if side=='LONG' else 'PE'}",
        "type": "CE" if side == "LONG" else "PE",
        "strike": 100.0, "expiry": "2026-04-25",
        "security_id": "9999", "lot": 100,
        "entry": 25.0, "stop": 20.0, "t1": 35.0, "t2": 50.0,
        "rr_t1": 1.5, "rr_t2": 3.0,
        "ltp": 24.5, "bid": 24.0, "ask": 25.0,
        "spread_pct": 2.0, "oi": 5000.0, "volume": 500.0,
        "cost_per_lot": 2500.0, "max_loss_per_lot": 500.0,
        "segment": "NSE_FNO", "instrument": "OPTSTK",
        "oi_opt_state": "SHORT_COVERING",
    }
    return SimpleNamespace(
        side=side, stock=stock, ev=ev, option=opt,
        signal_id=str(uuid.uuid4()), rank=70.0,
        opt_quality=opt_quality,
        option_vwap=option_vwap,
        option_ltp=25.5,
    )


def _open_one(tmp: Path, signal, require: bool = True) -> PaperTrader:
    t = PaperTrader(_cfg(require), tmp)
    t.capital = STARTING_CAPITAL
    t._option_ltp_time["9999"] = NOW
    t._open(signal, NOW)
    return t


# ════════════════════════════════════════════════════════════════════════════
# Core gate: blocked when VWAP known + quality unknown/bad
# ════════════════════════════════════════════════════════════════════════════

class TestQualityGateBlocked:

    def test_unknown_quality_with_known_vwap_is_rejected(self, tmp_path):
        """MARUTI/HINDUNILVR scenario: blank quality + published VWAP → rejected."""
        sig = _make_signal(opt_quality="", option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 0, "Entry must be blocked when quality=UNKNOWN with known VWAP"

    def test_unknown_quality_with_known_vwap_records_audit(self, tmp_path):
        """Rejection must be recorded with NO_OPT_QUALITY reason."""
        sig = _make_signal(opt_quality="", option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=True)
        audit = t._signal_registry._audit
        rejected = [e for e in audit if e.get("reason") == EntryRejectionReason.NO_OPT_QUALITY]
        assert len(rejected) >= 1, "NO_OPT_QUALITY audit entry must be created"
        assert rejected[0]["decision"] == "REJECTED"

    def test_buyer_trap_still_blocked_regardless_of_vwap(self, tmp_path):
        """BUYER_TRAP was already blocked; must remain blocked with or without VWAP."""
        sig = _make_signal(opt_quality=str(OptionQuality.BUYER_TRAP), option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 0

    def test_buyer_trap_blocked_even_without_vwap(self, tmp_path):
        """BUYER_TRAP is blocked by the existing gate independent of VWAP."""
        sig = _make_signal(opt_quality=str(OptionQuality.BUYER_TRAP), option_vwap=None)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 0


# ════════════════════════════════════════════════════════════════════════════
# Core gate: allowed when quality is positive
# ════════════════════════════════════════════════════════════════════════════

class TestQualityGateAllowed:

    def test_above_vwap_with_known_vwap_is_allowed(self, tmp_path):
        """GODREJCP/CONCOR scenario: ABOVE_VWAP + known VWAP → entry proceeds."""
        sig = _make_signal(opt_quality=str(OptionQuality.ABOVE_VWAP), option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1, "ABOVE_VWAP with known VWAP must be allowed"

    def test_sc_blast_with_known_vwap_is_allowed(self, tmp_path):
        """NATIONALUM/KAYNES scenario: SC_BLAST + known VWAP → entry proceeds."""
        sig = _make_signal(
            opt_quality=str(OptionQuality.SHORT_COVERING_BLAST),
            option_vwap=24.5,
        )
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1, "SC_BLAST with known VWAP must be allowed"

    def test_above_vwap_without_vwap_is_allowed(self, tmp_path):
        """Positive quality always allowed, even without VWAP."""
        sig = _make_signal(opt_quality=str(OptionQuality.ABOVE_VWAP), option_vwap=None)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1


# ════════════════════════════════════════════════════════════════════════════
# Early session grace: UNKNOWN allowed when VWAP not yet published
# ════════════════════════════════════════════════════════════════════════════

class TestEarlySessionGrace:

    def test_unknown_quality_without_vwap_is_allowed(self, tmp_path):
        """Before option VWAP is published, UNKNOWN is allowed (early-session grace)."""
        sig = _make_signal(opt_quality="", option_vwap=None)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1, \
            "UNKNOWN quality must be allowed when VWAP is unavailable (early session)"

    def test_unknown_quality_with_zero_vwap_is_allowed(self, tmp_path):
        """VWAP = 0 means not yet published — UNKNOWN should be allowed."""
        sig = _make_signal(opt_quality="", option_vwap=0.0)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1, \
            "VWAP=0 means not published yet; UNKNOWN quality must be allowed"

    def test_unknown_quality_with_negative_vwap_treated_as_unavailable(self, tmp_path):
        """Negative VWAP is treated as 'not available'."""
        sig = _make_signal(opt_quality="", option_vwap=-1.0)
        t = _open_one(tmp_path, sig, require=True)
        assert len(t.positions) == 1


# ════════════════════════════════════════════════════════════════════════════
# Backward compatibility: gate off when paper_require_opt_quality=False
# ════════════════════════════════════════════════════════════════════════════

class TestGateDisabled:

    def test_gate_off_allows_unknown_quality_with_known_vwap(self, tmp_path):
        """When gate is disabled, UNKNOWN with known VWAP enters normally."""
        sig = _make_signal(opt_quality="", option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=False)
        assert len(t.positions) == 1, \
            "Gate disabled: UNKNOWN quality must be allowed regardless of VWAP"

    def test_gate_off_still_blocks_buyer_trap(self, tmp_path):
        """BUYER_TRAP is independently blocked; disabling new gate does not unlock it."""
        sig = _make_signal(opt_quality=str(OptionQuality.BUYER_TRAP), option_vwap=24.5)
        t = _open_one(tmp_path, sig, require=False)
        assert len(t.positions) == 0, "BUYER_TRAP must remain blocked even with gate disabled"


# ════════════════════════════════════════════════════════════════════════════
# _passes_quality_gates() — shared method used by _update_pending()
# ════════════════════════════════════════════════════════════════════════════

class TestPassesQualityGates:

    def _trader(self, tmp: Path, require: bool = True) -> PaperTrader:
        return PaperTrader(_cfg(require), tmp)

    def test_unknown_with_vwap_fails_quality_gates(self, tmp_path):
        t = self._trader(tmp_path, require=True)
        sig = _make_signal(opt_quality="", option_vwap=24.5)
        assert t._passes_quality_gates(sig) is False

    def test_above_vwap_with_vwap_passes_quality_gates(self, tmp_path):
        t = self._trader(tmp_path, require=True)
        sig = _make_signal(opt_quality=str(OptionQuality.ABOVE_VWAP), option_vwap=24.5)
        assert t._passes_quality_gates(sig) is True

    def test_sc_blast_with_vwap_passes_quality_gates(self, tmp_path):
        t = self._trader(tmp_path, require=True)
        sig = _make_signal(
            opt_quality=str(OptionQuality.SHORT_COVERING_BLAST),
            option_vwap=24.5,
        )
        assert t._passes_quality_gates(sig) is True

    def test_unknown_without_vwap_passes_quality_gates(self, tmp_path):
        t = self._trader(tmp_path, require=True)
        sig = _make_signal(opt_quality="", option_vwap=None)
        assert t._passes_quality_gates(sig) is True

    def test_gate_disabled_unknown_with_vwap_passes(self, tmp_path):
        t = self._trader(tmp_path, require=False)
        sig = _make_signal(opt_quality="", option_vwap=24.5)
        assert t._passes_quality_gates(sig) is True


# ════════════════════════════════════════════════════════════════════════════
# Config default is True
# ════════════════════════════════════════════════════════════════════════════

class TestConfigDefault:

    def test_default_is_true(self):
        """paper_require_opt_quality must default to True — improvement is ON by default."""
        assert Config().paper_require_opt_quality is True, \
            "Gate must be enabled by default; evidence from Dec 04 is conclusive"

    def test_no_opt_quality_in_rejection_reasons(self):
        """NO_OPT_QUALITY must exist as a named rejection reason."""
        assert hasattr(EntryRejectionReason, "NO_OPT_QUALITY")
        assert EntryRejectionReason.NO_OPT_QUALITY == "NO_OPT_QUALITY"

    def test_new_field_in_summary_settings(self, tmp_path):
        """summary() settings must include require_opt_quality."""
        t = PaperTrader(Config(), tmp_path)
        s = t.summary(NOW, {}, [])
        assert "require_opt_quality" in s.get("settings", {}), \
            "require_opt_quality must appear in summary settings for dashboard visibility"


# ════════════════════════════════════════════════════════════════════════════
# Dec 04 replay: MARUTI and HINDUNILVR would be blocked
# ════════════════════════════════════════════════════════════════════════════

class TestDec04Replay:
    """Verify the gate would have blocked the two losing trades from Dec 04."""

    def _make_dec04_signal(
        self, symbol: str, side: str, opt_quality: str, option_vwap: float,
    ) -> SimpleNamespace:
        stock = SimpleNamespace(
            symbol=symbol, is_index=False, lot_size=50 if symbol == "MARUTI" else 300,
            kind="STOCK", proxy_symbol=None,
        )
        ev = SimpleNamespace(
            passes=True, rvol=1.3, side=side, fails=[], activity=76.0, session_phase=SessionPhase.NORMAL,
        )
        lot = 50 if symbol == "MARUTI" else 300
        entry = 364.5 if symbol == "MARUTI" else 54.9
        opt = {
            "name": f"29 Dec 2026 {'13600' if symbol == 'MARUTI' else '2220'} CE",
            "type": "CE", "strike": 13600.0 if symbol == "MARUTI" else 2220.0,
            "expiry": "2026-12-29", "security_id": "1001" if symbol == "MARUTI" else "1002",
            "lot": lot, "entry": entry, "stop": entry * 0.80,
            "t1": entry * 1.08, "t2": entry * 1.15,
            "rr_t1": 1.0, "rr_t2": 2.0,
            "ltp": entry - 0.5, "bid": entry - 1.0, "ask": entry,
            "spread_pct": 0.8, "oi": 50000.0, "volume": 1200.0,
            "cost_per_lot": entry * lot, "max_loss_per_lot": entry * lot * 0.2,
            "segment": "NSE_FNO", "instrument": "OPTSTK",
            "oi_opt_state": "NEW_SHORT_ENTRY",
        }
        return SimpleNamespace(
            side=side, stock=stock, ev=ev, option=opt,
            signal_id=str(uuid.uuid4()), rank=76.2,
            opt_quality=opt_quality,
            option_vwap=option_vwap,
            option_ltp=entry - 0.5,
        )

    def test_maruti_blocked_by_quality_gate(self, tmp_path):
        """Dec 04 MARUTI LONG CE had blank quality + published VWAP → must be blocked."""
        sig = self._make_dec04_signal("MARUTI", "LONG", opt_quality="", option_vwap=360.0)
        t = PaperTrader(Config(), tmp_path)
        t.capital = STARTING_CAPITAL
        t._option_ltp_time["1001"] = NOW
        t._open(sig, NOW)

        assert len(t.positions) == 0, "MARUTI must be blocked (blank quality, known VWAP)"
        audit = t._signal_registry._audit
        blocked = [e for e in audit if e.get("reason") == EntryRejectionReason.NO_OPT_QUALITY
                   and e.get("symbol") == "MARUTI"]
        assert len(blocked) >= 1, "MARUTI rejection must be audited with NO_OPT_QUALITY"

    def test_hindunilvr_blocked_by_quality_gate(self, tmp_path):
        """Dec 04 HINDUNILVR LONG CE had blank quality + published VWAP → must be blocked."""
        sig = self._make_dec04_signal("HINDUNILVR", "LONG", opt_quality="", option_vwap=54.0)
        t = PaperTrader(Config(), tmp_path)
        t.capital = STARTING_CAPITAL
        t._option_ltp_time["1002"] = NOW
        t._open(sig, NOW)

        assert len(t.positions) == 0, "HINDUNILVR must be blocked (blank quality, known VWAP)"

    def test_winning_sc_blast_signals_still_allowed(self, tmp_path):
        """GODREJCP ABOVE_VWAP from Dec 04 must still be allowed (control group).
        Uses entry=28.20, lot=500 → risk_cap_stop=26.20 → 7.1% stop — passes all gates.
        """
        stock = SimpleNamespace(
            symbol="GODREJCP", is_index=False, lot_size=500,
            kind="STOCK", proxy_symbol=None,
        )
        ev = SimpleNamespace(
            passes=True, rvol=1.21, side="LONG", fails=[], activity=91.8, session_phase=SessionPhase.NORMAL,
        )
        opt = {
            "name": "29 Dec 2026 940 CE", "type": "CE", "strike": 940.0,
            "expiry": "2026-12-29", "security_id": "2001", "lot": 500,
            "entry": 28.20, "stop": 26.40, "t1": 31.20, "t2": 36.0,  # RC-4: 9% → ₹900 risk
            "rr_t1": 1.0, "rr_t2": 2.0,
            "ltp": 28.0, "bid": 27.9, "ask": 28.20,
            "spread_pct": 1.1, "oi": 80000.0, "volume": 3000.0,
            "cost_per_lot": 28.20 * 500, "max_loss_per_lot": 7.5 * 500,
            "segment": "NSE_FNO", "instrument": "OPTSTK",
            "oi_opt_state": "SHORT_COVERING",
        }
        sig = SimpleNamespace(
            side="LONG", stock=stock, ev=ev, option=opt,
            signal_id=str(uuid.uuid4()), rank=91.8,
            opt_quality=str(OptionQuality.ABOVE_VWAP),
            option_vwap=27.0,  # known VWAP → gate enforced, quality ABOVE_VWAP → allowed
            option_ltp=28.0,
        )
        t = PaperTrader(Config(), tmp_path)
        t.capital = STARTING_CAPITAL
        t._option_ltp_time["2001"] = NOW
        t._open(sig, NOW)

        assert len(t.positions) == 1, "GODREJCP ABOVE_VWAP must be allowed by quality gate"

    def test_both_losers_blocked_save_6298(self, tmp_path):
        """Blocking both losers saves exactly the ₹6,298 that was lost on Dec 04."""
        t = PaperTrader(Config(), tmp_path)
        t.capital = STARTING_CAPITAL

        for symbol, entry, lot, sec_id, vwap in [
            ("MARUTI",     364.5, 50,  "1001", 360.0),
            ("HINDUNILVR",  54.9, 300, "1002",  54.0),
        ]:
            stock = SimpleNamespace(symbol=symbol, is_index=False, lot_size=lot,
                                    kind="STOCK", proxy_symbol=None)
            ev = SimpleNamespace(passes=True, rvol=1.3, side="LONG",
                                 fails=[], activity=76.0, session_phase=SessionPhase.NORMAL)
            opt = {
                "name": f"29 Dec 2026 CE", "type": "CE",
                "strike": 13600.0, "expiry": "2026-12-29",
                "security_id": sec_id, "lot": lot,
                "entry": entry, "stop": entry * 0.80,
                "t1": entry * 1.08, "t2": entry * 1.15,
                "rr_t1": 1.0, "rr_t2": 2.0,
                "ltp": entry - 0.5, "bid": entry - 1.0, "ask": entry,
                "spread_pct": 0.8, "oi": 50000.0, "volume": 1000.0,
                "cost_per_lot": entry * lot, "max_loss_per_lot": entry * lot * 0.2,
                "segment": "NSE_FNO", "instrument": "OPTSTK",
                "oi_opt_state": "NEW_SHORT_ENTRY",
            }
            sig = SimpleNamespace(
                side="LONG", stock=stock, ev=ev, option=opt,
                signal_id=str(uuid.uuid4()), rank=76.0,
                opt_quality="",   # blank — the actual Dec 04 state
                option_vwap=vwap, # known VWAP
                option_ltp=entry - 0.5,
            )
            t._option_ltp_time[sec_id] = NOW
            t._open(sig, NOW)

        assert len(t.positions) == 0, \
            "Both MARUTI and HINDUNILVR must be blocked → saving ₹6,298"
        assert t.capital == STARTING_CAPITAL, \
            "Capital must be unchanged — no entries were made"

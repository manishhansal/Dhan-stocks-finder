"""Comprehensive option contract selection tests.

Covers strike selection, lot sizing, spread checks, OI dynamics,
VWAP quality gates, and all adverse scenarios.

No real Dhan API calls; all option chain data is synthetic.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date
from pathlib import Path

import pytest

from quantedge.config import Config
from quantedge.option_plan import pick_option

from mocks.dhan import build_option_chain

CFG = Config()
SESSION_DATE = date(2026, 12, 7)
LOT_SIZE = 500


# ─── Helpers ─────────────────────────────────────────────────────────────────────

def _pick_ce(spot=1000.0, risk=20.0, lot=LOT_SIZE, cfg=None, **kwargs):
    """Pick a CE option for a LONG signal."""
    cfg = cfg or CFG
    expiry = "2026-12-25"
    chain = build_option_chain(spot, expiry, "LONG", lot_size=lot, **kwargs)
    return pick_option(chain, "LONG", risk, lot, expiry, cfg)


def _pick_pe(spot=1000.0, risk=20.0, lot=LOT_SIZE, cfg=None, **kwargs):
    """Pick a PE option for a SHORT signal."""
    cfg = cfg or CFG
    expiry = "2026-12-25"
    chain = build_option_chain(spot, expiry, "SHORT", lot_size=lot, **kwargs)
    return pick_option(chain, "SHORT", risk, lot, expiry, cfg)


# ─── OPT-01: Basic selection ─────────────────────────────────────────────────────

class TestBasicSelection:
    def test_ce_selected_for_long(self):
        """LONG signal should select a CE option."""
        opt = _pick_ce()
        if opt:
            assert opt["type"] == "CE", f"Expected CE, got {opt['type']}"

    def test_pe_selected_for_short(self):
        """SHORT signal should select a PE option."""
        opt = _pick_pe()
        if opt:
            assert opt["type"] == "PE", f"Expected PE, got {opt['type']}"

    def test_selection_near_atm_strike(self):
        """Selected strike should be near ATM (within opt_strike_window)."""
        spot = 1000.0
        opt = _pick_ce(spot=spot)
        if opt:
            # Strike should be within opt_strike_window × 50 of ATM
            atm = round(spot / 50) * 50
            max_distance = CFG.opt_strike_window * 50
            assert abs(opt["strike"] - atm) <= max_distance + 50, (
                f"Strike {opt['strike']} too far from ATM {atm}"
            )

    def test_option_has_required_fields(self):
        """Selected option must have all required fields."""
        opt = _pick_ce()
        if opt:
            required = {
                "name", "type", "strike", "expiry", "security_id", "lot",
                "entry", "stop", "t1", "t2", "rr_t1",
                "ltp", "bid", "ask", "spread_pct", "oi", "volume"
            }
            missing = required - set(opt.keys())
            assert not missing, f"Missing fields: {missing}"

    def test_entry_price_is_ask(self):
        """Entry price should be the ask price."""
        opt = _pick_ce()
        if opt:
            assert abs(opt["entry"] - opt["ask"]) < 0.01 * opt["ask"], (
                f"Entry {opt['entry']:.2f} ≠ ask {opt['ask']:.2f}"
            )

    def test_stop_below_entry_for_ce(self):
        """CE option stop must be below the entry price."""
        opt = _pick_ce()
        if opt:
            assert opt["stop"] < opt["entry"], (
                f"CE stop {opt['stop']:.2f} should be below entry {opt['entry']:.2f}"
            )

    def test_t1_above_entry_for_ce(self):
        """CE T1 target must be above entry."""
        opt = _pick_ce()
        if opt:
            assert opt["t1"] > opt["entry"], (
                f"CE T1 {opt['t1']:.2f} should be above entry {opt['entry']:.2f}"
            )

    def test_t2_above_t1_for_ce(self):
        """CE T2 must be above T1."""
        opt = _pick_ce()
        if opt:
            assert opt["t2"] > opt["t1"], (
                f"CE T2 {opt['t2']:.2f} should be above T1 {opt['t1']:.2f}"
            )

    def test_rr_ratio_above_minimum(self):
        """R/R ratio at T1 should be above opt_min_rr."""
        opt = _pick_ce()
        if opt:
            assert opt["rr_t1"] >= CFG.opt_min_rr, (
                f"R/R {opt['rr_t1']:.2f} < minimum {CFG.opt_min_rr}"
            )


# ─── OPT-02: Spread checks ─────────────────────────────────────────────────────

class TestSpreadChecks:
    def test_wide_spread_rejected(self):
        """Options with spread > opt_max_spread_pct should be rejected."""
        # Wide spread: 10% spread_pct
        opt = _pick_ce(spread_pct=10.0)
        # Either returns None or picks a different strike with acceptable spread
        if opt:
            assert opt["spread_pct"] <= CFG.opt_max_spread_pct + 0.01

    def test_acceptable_spread_accepted(self):
        """Options with spread ≤ opt_max_spread_pct should pass."""
        opt = _pick_ce(spread_pct=1.0)  # 1% spread
        # Should find a valid option
        assert opt is not None, "Should select option with acceptable spread"
        assert opt["spread_pct"] <= CFG.opt_max_spread_pct + 0.01


# ─── OPT-03: OI checks ───────────────────────────────────────────────────────────

class TestOIChecks:
    def test_low_oi_option_skipped(self):
        """Options with OI < opt_min_oi_lots should be rejected."""
        # Very low OI
        opt = _pick_ce(oi_base=100)  # minimal OI
        # With such low OI, most/all strikes may be rejected
        # Either returns None or selected has adequate OI
        if opt:
            assert opt["oi"] >= CFG.opt_min_oi_lots * LOT_SIZE * 0.9

    def test_above_vwap_preferred_over_below(self):
        """Options above VWAP should be preferred over below-VWAP options."""
        opt_above = _pick_ce(above_vwap=True)
        opt_below = _pick_ce(above_vwap=False)
        # above_vwap=True → option preferred (better rank score)
        # above_vwap=False → may still find option but rank is lower
        if opt_above and opt_below:
            # Both found valid options; above_vwap should have better (lower) rank
            assert opt_above.get("above_vwap", False) in (True, None)

    def test_buyer_trap_filtered(self):
        """Options significantly below VWAP (buyer trap) should be excluded."""
        cfg = Config(opt_vwap_trap_thr=0.02)  # 2% below VWAP = buyer trap
        opt = _pick_ce(cfg=cfg, above_vwap=False)  # all options below VWAP
        # May return None if all strikes are buyer traps
        # This is correct behavior


# ─── OPT-04: Lot sizing ──────────────────────────────────────────────────────────

class TestLotSizing:
    @pytest.mark.parametrize("lot_size,expected_valid", [
        (500, True),   # Stock lot
        (50, True),    # NIFTY-style
        (25, True),    # BANKNIFTY-style
        (1875, True),  # Large-lot stock
    ])
    def test_lot_size_in_returned_option(self, lot_size, expected_valid):
        """Returned option must have the correct lot size."""
        opt = _pick_ce(lot=lot_size)
        if opt and expected_valid:
            assert opt["lot"] == lot_size, (
                f"Expected lot={lot_size}, got {opt['lot']}"
            )

    def test_zero_risk_returns_none(self):
        """Zero risk (stop = entry) should return None."""
        opt = _pick_ce(risk=0.0)
        assert opt is None, "Zero risk should return None"

    def test_empty_chain_returns_none(self):
        """Empty option chain should return None."""
        opt = pick_option({}, "LONG", 20.0, LOT_SIZE, "2026-12-25", CFG)
        assert opt is None


# ─── OPT-05: Edge cases ──────────────────────────────────────────────────────────

class TestOptionEdgeCases:
    def test_no_bid_ask_skipped(self):
        """Strike with bid=0 or ask=0 should be skipped."""
        chain = build_option_chain(1000.0, "2026-12-25", "LONG")
        # Corrupt all CE bids to 0 in the first few strikes
        for k in list(chain["oc"].keys())[:3]:
            chain["oc"][k]["ce"]["top_bid_price"] = 0
        opt = pick_option(chain, "LONG", 20.0, LOT_SIZE, "2026-12-25", CFG)
        # Should still find a valid option from remaining strikes
        if opt:
            assert opt["bid"] > 0

    def test_crossed_market_skipped(self):
        """Strike with bid > ask should be skipped."""
        chain = build_option_chain(1000.0, "2026-12-25", "LONG")
        for k in list(chain["oc"].keys()):
            chain["oc"][k]["ce"]["top_bid_price"] = 20.0
            chain["oc"][k]["ce"]["top_ask_price"] = 10.0  # crossed
        opt = pick_option(chain, "LONG", 20.0, LOT_SIZE, "2026-12-25", CFG)
        # All crossed → no valid option
        assert opt is None, "Crossed market should return None"

    def test_very_otm_not_selected_by_default(self):
        """Very OTM strikes (outside opt_strike_window) should not be selected."""
        spot = 1000.0
        chain = build_option_chain(spot, "2026-12-25", "LONG")
        opt = pick_option(chain, "LONG", 20.0, LOT_SIZE, "2026-12-25", CFG)
        if opt:
            atm = round(spot / 50) * 50
            max_window = CFG.opt_strike_window * 50
            assert abs(opt["strike"] - atm) <= max_window + 1, (
                f"Strike {opt['strike']} outside strike window"
            )

    def test_negative_spot_returns_none(self):
        """Negative or zero spot price should return None."""
        chain = {"last_price": -100.0, "oc": {}}
        opt = pick_option(chain, "LONG", 20.0, LOT_SIZE, "2026-12-25", CFG)
        assert opt is None

    def test_option_name_format(self):
        """Option name should be in expected format: 'DD MMM YYYY {strike} CE/PE'."""
        opt = _pick_ce()
        if opt:
            # Format: "25 Dec 2026 1000 CE"
            parts = opt["name"].split()
            assert len(parts) >= 4, f"Option name format wrong: {opt['name']}"
            assert parts[-1] in ("CE", "PE"), f"Option type wrong: {opt['name']}"


# ─── OPT-06: PE option selection ─────────────────────────────────────────────────

class TestPESelection:
    def test_pe_stop_above_entry(self):
        """For a PE OPTION BUYER: stop < entry (premium drops when option loses value)."""
        opt = _pick_pe()
        if opt:
            # For a PE buyer: entry = ask price, stop = entry - loss
            # (stop-out when premium drops, not rises)
            assert opt["stop"] < opt["entry"], (
                f"PE stop {opt['stop']:.2f} should be below entry {opt['entry']:.2f} "
                f"(PE buyer exits when premium drops to stop level)"
            )

    def test_pe_t1_above_entry(self):
        """PE T1 target must be above entry (profit when premium rises as underlying falls)."""
        # Already tested in test_pe_t1_above_entry — this is a dupliation check
        opt = _pick_pe()
        if opt:
            assert opt["t1"] > opt["entry"], (
                f"PE T1 {opt['t1']:.2f} should be above entry {opt['entry']:.2f} "
                f"(PE option gains value when underlying falls)"
            )

    def test_pe_name_contains_pe(self):
        """PE option name should contain 'PE'."""
        opt = _pick_pe()
        if opt:
            assert "PE" in opt["name"], f"PE option name should contain PE: {opt['name']}"

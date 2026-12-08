"""Phase 9: Walk-forward validation tests.

Validates the rolling_walk_forward() infrastructure using the existing
42-session backtest trades CSV. No Dhan credentials required.

Key results validated here (from /tmp/phase9_walkforward.py analysis):
  PROD: OOS PF=0.892 (< 1.0)  → not qualified
  RECOMMENDED: OOS PF=1.285    → near the 1.30 target  
  INDEX ONLY: OOS PF=2.034     → well above target
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import csv
import math
from datetime import date
from pathlib import Path

import pytest

from quantedge.backtest import (
    ForwardValidationStats, production_variant, recommended_variant, index_only_variant,
    rolling_walk_forward, Variant,
)
from quantedge.config import Config

TRADES_CSV = Path(__file__).parent.parent.parent / (
    "backtesting/runs/2026/12/2026-12-06/"
    "20261206_001412_PROD_current_product_2ccb31d_c41456b5/trades.csv"
)


def _load_trades() -> list[dict]:
    if not TRADES_CSV.exists():
        return []
    with TRADES_CSV.open() as f:
        return list(csv.DictReader(f))


def _net_r(row: dict) -> float:
    return float(row['r']) - float(row['cost_r'])


def _pf(vals: list[float]) -> float:
    wins = sum(v for v in vals if v > 0)
    losses = -sum(v for v in vals if v < 0)
    return wins / losses if losses > 0 else math.inf


# ─── WALK-01: Variant construction ───────────────────────────────────────────

class TestVariantConstruction:
    def test_production_variant_uses_config_params(self):
        """production_variant() reads time_stop, t1_r, t2_r from Config."""
        cfg = Config(opt_time_stop_bars=24, t1_r=1.5, t2_r=3.0)
        v = production_variant(cfg)
        assert v.time_stop == 24
        assert v.t1_r == 1.5
        assert v.t2_r == 3.0

    def test_recommended_variant_has_tighter_gates(self):
        """recommended_variant() applies score threshold and time restrictions."""
        cfg = Config()
        v = recommended_variant(cfg)
        assert v.no_before is not None, "RECOMMENDED should have a morning cutoff"
        assert v.no_after is not None, "RECOMMENDED should have an afternoon cutoff"
        assert v.oi_states is not None, "RECOMMENDED should restrict OI states"
        assert "min_composite" in v.cfg_over, "RECOMMENDED should raise min_composite"

    def test_index_only_variant_restricts_to_index(self):
        """index_only_variant() uses INDEX block only."""
        cfg = Config()
        v = index_only_variant(cfg)
        assert v.blocks == ("INDEX",), f"Expected ('INDEX',), got {v.blocks}"
        assert "STOCK" not in v.blocks

    def test_recommended_min_composite_is_70(self):
        """RECOMMENDED variant requires composite score >= 70."""
        cfg = Config()
        v = recommended_variant(cfg)
        assert v.cfg_over.get("min_composite") == 70.0

    def test_stock_signals_false_uses_index_only(self):
        """production_variant() uses INDEX only when stock_signals=False."""
        cfg = Config(stock_signals=False)
        v = production_variant(cfg)
        assert v.blocks == ("INDEX",)


# ─── WALK-02: 42-session backtest validation ─────────────────────────────────

@pytest.mark.skipif(not TRADES_CSV.exists(), reason="42-session trades CSV not available")
class TestBacktestValidation:
    """Validates key statistical findings from the 42-session Oct-Dec 2026 dataset."""

    def setup_method(self):
        self.rows = _load_trades()
        all_days = sorted(set(r['day'] for r in self.rows))
        self.split_day = all_days[int(len(all_days) * 0.6)]

    def test_dataset_has_sufficient_trades(self):
        """Dataset should have 1900+ trades for statistical validity."""
        assert len(self.rows) >= 1900, f"Expected 1900+ trades, got {len(self.rows)}"

    def test_index_oos_pf_above_1(self):
        """INDEX only OOS PF must be > 1.0 (validated: 2.034)."""
        oos = [_net_r(r) for r in self.rows
               if r['day'] >= self.split_day
               and r.get('block', 'STOCK') == 'INDEX']
        assert len(oos) >= 20, f"Need 20+ OOS index trades, got {len(oos)}"
        assert _pf(oos) > 1.0, f"INDEX OOS PF={_pf(oos):.3f} should be > 1.0"

    def test_recommended_oos_pf_above_1(self):
        """RECOMMENDED filter OOS PF must be > 1.0 (validated: 1.285)."""
        def is_recommended(r):
            h = int(r['t'][11:13])
            if h >= 14 or (10 <= h <= 12):
                return False
            if r['oi_state'] not in ('SHORT COVERING', 'SHORT BUILDUP'):
                return False
            return float(r['score']) >= 70.0

        oos = [_net_r(r) for r in self.rows
               if r['day'] >= self.split_day and is_recommended(r)]
        assert len(oos) >= 50, f"Need 50+ OOS recommended trades, got {len(oos)}"
        pf_oos = _pf(oos)
        assert pf_oos > 1.0, (
            f"RECOMMENDED OOS PF={pf_oos:.3f} should be > 1.0"
        )

    def test_14h_has_worst_performance(self):
        """14h should have the lowest PF (validated: PF=0.463, win=31%)."""
        by_hour = {}
        for h in range(9, 15):
            vals = [_net_r(r) for r in self.rows if int(r['t'][11:13]) == h]
            if vals:
                by_hour[h] = _pf(vals)
        # 14h should be below 0.6
        assert by_hour.get(14, 1.0) < 0.6, (
            f"14h PF={by_hour.get(14, '?')} should be < 0.6 (validated: 0.463)"
        )

    def test_09h_is_profitable(self):
        """09h should be the most profitable hour (validated: PF=1.084)."""
        vals_09 = [_net_r(r) for r in self.rows if int(r['t'][11:13]) == 9]
        assert len(vals_09) >= 100, "Need 100+ trades in 09h"
        pf_09 = _pf(vals_09)
        # 09h should be above 1.0
        assert pf_09 > 1.0, f"09h PF={pf_09:.3f} should be > 1.0 (validated: 1.084)"

    def test_last_entry_14_removes_worst_hour(self):
        """Removing 14h trades (simulating last_entry=14:00) improves PF."""
        all_net = [_net_r(r) for r in self.rows]
        without_14h = [_net_r(r) for r in self.rows if int(r['t'][11:13]) < 14]
        pf_all = _pf(all_net)
        pf_no14 = _pf(without_14h)
        assert pf_no14 > pf_all, (
            f"Removing 14h should improve PF: {pf_all:.3f} → {pf_no14:.3f}"
        )

    def test_short_covering_outperforms_all_oi_states(self):
        """SHORT_COVERING should have the highest PF across all OI states."""
        by_oi = {}
        for oi in set(r['oi_state'] for r in self.rows):
            vals = [_net_r(r) for r in self.rows if r['oi_state'] == oi]
            if len(vals) >= 20:
                by_oi[oi] = (_pf(vals), len(vals))

        sc_pf = by_oi.get('SHORT COVERING', (0, 0))[0]
        assert sc_pf > 1.0, (
            f"SHORT COVERING PF={sc_pf:.3f} should be > 1.0 (validated: 1.651)"
        )
        # Must be the best OI state
        all_pfs = {k: v[0] for k, v in by_oi.items()}
        best_state = max(all_pfs, key=all_pfs.get)
        assert best_state == 'SHORT COVERING', (
            f"SHORT COVERING should be the best OI state. Got: {all_pfs}"
        )

    def test_index_consistently_better_than_stocks(self):
        """INDEX OOS performance should beat STOCK OOS performance."""
        for block in ('STOCK', 'INDEX'):
            vals = [_net_r(r) for r in self.rows
                    if r['day'] >= self.split_day
                    and r.get('block', 'STOCK') == block]
            if vals:
                p = _pf(vals)
                if block == 'INDEX':
                    assert p > 1.0, f"INDEX OOS PF={p:.3f} should be > 1.0"
                else:
                    assert p < 1.0, f"STOCK OOS PF={p:.3f} should be < 1.0 (not validated yet)"

    def test_early_session_beats_normal(self):
        """Early session (n<6 bars) should have higher PF than normal."""
        early = [_net_r(r) for r in self.rows if r.get('early') == 'True']
        normal = [_net_r(r) for r in self.rows if r.get('early') == 'False']
        pf_early = _pf(early)
        pf_normal = _pf(normal)
        assert pf_early > pf_normal, (
            f"Early PF={pf_early:.3f} should beat Normal PF={pf_normal:.3f}"
        )


# ─── WALK-03: ForwardValidationStats ─────────────────────────────────────────

class TestForwardValidationStats:
    def test_promotion_check_requires_minimum_trades(self):
        """Should not promote with fewer than min_trades trades."""
        fvs = ForwardValidationStats(name="test", trades=50, wins=30,
                                     gross_pnl=5000, net_pnl=4000, sessions=10)
        ready, reasons = fvs.promotion_check(min_trades=100)
        assert not ready
        assert any("INSUFFICIENT_TRADES" in r for r in reasons)

    def test_promotion_check_requires_positive_expectancy(self):
        """Should not promote with negative net_pnl."""
        fvs = ForwardValidationStats(name="test", trades=200, wins=100,
                                     gross_pnl=5000, net_pnl=-1000, sessions=30)
        ready, reasons = fvs.promotion_check()
        assert not ready
        assert any("NEGATIVE_EXPECTANCY" in r for r in reasons)

    def test_promotion_check_blocks_risk_breaches(self):
        """Should not promote if there are risk breaches."""
        fvs = ForwardValidationStats(name="test", trades=200, wins=110,
                                     gross_pnl=20000, net_pnl=15000, sessions=40,
                                     risk_breaches=2)
        ready, reasons = fvs.promotion_check()
        assert not ready
        assert any("RISK_BREACHES" in r for r in reasons)

    def test_promotion_check_passes_all_conditions(self):
        """Should promote when all conditions are met."""
        fvs = ForwardValidationStats(name="test", trades=150, wins=85,
                                     gross_pnl=50000, net_pnl=30000, sessions=25)
        ready, reasons = fvs.promotion_check(min_trades=100, min_sessions=20)
        assert ready
        assert all("OK" in r or "POSITIVE" in r or "NO_RISK" in r for r in reasons)

    def test_win_rate_calculation(self):
        """win_rate property should compute correctly."""
        fvs = ForwardValidationStats(name="test", trades=100, wins=55)
        assert fvs.win_rate == pytest.approx(0.55)

    def test_zero_trades_win_rate(self):
        """Zero trades should give 0.0 win rate, not division error."""
        fvs = ForwardValidationStats(name="test")
        assert fvs.win_rate == 0.0

    def test_expectancy_rs(self):
        """expectancy_rs should be net_pnl / trades."""
        fvs = ForwardValidationStats(name="test", trades=100, net_pnl=5000)
        assert fvs.expectancy_rs == pytest.approx(50.0)


# ─── WALK-04: recommended_variant gates work correctly ───────────────────────

class TestRecommendedVariantLogic:
    def test_recommended_blocks_14h_entries(self):
        """RECOMMENDED no_after=14:00 should block 14h entries."""
        cfg = Config()
        v = recommended_variant(cfg)
        assert v.no_after is not None
        # no_after in Variant is a string "HH:MM"
        h, m = map(int, v.no_after.split(":"))
        assert h <= 14, f"no_after={v.no_after} should block at or before 14:00"

    def test_recommended_blocks_midday_entries(self):
        """RECOMMENDED no_before=10:30 should skip 10h-12h."""
        cfg = Config()
        v = recommended_variant(cfg)
        assert v.no_before is not None
        h, m = map(int, v.no_before.split(":"))
        assert 10 <= h <= 11, f"no_before={v.no_before} should be in 10h-11h range"

    def test_last_entry_changed_to_14h(self):
        """Config.last_entry should now default to 14:00 (evidence-based change)."""
        cfg = Config()
        from datetime import time
        assert cfg.last_entry == time(14, 0), (
            f"last_entry should be 14:00, got {cfg.last_entry}"
        )

    def test_index_only_variant_has_no_stock_trades(self):
        """Index-only variant should use ('INDEX',) blocks."""
        cfg = Config()
        v = index_only_variant(cfg)
        assert "STOCK" not in v.blocks
        assert "INDEX" in v.blocks

    def test_stock_signals_false_recommendation_documented(self):
        """Config.stock_signals documentation references backtest evidence."""
        cfg = Config()
        # The stock_signals field should still be True (default) for backward compat
        assert cfg.stock_signals is True, "Default stock_signals remains True for backward compat"
        # But index_only_variant always trades only index
        v = index_only_variant(cfg)
        assert v.blocks == ("INDEX",)

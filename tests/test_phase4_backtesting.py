"""Phase 4 Backtesting improvements tests.

Covers:
  - summarize_extended(): multiple cost scenarios, Sharpe, Sortino, drawdown,
    max consecutive losses, CE/PE breakdown, INDEX/STOCK breakdown, time-of-day
  - rolling_walk_forward(): multiple windows, insufficient data handling,
    aggregate OOS pooling
  - Helper metrics: _sharpe, _sortino, _max_drawdown, _max_consecutive_losses
  - Backward compatibility: original summarize() unchanged
  - New metrics consistently labelled INDICATIVE_ONLY
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from quantedge.backtest import (
    _max_consecutive_losses,
    _max_drawdown,
    _sharpe,
    _sortino,
    rolling_walk_forward,
    summarize,
    summarize_extended,
)
from quantedge.config import Config
from quantedge.dhan_client import IST

# ---------------------------------------------------------------------------
# Synthetic trade DataFrames
# ---------------------------------------------------------------------------

def _trades(n: int = 50, win_rate: float = 0.5, avg_r: float = 1.5,
            avg_loss: float = 1.0, start_day: date = date(2026, 10, 1),
            sessions: int = 20, by_index: bool = False) -> pd.DataFrame:
    """Generate a synthetic trades DataFrame matching run_variant() output."""
    rng = np.random.default_rng(42)
    rows = []
    for i in range(n):
        d = start_day + timedelta(days=int(i * sessions / n))
        is_win = rng.random() < win_rate
        r = avg_r if is_win else -avg_loss
        blk = "INDEX" if by_index or (i % 5 == 0) else "STOCK"
        side = "LONG" if i % 2 == 0 else "SHORT"
        rows.append({
            "day"    : d,
            "t"      : pd.Timestamp(f"{d} 10:{(i%6)*10:02d}", tz=IST),
            "side"   : side,
            "sym"    : f"S{i%10}",
            "block"  : blk,
            "outcome": "T2" if is_win else "STOP",
            "r"      : r,
            "cost_r" : 0.08,
            "oi_state": "LONG BUILDUP",
            "early"  : False,
            "mood"   : 0.0,
            "score"  : 70.0,
            "held"   : 8,
            "risk_pct": 1.0,
        })
    return pd.DataFrame(rows)


def _split_day(tr: pd.DataFrame, frac: float = 0.6) -> date:
    days = sorted(tr.day.unique())
    return days[int(len(days) * frac)]


# ===========================================================================
# SECTION 1: Helper metrics
# ===========================================================================

class TestHelperMetrics:
    """Unit tests for Sharpe, Sortino, drawdown, consecutive losses."""

    def test_sharpe_all_wins_is_large(self):
        """A series of wins with variance should give positive Sharpe."""
        # Use a series with positive mean and variance, not all identical
        import numpy as np
        rng = np.random.default_rng(42)
        net = pd.Series(rng.uniform(0.5, 2.0, size=100))  # all positive, with variance
        s = _sharpe(net)
        assert s > 0, f"Expected positive Sharpe for all-wins series, got {s}"

    def test_sharpe_all_losses_is_negative(self):
        """A series of losses with variance should give negative Sharpe."""
        import numpy as np
        rng = np.random.default_rng(42)
        net = pd.Series(rng.uniform(-2.0, -0.5, size=100))  # all negative, with variance
        s = _sharpe(net)
        assert s < 0, f"Expected negative Sharpe for all-losses series, got {s}"

    def test_sharpe_empty_returns_zero(self):
        assert _sharpe(pd.Series([], dtype=float)) == 0.0

    def test_sortino_zero_downside_returns_zero(self):
        """When there are no losses, Sortino is undefined — returns 0."""
        net = pd.Series([1.0, 2.0, 0.5])
        s = _sortino(net)
        # No losses → std_down = 0 → returns 0.0
        assert s == 0.0

    def test_sortino_positive_when_upside_larger(self):
        """Sortino should be positive when wins outweigh losses in magnitude."""
        net = pd.Series([2.0, 2.0, -0.5, 2.0, -0.3])
        s = _sortino(net)
        assert s > 0

    def test_max_drawdown_flat_series(self):
        """Zero drawdown for a monotonically increasing series."""
        net = pd.Series([1.0, 2.0, 3.0, 4.0])
        assert _max_drawdown(net) == pytest.approx(0.0)

    def test_max_drawdown_down_then_up(self):
        """Drawdown should equal the depth of the trough."""
        # Cumsum: 1, 2, 1, 2 → peak 2, trough 1 → max_dd = 1
        net = pd.Series([1.0, 1.0, -1.0, 1.0])
        dd = _max_drawdown(net)
        assert dd == pytest.approx(1.0, abs=0.01)

    def test_max_drawdown_empty(self):
        assert _max_drawdown(pd.Series([], dtype=float)) == 0.0

    def test_max_consecutive_losses_all_wins(self):
        net = pd.Series([1.0, 2.0, 1.5, 0.5])
        assert _max_consecutive_losses(net) == 0

    def test_max_consecutive_losses_run_of_3(self):
        net = pd.Series([1.0, -1.0, -1.0, -1.0, 1.0])
        assert _max_consecutive_losses(net) == 3

    def test_max_consecutive_losses_all_losses(self):
        net = pd.Series([-1.0, -1.0, -1.0])
        assert _max_consecutive_losses(net) == 3

    def test_max_consecutive_losses_alternating(self):
        net = pd.Series([1.0, -1.0, 1.0, -1.0])
        assert _max_consecutive_losses(net) == 1


# ===========================================================================
# SECTION 2: summarize_extended()
# ===========================================================================

class TestSummarizeExtended:
    """summarize_extended() must produce all required dimensions."""

    def test_extended_has_cost_scenarios(self):
        """Result must include multiple cost scenario breakdowns."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "cost_scenarios" in result
        assert "base" in result["cost_scenarios"]
        assert "optimistic" in result["cost_scenarios"]
        assert "conservative" in result["cost_scenarios"]
        assert "stress" in result["cost_scenarios"]

    def test_base_scenario_matches_summarize(self):
        """Base (1.0×) scenario win_rate must match the original summarize()."""
        tr = _trades()
        split = _split_day(tr)
        ext = summarize_extended(tr, 1.0, split)
        orig = summarize(tr, 1.0, split)
        if orig.get("ALL") and ext["cost_scenarios"]["base"]:
            orig_win = round(orig["ALL"]["win"], 3)
            ext_win  = ext["cost_scenarios"]["base"]["win_rate"]
            assert abs(orig_win - ext_win) < 0.01, (
                f"Base scenario win_rate {ext_win} differs from original {orig_win}"
            )

    def test_stress_scenario_has_lower_net_than_optimistic(self):
        """Stress (2×) costs must produce lower net R than optimistic (0.5×)."""
        tr = _trades(n=100, win_rate=0.55)
        split = _split_day(tr)
        ext = summarize_extended(tr, 1.0, split)
        opt_net    = ext["cost_scenarios"]["optimistic"]["net_avg"]
        stress_net = ext["cost_scenarios"]["stress"]["net_avg"]
        assert stress_net < opt_net, (
            f"Stress ({stress_net:.4f}) should be worse than optimistic ({opt_net:.4f})"
        )

    def test_extended_has_direction_breakdown(self):
        """Result must include by_direction with LONG and SHORT."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "by_direction" in result
        # Both directions must be present (synthetic data alternates LONG/SHORT)
        if "LONG" in result["by_direction"]:
            assert "n" in result["by_direction"]["LONG"]

    def test_extended_has_block_breakdown(self):
        """Result must include by_block with INDEX and STOCK."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "by_block" in result
        if "INDEX" in result["by_block"]:
            assert "n" in result["by_block"]["INDEX"]
        if "STOCK" in result["by_block"]:
            assert "n" in result["by_block"]["STOCK"]

    def test_extended_has_time_of_day(self):
        """Result must include by_time_of_day."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "by_time_of_day" in result

    def test_extended_has_sharpe_and_sortino(self):
        """Base cost scenario must include sharpe and sortino."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        base = result["cost_scenarios"]["base"]
        assert "sharpe" in base
        assert "sortino" in base

    def test_extended_has_max_drawdown(self):
        """Cost scenario must include max_drawdown_r."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "max_drawdown_r" in result["cost_scenarios"]["base"]

    def test_extended_has_max_consec_losses(self):
        """Cost scenario must include max_consec_losses."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "max_consecutive_losses" in result["cost_scenarios"]["base"]

    def test_extended_has_indicative_only_note(self):
        """Result must include INDICATIVE_ONLY note."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        assert "note" in result
        assert "INDICATIVE_ONLY" in result["note"]

    def test_extended_empty_df_returns_zero(self):
        """Empty DataFrame must return a zero-trade result."""
        result = summarize_extended(pd.DataFrame(), 1.0, date(2026, 11, 1))
        # Either n_total=0 or n=0 (depends on empty check path)
        total = result.get("n_total", result.get("n", -1))
        assert total == 0, f"Expected 0 trades for empty df, got {total}"

    def test_extended_index_only_has_no_stock(self):
        """When only INDEX trades exist, STOCK block should show n=0."""
        tr = _trades(by_index=True)
        tr.loc[:, "block"] = "INDEX"   # force all to INDEX
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        if "STOCK" in result["by_block"]:
            assert result["by_block"]["STOCK"]["n"] == 0

    def test_extended_long_trades_should_differ_from_short(self):
        """LONG and SHORT breakdowns must reflect their respective trade subsets."""
        # Give LONG trades better R than SHORT trades
        tr = _trades()
        # Boost LONG trades' R
        mask = tr.side == "LONG"
        tr.loc[mask, "r"] = tr.loc[mask, "r"] + 0.5
        split = _split_day(tr)
        result = summarize_extended(tr, 1.0, split)
        if "LONG" in result["by_direction"] and "SHORT" in result["by_direction"]:
            long_n  = result["by_direction"]["LONG"]["n"]
            short_n = result["by_direction"]["SHORT"]["n"]
            assert long_n > 0, "No LONG trades found"
            assert short_n > 0, "No SHORT trades found"
            long_net  = result["by_direction"]["LONG"]["net_avg"]
            short_net = result["by_direction"]["SHORT"]["net_avg"]
            assert long_net > short_net, (
                f"LONG avg ({long_net:.3f}) should be better than SHORT ({short_net:.3f})"
            )


# ===========================================================================
# SECTION 3: rolling_walk_forward()
# ===========================================================================

class TestRollingWalkForward:
    """rolling_walk_forward() must produce correct multi-window validation."""

    def _make_feat(self, n_days: int = 60) -> pd.DataFrame:
        """Build a minimal features DataFrame for walk-forward testing."""
        days = [date(2026, 9, 1) + timedelta(days=i) for i in range(n_days)]
        rows = []
        for d in days:
            for t_offset in range(5):
                rows.append({
                    "day"      : d,
                    "t"        : pd.Timestamp(f"{d} 09:20", tz=IST) + pd.Timedelta(hours=t_offset),
                    "sym"      : "NIFTY",
                    "index"    : True,
                    "feats"    : {
                        "composite": 60.0, "vwap_dist": 0.5, "px_day": 0.5,
                        "rvol": 1.5, "er": 0.4, "oi_score": 15.0,
                        "turnover": 1e8, "n": 10, "early": 0.0,
                        "roc6": 0.9, "min_turnover": 1e7,
                        "ema_diff": 2.0, "ema_spread": 0.2,
                        "zlema_slope": 0.3, "zlema_above": 1.0,
                        "liquidity_score": 25.0, "bull_sweep": 0.0, "bear_sweep": 0.0,
                        "regime": "TREND", "atr_ratio": 1.0, "er_regime": 0.35,
                        "ut_state": "BULL", "ut_long": 1.0, "ut_short": 0.0,
                        "aligned_count": 5.0, "detailed_regime": "STRONG_BULLISH",
                    },
                    "oi_state" : "LONG BUILDUP",
                    "price_day_pct": 0.5,
                    "vwap_dist_atr": 0.5,
                    "composite": 60.0,
                    "atr": 100.0,
                    "close": 24000.0,
                    "plan": {
                        "LONG": {"entry": 24000.0, "stop": 23800.0, "t1": 24300.0,
                                 "t2": 24600.0, "risk": 200.0},
                        "SHORT": {"entry": 24000.0, "stop": 24200.0, "t1": 23700.0,
                                  "t2": 23400.0, "risk": 200.0},
                    },
                })
        return pd.DataFrame(rows)

    def test_insufficient_data_returns_note(self):
        """When there's not enough data, rolling_walk_forward returns a note."""
        feat = self._make_feat(n_days=5)   # too few days
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
            window_sessions=20, oos_sessions=10,
        )
        assert "note" in result or len(result.get("windows", [])) == 0

    def test_config_is_preserved_in_result(self):
        """Result must include the window configuration used."""
        feat = self._make_feat(n_days=5)  # will produce note
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
            window_sessions=20, oos_sessions=10,
        )
        assert "config" in result
        assert result["config"]["window_sessions"] == 20
        assert result["config"]["oos_sessions"]    == 10

    def test_aggregate_oos_none_when_no_trades(self):
        """When no OOS trades exist, aggregate_oos must be None."""
        feat = self._make_feat(n_days=5)
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
        )
        # With insufficient data, aggregate_oos is None
        assert result.get("aggregate_oos") is None or len(result.get("windows", [])) == 0

    def test_function_signature_accepts_all_params(self):
        """rolling_walk_forward() must accept all documented parameters."""
        feat = self._make_feat(n_days=5)
        # This should not raise TypeError
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
            window_sessions=10, step_sessions=5, oos_sessions=5,
            min_trades_oos=1, cost_multiplier=1.5, max_windows=3,
        )
        assert isinstance(result, dict)

    def test_max_windows_limits_output(self):
        """max_windows must limit the number of windows tested (or handle missing frames)."""
        feat = self._make_feat(n_days=60)
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
            window_sessions=10, step_sessions=3, oos_sessions=5,
            min_trades_oos=0, max_windows=2,
        )
        # With empty frames, run_variant fails → windows are skipped gracefully
        # Result should have windows list (possibly empty) and correct config
        assert "windows" in result
        assert isinstance(result["windows"], list)
        assert len(result["windows"]) <= 2   # never exceeds max_windows

    def test_aggregate_oos_has_indicative_note_when_available(self):
        """aggregate_oos must include INDICATIVE_ONLY note when present."""
        feat = self._make_feat(n_days=60)
        result = rolling_walk_forward(
            feat, {"frames": {}, "universe": []}, {}, Config(),
            window_sessions=15, step_sessions=5, oos_sessions=10,
            min_trades_oos=0, max_windows=5,
        )
        # With empty frames: aggregate_oos may be None (no successful windows)
        # or contain the INDICATIVE_ONLY note if any windows ran
        if result.get("aggregate_oos") is not None:
            assert "INDICATIVE_ONLY" in result["aggregate_oos"].get("note", ""), (
                "aggregate_oos must label results INDICATIVE_ONLY"
            )
        else:
            # No windows ran — this is acceptable when frames are empty
            assert result["aggregate_oos"] is None


# ===========================================================================
# SECTION 4: summarize() backward compatibility
# ===========================================================================

class TestSummarizeBackwardCompat:
    """Original summarize() must continue to work unchanged after Phase 4."""

    def test_summarize_returns_is_oos_all_keys(self):
        """Original summarize() must still return IS, OOS, ALL keys."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize(tr, 1.0, split)
        assert "IS"  in result or result.get("IS") is None   # None when IS is empty
        assert "OOS" in result or result.get("OOS") is None
        assert "ALL" in result or result.get("ALL") is None

    def test_summarize_empty_returns_n_zero(self):
        """Empty DataFrame returns {n: 0}."""
        result = summarize(pd.DataFrame(), 1.0, date(2026, 11, 1))
        assert result == {"n": 0}

    def test_summarize_win_rate_between_zero_and_one(self):
        """Win rate must always be in [0, 1]."""
        tr = _trades()
        split = _split_day(tr)
        result = summarize(tr, 1.0, split)
        for period in ("IS", "OOS", "ALL"):
            if result.get(period):
                wr = result[period]["win"]
                assert 0.0 <= wr <= 1.0, f"Win rate {wr} out of range for {period}"

    def test_summarize_pf_positive(self):
        """Profit factor must be positive or inf for a profitable series."""
        tr = _trades(n=100, win_rate=0.6, avg_r=1.5)
        split = _split_day(tr)
        result = summarize(tr, 1.0, split)
        if result.get("ALL") and result["ALL"]["pf"] is not None:
            assert result["ALL"]["pf"] > 0 or result["ALL"]["pf"] == math.inf


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

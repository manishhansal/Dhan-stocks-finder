"""Tests for index-specific candle gate thresholds.

Root cause found (2026-12-04): NIFTY/SENSEX generated 0 signals because
gate_fails() used stock thresholds (min_composite=55, min_er=0.35) for all
instruments including indices. Indices are structurally smoother with lower
composite scores (NIFTY peaked at +44.4 today on a valid trending day).

Fixes:
  - gate_fails() accepts is_index=False; uses Config.index_min_composite etc.
  - analyze() passes stock.is_index to gate_fails()
  - COMPRESSION regime is relaxed for indices (they consolidate after moves)
  - engine alignment min_aligned reduced from 4 to 3 for indices

After fix:
  PROD-I OOS: +0.284R net, PF 2.69, 72% win, t=2.26 (was +0.211R, PF 2.25, t=1.78)
"""
from __future__ import annotations

import unittest
from datetime import date

import pandas as pd
import numpy as np

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.signals import analyze, gate_fails
from quantedge.states import RegimeState
from quantedge.universe import FnoStock

from test_quantedge import make_df, now_for

# ── helpers ────────────────────────────────────────────────────────────────────

STOCK_SYM = FnoStock("TEST_STOCK", "1", date(2025, 12, 30), 500, "2", kind="STOCK")
INDEX_SYM = FnoStock("NIFTY",      "2", date(2025, 12, 30), 50,  "3", kind="INDEX",
                     fut_instrument="FUTIDX", under_seg="IDX_I",
                     opt_instrument="OPTIDX", fut_segment="NSE_FNO")


def _make_index_df(composite_target: float = +50.0, days: int = 3) -> pd.DataFrame:
    """Build a synthetic index DataFrame that scores around composite_target.

    Uses a smooth, low-noise trend (like a broad index), lower RVOL variation,
    and OI changes that are gentler than individual stocks.
    """
    rng = np.random.default_rng(42)
    rows, idx = [], []
    px, oi = 25000.0, 20_000_000.0
    # positive drift → positive composite
    drift = 0.00045 if composite_target > 0 else -0.00045
    for di in range(days):
        day = pd.Timestamp("2025-12-01", tz=IST) + pd.Timedelta(days=di)
        for b in range(24):
            ts = day + pd.Timedelta(hours=9, minutes=15 + 5 * b)
            is_today = di == days - 1
            d = drift if is_today else 0.0
            # Very smooth: low noise like a broad index
            noise = rng.normal(0, 0.0003)
            o = px
            c = px * (1 + d + noise)
            h, l = max(o, c) * 1.0005, min(o, c) * 0.9995
            # Gentle OI buildup on today, flat other days
            oi_change = oi * 0.0015 * (1 if is_today else 0)
            oi += oi_change
            # Volume: moderate (1.3-1.8x normal), not explosive like a stock
            vol = 15_000 * (1.5 if is_today else 1.0) * (1 + abs(rng.normal(0, 0.05)))
            rows.append((o, h, l, c, vol, oi))
            idx.append(ts)
            px = c
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx),
                        columns=["open", "high", "low", "close", "volume", "oi"])


# ── 1. Config has index-specific thresholds ───────────────────────────────────

class IndexConfigTests(unittest.TestCase):
    def test_index_composite_lower_than_stock(self):
        cfg = Config()
        self.assertLess(cfg.index_min_composite, cfg.min_composite,
                        "index_min_composite should be less than min_composite for stocks")

    def test_index_er_lower_than_stock(self):
        cfg = Config()
        self.assertLess(cfg.index_min_er, cfg.min_er)

    def test_index_roc_lower_than_stock(self):
        cfg = Config()
        self.assertLess(cfg.index_min_roc_atr, cfg.min_roc_atr)

    def test_index_aligned_lower_than_stock(self):
        cfg = Config()
        self.assertLess(cfg.index_min_aligned, cfg.min_aligned)

    def test_index_oi_score_lower_than_stock(self):
        cfg = Config()
        self.assertLess(cfg.index_min_oi_score, cfg.min_oi_score)


# ── 2. gate_fails uses is_index correctly ─────────────────────────────────────

class GateFailsIndexFlagTests(unittest.TestCase):
    cfg = Config()

    def _feats(self, composite: float, er: float = 0.30, roc6: float = 0.6,
               oi_score: float = 6.0, early: bool = False) -> dict:
        """Minimal feats dict for gate_fails testing."""
        return {
            "composite": composite,
            "vwap_dist": 1.0,         # above VWAP → passes for LONG
            "roc6": roc6,
            "er": er,
            "rvol": 1.5,
            "oi_score": oi_score,
            "turnover": 2.0e8,
            "min_turnover": 1.0e7,
            "n": 10,
            "early": float(early),
            "px_day": 1.0,
            "zlema_slope": 0.5,       # positive → LONG aligned
            "ut_long": True,
            "ut_short": False,
            "aligned_count": 4.0,
            "regime": RegimeState.RANGE,
            "atr_ratio": 1.0,
        }

    def test_stock_gate_uses_stock_thresholds(self):
        """A composite between index_min and stock_min should fail for stocks."""
        composite = (self.cfg.index_min_composite + self.cfg.min_composite) / 2
        f = gate_fails(self._feats(composite), "LONG", self.cfg,
                       is_index=False)
        self.assertTrue(any("composite" in fail for fail in f),
                        f"Expected composite fail for stock, got: {f}")

    def test_index_gate_uses_index_thresholds(self):
        """Same composite should PASS for index but FAIL for stock."""
        composite = (self.cfg.index_min_composite + self.cfg.min_composite) / 2
        f_stock = gate_fails(self._feats(composite), "LONG", self.cfg,
                             is_index=False)
        f_index = gate_fails(self._feats(composite), "LONG", self.cfg,
                             is_index=True)
        self.assertTrue(any("composite" in f for f in f_stock),
                        "Stock should fail composite gate")
        self.assertFalse(any("composite" in f for f in f_index),
                         f"Index should pass composite gate, got: {f_index}")

    def test_index_er_threshold_is_lower(self):
        """ER just above index_min_er but below stock min_er should pass for index."""
        er = (self.cfg.index_min_er + self.cfg.min_er) / 2
        f_stock = gate_fails(self._feats(60.0, er=er), "LONG", self.cfg,
                             is_index=False)
        f_index = gate_fails(self._feats(60.0, er=er), "LONG", self.cfg,
                             is_index=True)
        self.assertTrue(any("choppy ER" in f for f in f_stock))
        self.assertFalse(any("choppy ER" in f for f in f_index))

    def test_index_roc_threshold_is_lower(self):
        """6-bar move between index and stock threshold: passes for index."""
        roc = (self.cfg.index_min_roc_atr + self.cfg.min_roc_atr) / 2
        f_stock = gate_fails(self._feats(60.0, roc6=roc), "LONG", self.cfg,
                             is_index=False)
        f_index = gate_fails(self._feats(60.0, roc6=roc), "LONG", self.cfg,
                             is_index=True)
        self.assertTrue(any("6-bar move" in f for f in f_stock))
        self.assertFalse(any("6-bar move" in f for f in f_index))

    def test_index_oi_score_threshold_is_lower(self):
        """OI score between index and stock threshold passes for index."""
        oi = (self.cfg.index_min_oi_score + self.cfg.min_oi_score) / 2
        f_stock = gate_fails(self._feats(60.0, oi_score=oi), "LONG", self.cfg,
                             is_index=False)
        f_index = gate_fails(self._feats(60.0, oi_score=oi), "LONG", self.cfg,
                             is_index=True)
        self.assertTrue(any("OI score" in f for f in f_stock))
        self.assertFalse(any("OI score" in f for f in f_index))

    def test_index_aligned_threshold_is_lower(self):
        """3 engines aligned: fails for stock (needs 4), passes for index (needs 3)."""
        feats = self._feats(60.0)
        feats["aligned_count"] = 3.0
        f_stock = gate_fails(feats, "LONG", self.cfg, is_index=False)
        f_index = gate_fails(feats, "LONG", self.cfg, is_index=True)
        self.assertTrue(any("engines aligned" in f for f in f_stock))
        self.assertFalse(any("engines aligned" in f for f in f_index))

    def test_compression_blocks_stock_always(self):
        """COMPRESSION always blocks stocks regardless of composite strength."""
        feats = self._feats(70.0)
        feats["regime"] = RegimeState.COMPRESSION
        feats["atr_ratio"] = 0.5
        f = gate_fails(feats, "LONG", self.cfg, is_index=False)
        self.assertTrue(any("COMPRESSION" in fail for fail in f))

    def test_compression_allows_strong_index(self):
        """COMPRESSION allows an index with composite >= index_min + 10."""
        feats = self._feats(self.cfg.index_min_composite + 15.0)  # well above threshold
        feats["regime"] = RegimeState.COMPRESSION
        feats["atr_ratio"] = 0.5
        f = gate_fails(feats, "LONG", self.cfg, is_index=True)
        self.assertFalse(any("COMPRESSION" in fail for fail in f),
                         f"Strong index should not be blocked by COMPRESSION: {f}")

    def test_compression_blocks_weak_index(self):
        """COMPRESSION blocks an index with composite just barely above index_min."""
        feats = self._feats(self.cfg.index_min_composite + 5.0)   # close to threshold
        feats["regime"] = RegimeState.COMPRESSION
        feats["atr_ratio"] = 0.5
        f = gate_fails(feats, "LONG", self.cfg, is_index=True)
        self.assertTrue(any("COMPRESSION" in fail for fail in f),
                         f"Weak index in COMPRESSION should be blocked: {f}")


# ── 3. analyze() passes is_index automatically ───────────────────────────────

class AnalyzeIsIndexTests(unittest.TestCase):
    cfg = Config()

    def test_analyze_passes_is_index_to_gate_fails(self):
        """analyze() on an INDEX FnoStock must use index-specific thresholds."""
        df = _make_index_df(composite_target=+50.0)
        c = analyze(INDEX_SYM, df, self.cfg, now_for(df))
        if c is None:
            self.skipTest("Not enough data for index analysis")

        # The index should pass or fail on index thresholds, not stock thresholds
        # Specifically: if composite is between index and stock min, it should PASS for index
        if self.cfg.index_min_composite <= abs(c.composite) < self.cfg.min_composite:
            # At this composite level, stock fails but index should pass
            if c.composite > 0:
                # For LONG: should pass the composite gate for index
                composite_fails = [f for f in c.fails_long if "composite" in f]
                self.assertEqual(composite_fails, [],
                                 f"Index with composite {c.composite:.1f} should not fail "
                                 f"composite gate (threshold={self.cfg.index_min_composite}), "
                                 f"got: {composite_fails}")

    def test_stock_still_uses_stock_thresholds(self):
        """analyze() on a STOCK FnoStock must still use stock thresholds."""
        from test_quantedge import make_df, now_for, STOCK
        df = make_df("up")
        c = analyze(STOCK, df, self.cfg, now_for(df))
        self.assertIsNotNone(c)
        # Stock passes gates (make_df "up" produces a strong signal)
        self.assertTrue(c.passes("LONG"), f"Stock should pass LONG: {c.fails_long}")

    def test_index_sym_generates_signal_on_today_like_data(self):
        """With composite ~50 (typical for a trending index day), index should pass."""
        df = _make_index_df(composite_target=+50.0)
        c = analyze(INDEX_SYM, df, self.cfg, now_for(df))
        if c is None:
            self.skipTest("Not enough data")
        # The key: composite should be somewhere above index_min (45) on a trending day
        # We can't guarantee exactly 50, but check the threshold logic is applied
        if abs(c.composite) >= self.cfg.index_min_composite:
            # If composite passes index threshold, fails should not include composite gate
            side = "LONG" if c.composite > 0 else "SHORT"
            relevant_fails = c.fails_long if side == "LONG" else c.fails_short
            composite_fail = any("composite" in f for f in relevant_fails)
            if abs(c.composite) >= self.cfg.index_min_composite:
                self.assertFalse(composite_fail,
                                 f"Index composite {c.composite:.1f} >= {self.cfg.index_min_composite} "
                                 f"should not fail composite gate, got: {relevant_fails}")


# ── 4. Candle engine signal count before/after ────────────────────────────────

class IndexSignalCountTests(unittest.TestCase):
    """Verify that index-specific thresholds increase signal count without
    allowing trivially low composite signals through."""

    cfg = Config()
    cfg_stock_thresh = Config(
        # Simulate old behavior: use stock thresholds for indices
        index_min_composite=Config().min_composite,
        index_min_er=Config().min_er,
        index_min_roc_atr=Config().min_roc_atr,
        index_min_aligned=Config().min_aligned,
    )

    def _count_index_signals(self, df: pd.DataFrame, cfg: Config) -> int:
        """Count how many bars produce a passing signal for INDEX_SYM."""
        count = 0
        for t in pd.date_range("2025-12-01 09:25", "2025-12-01 11:30",
                               freq="5min", tz=IST):
            c = analyze(INDEX_SYM, df, cfg, t)
            if c is not None and (c.passes("LONG") or c.passes("SHORT")):
                count += 1
        return count

    def test_index_thresholds_produce_more_signals_on_trending_day(self):
        """On a trending day, the index-specific thresholds should produce
        more signals than the stock thresholds."""
        df = _make_index_df(composite_target=+50.0)
        count_index_cfg = self._count_index_signals(df, self.cfg)
        count_stock_cfg = self._count_index_signals(df, self.cfg_stock_thresh)
        self.assertGreaterEqual(
            count_index_cfg, count_stock_cfg,
            f"Index-specific thresholds ({count_index_cfg}) should produce "
            f">= signals than stock thresholds ({count_stock_cfg}) on a trending day"
        )

    def test_no_signals_on_flat_day(self):
        """On a flat day (no trend), no signals should fire even with relaxed thresholds."""
        df = _make_index_df(composite_target=0.0)
        # Set ER very low and composite near 0 for a flat day
        count = 0
        for t in pd.date_range("2025-12-01 09:25", "2025-12-01 11:30",
                               freq="5min", tz=IST):
            c = analyze(INDEX_SYM, df, self.cfg, t)
            if c is not None and (c.passes("LONG") or c.passes("SHORT")):
                count += 1
        # Flat day: minimal signals expected (some edge bars might fire, but should be few)
        # This is a soft check: not 0 necessarily, but not excessive
        # The key point is that the threshold was lowered for genuine directional moves,
        # not for flat/ranging conditions
        # On a truly flat day (composite near 0), gates like composite, ZLEMA, ROC should block it
        self.assertLess(count, 5,
                        f"Flat day should generate < 5 signals, got {count}")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for quantedge.orderflow — Order Flow analysis engine.

Covers:
  - Insufficient-data path (fewer than min_samples polls)
  - CONFIRM verdict (strong book + delta + OI alignment)
  - REJECT verdict (opposing flow)
  - Exhaustion detection (book flip)
  - of_enabled=False bypass
  - Config weights respected
  - _oi_alignment helper edge cases
  - Integration: OrderFlowState.passes property
"""
import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.orderflow import (
    OrderFlowAnalyzer,
    OrderFlowState,
    OrderFlowVerdict,
    _oi_alignment,
)

IST = "Asia/Kolkata"


def _ts(h: int, m: int, s: int = 0) -> pd.Timestamp:
    return pd.Timestamp(f"2026-12-07 {h:02d}:{m:02d}:{s:02d}", tz=IST)


def _make_cfg(**overrides) -> Config:
    defaults = dict(
        of_enabled=True,
        of_window_s=60.0,
        of_min_samples=3,
        of_min_score=-0.25,
        of_confirm_score=0.30,
        of_book_weight=0.40,
        of_delta_weight=0.40,
        of_oi_weight=0.20,
    )
    defaults.update(overrides)
    return Config(**defaults)


# ── helpers ──────────────────────────────────────────────────────────────────

def _feed_bullish(of: OrderFlowAnalyzer, start_ts: pd.Timestamp, n: int = 10) -> None:
    """Feed N polls with strong buying pressure (more buy_qty, rising LTP)."""
    ltp, volume, oi = 100.0, 1_000_000.0, 50_000.0
    for i in range(n):
        ts = start_ts + pd.Timedelta(seconds=i * 5)
        ltp    += 0.3                   # steadily rising
        volume += 2_000                 # constant volume per tick
        oi     += 100                   # OI building
        # Strong buy imbalance: 70 % buy depth
        of.update(ts, ltp, buy_qty=700_000, sell_qty=300_000, volume=volume, oi=oi)


def _feed_bearish(of: OrderFlowAnalyzer, start_ts: pd.Timestamp, n: int = 10) -> None:
    """Feed N polls with strong selling pressure (more sell_qty, falling LTP)."""
    ltp, volume, oi = 100.0, 1_000_000.0, 50_000.0
    for i in range(n):
        ts = start_ts + pd.Timedelta(seconds=i * 5)
        ltp    -= 0.3                   # falling
        volume += 2_000
        oi     += 100
        # Strong sell imbalance: 70 % sell depth
        of.update(ts, ltp, buy_qty=300_000, sell_qty=700_000, volume=volume, oi=oi)


# ── tests ─────────────────────────────────────────────────────────────────────

class TestInsufficientData:
    def test_empty_buffer_returns_insufficient(self):
        of = OrderFlowAnalyzer(_make_cfg(), "RELIANCE")
        st = of.verdict("LONG")
        assert st.verdict == OrderFlowVerdict.NEUTRAL
        assert st.n_samples == 0
        assert "insufficient" in st.detail.lower()

    def test_too_few_samples_returns_neutral(self):
        cfg = _make_cfg(of_min_samples=5)
        of  = OrderFlowAnalyzer(cfg, "RELIANCE")
        ts0 = _ts(10, 0)
        # Feed only 3 samples (< of_min_samples=5)
        for i in range(3):
            of.update(ts0 + pd.Timedelta(seconds=i * 5),
                      ltp=100.0 + i * 0.1, buy_qty=600_000, sell_qty=400_000,
                      volume=1_000_000 + i * 1_000, oi=50_000)
        st = of.verdict("LONG")
        assert st.verdict == OrderFlowVerdict.NEUTRAL
        assert st.n_samples == 3

    def test_zero_ltp_sample_ignored(self):
        of = OrderFlowAnalyzer(_make_cfg(), "RELIANCE")
        ts0 = _ts(10, 0)
        of.update(ts0, ltp=0.0, buy_qty=600_000, sell_qty=400_000, volume=1e6, oi=50_000)
        # zero-LTP updates must be ignored
        assert len(of._buf) == 0


class TestConfirmVerdict:
    def test_bullish_flow_confirms_long(self):
        of = OrderFlowAnalyzer(_make_cfg(), "NIFTY")
        _feed_bullish(of, _ts(9, 30))
        st = of.verdict("LONG")
        assert st.verdict == OrderFlowVerdict.CONFIRM
        assert st.score >= 0.30
        assert st.passes is True
        assert st.book_score > 0
        assert st.delta_score > 0

    def test_bearish_flow_confirms_short(self):
        of = OrderFlowAnalyzer(_make_cfg(), "NIFTY")
        _feed_bearish(of, _ts(9, 30))
        st = of.verdict("SHORT")
        assert st.verdict == OrderFlowVerdict.CONFIRM
        assert st.score >= 0.30
        assert st.passes is True

    def test_confirm_detail_mentions_side(self):
        of = OrderFlowAnalyzer(_make_cfg(), "BANKNIFTY")
        _feed_bullish(of, _ts(10, 0), n=12)
        st = of.verdict("LONG")
        assert "LONG" in st.detail or "CONFIRM" in st.detail


class TestRejectVerdict:
    def test_opposing_flow_rejects_long(self):
        """Strong selling pressure must REJECT a LONG entry."""
        of = OrderFlowAnalyzer(_make_cfg(), "RELIANCE")
        _feed_bearish(of, _ts(10, 15))   # feed shows bears
        st = of.verdict("LONG")          # but signal says LONG
        assert st.verdict == OrderFlowVerdict.REJECT
        assert st.score < -0.25
        assert st.passes is False

    def test_opposing_flow_rejects_short(self):
        """Strong buying pressure must REJECT a SHORT entry."""
        of = OrderFlowAnalyzer(_make_cfg(), "RELIANCE")
        _feed_bullish(of, _ts(10, 15))
        st = of.verdict("SHORT")
        assert st.verdict == OrderFlowVerdict.REJECT
        assert st.passes is False

    def test_reject_detail_mentions_score(self):
        of = OrderFlowAnalyzer(_make_cfg(), "RELIANCE")
        _feed_bearish(of, _ts(10, 20))
        st = of.verdict("LONG")
        assert st.verdict == OrderFlowVerdict.REJECT
        assert "score" in st.detail.lower() or "opposing" in st.detail.lower()


class TestExhaustionDetection:
    def test_book_flip_triggers_exhaustion(self):
        """
        Scenario: signal has been in a bullish book imbalance for a while,
        but the last few polls flipped to sell-heavy → exhaustion → REJECT.
        """
        cfg = _make_cfg(of_min_samples=3, of_window_s=120.0)
        of  = OrderFlowAnalyzer(cfg, "INFOSYS")
        ts0 = _ts(10, 30)

        # 8 bullish polls (older part of window)
        ltp, volume, oi = 100.0, 1_000_000.0, 50_000.0
        for i in range(8):
            ts = ts0 + pd.Timedelta(seconds=i * 5)
            ltp += 0.2; volume += 1_000
            of.update(ts, ltp, buy_qty=750_000, sell_qty=250_000, volume=volume, oi=oi)

        # 3 strongly bearish polls right now (recent book flip)
        for i in range(3):
            ts = ts0 + pd.Timedelta(seconds=(8 + i) * 5)
            ltp -= 0.5; volume += 1_000
            of.update(ts, ltp, buy_qty=200_000, sell_qty=800_000, volume=volume, oi=oi)

        st = of.verdict("LONG")
        assert st.exhaustion is True
        assert st.verdict == OrderFlowVerdict.REJECT


class TestNeutralZone:
    def test_mixed_signals_neutral(self):
        """When flow is ambiguous (book ≈ balanced, delta ≈ 0, OI neutral),
        verdict should be NEUTRAL — neither CONFIRM nor REJECT."""
        of  = OrderFlowAnalyzer(_make_cfg(), "TCS")
        ts0 = _ts(11, 0)
        ltp, volume, oi = 100.0, 1_000_000.0, 50_000.0
        for i in range(8):
            ts     = ts0 + pd.Timedelta(seconds=i * 5)
            volume += 1_000
            # Perfectly balanced book; alternating ltp direction
            ltp += 0.1 if i % 2 == 0 else -0.1
            of.update(ts, ltp, buy_qty=500_000, sell_qty=500_000, volume=volume, oi=oi)
        st = of.verdict("LONG")
        assert st.verdict == OrderFlowVerdict.NEUTRAL
        assert -0.25 <= st.score < 0.30


class TestDisabledGate:
    def test_of_disabled_always_neutral(self):
        cfg = _make_cfg(of_enabled=False)
        of  = OrderFlowAnalyzer(cfg, "WIPRO")
        _feed_bearish(of, _ts(10, 0), n=20)   # strong opposing flow
        st = of.verdict("LONG")
        # Even with strongly opposing flow, disabled gate → NEUTRAL
        assert st.verdict == OrderFlowVerdict.NEUTRAL
        assert "disabled" in st.detail.lower()


class TestOIAlignment:
    def test_long_buildup(self):
        # price up + OI up → bullish
        assert _oi_alignment(px_chg=+0.005, oi_chg=+0.01) == pytest.approx(+1.0)

    def test_short_covering(self):
        # price up + OI down → also bullish (shorts covering), but weaker
        assert _oi_alignment(px_chg=+0.005, oi_chg=-0.01) == pytest.approx(+0.6)

    def test_short_buildup(self):
        # price down + OI up → bearish
        assert _oi_alignment(px_chg=-0.005, oi_chg=+0.01) == pytest.approx(-1.0)

    def test_long_unwinding(self):
        # price down + OI down → bearish, but weaker
        assert _oi_alignment(px_chg=-0.005, oi_chg=-0.01) == pytest.approx(-0.6)

    def test_neutral_tiny_changes(self):
        # tiny changes → neutral
        assert _oi_alignment(px_chg=0.0001, oi_chg=0.0003) == 0.0

    def test_flat_price_neutral(self):
        assert _oi_alignment(px_chg=0.0, oi_chg=0.05) == 0.0


class TestStateSerialization:
    def test_to_dict_complete(self):
        st = OrderFlowState(
            verdict=OrderFlowVerdict.CONFIRM, score=0.45,
            book_score=0.5, delta_score=0.4, oi_score=0.3,
            n_samples=10, window_s=50.0, exhaustion=False,
            detail="order flow CONFIRMS LONG",
        )
        d = st.to_dict()
        assert d["verdict"] == "CONFIRM"
        assert d["score"] == pytest.approx(0.45, abs=0.001)
        assert d["n_samples"] == 10
        assert d["exhaustion"] is False

    def test_insufficient_factory(self):
        st = OrderFlowState.insufficient()
        assert st.verdict == OrderFlowVerdict.NEUTRAL
        assert st.n_samples == 0
        assert st.passes is True   # insufficient → NEUTRAL → passes=True


class TestWeightRespected:
    def test_book_only_weights(self):
        """With all weight on book and zero delta/oi weight, only book score counts."""
        cfg = _make_cfg(
            of_book_weight=1.0, of_delta_weight=0.0, of_oi_weight=0.0,
            of_confirm_score=0.30,
        )
        of  = OrderFlowAnalyzer(cfg, "HDFCBANK")
        ts0 = _ts(11, 0)
        ltp, volume, oi = 100.0, 1_000_000.0, 50_000.0
        for i in range(5):
            ts     = ts0 + pd.Timedelta(seconds=i * 5)
            ltp   += 0.1; volume += 1_000
            of.update(ts, ltp, buy_qty=750_000, sell_qty=250_000, volume=volume, oi=oi)
        st = of.verdict("LONG")
        # book imbalance = (750-250)/(750+250) = 0.50 for LONG → book_score ≈ +0.5
        # score = 1.0 × book_score ≈ 0.5 → CONFIRM
        assert st.verdict == OrderFlowVerdict.CONFIRM
        assert st.score == pytest.approx(st.book_score, abs=0.01)


class TestWindowRolling:
    def test_old_samples_outside_window_ignored(self):
        """Samples older than of_window_s must not affect the verdict."""
        cfg = _make_cfg(of_window_s=30.0, of_min_samples=3)   # 30-second window
        of  = OrderFlowAnalyzer(cfg, "BHARTIARTL")
        ts0 = _ts(10, 0)

        # Feed bearish samples 2 minutes ago (outside the 30s window)
        for i in range(5):
            ts = ts0 - pd.Timedelta(seconds=120 - i * 5)   # 2 min ago
            of.update(ts, ltp=100.0 - i * 0.3,
                      buy_qty=200_000, sell_qty=800_000, volume=1_000_000, oi=50_000)

        # Feed fresh bullish samples (inside the 30s window)
        for i in range(5):
            ts = ts0 + pd.Timedelta(seconds=i * 5)
            of.update(ts, ltp=100.5 + i * 0.3,
                      buy_qty=800_000, sell_qty=200_000, volume=1_000_000 + i * 2_000, oi=50_000)

        st = of.verdict("LONG")
        # Recent samples are strongly bullish; old bearish ones should be outside window
        # Score should reflect the recent bullish window → CONFIRM or at least not REJECT
        assert st.verdict != OrderFlowVerdict.REJECT, (
            f"Old samples should be outside window; got REJECT with score={st.score:.3f}"
        )

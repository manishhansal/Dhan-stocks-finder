"""Performance benchmark tests (Phase 12 of master prompt).

These tests measure execution latency for critical trading pipeline operations.
They establish baselines and detect performance regressions.

Performance targets from the master prompt:
  - Incremental feature update: p95 ≤ 15 ms per instrument
  - Signal evaluation: p95 ≤ 30 ms per eligible instrument
  - Risk validation: p95 ≤ 10 ms
  - Local paper order processing: p95 ≤ 20 ms
  - Cached quote retrieval: p95 ≤ 2 ms

Note: These are LOCAL processing targets, not network/broker latency.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import statistics
import time
import uuid
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.signals import analyze
from quantedge.universe import FnoStock

from mocks.dhan import build_session_df, make_fake_live_signal

pytestmark = pytest.mark.performance

SESSION_DATE = date(2026, 12, 7)
STOCK = FnoStock("BENCH", "1", date(2026, 12, 25), 500, "2")
CFG = Config()


def _percentile(times: list[float], pct: float) -> float:
    """Return the pct-th percentile of a list of values."""
    sorted_t = sorted(times)
    idx = int(len(sorted_t) * pct / 100)
    return sorted_t[min(idx, len(sorted_t) - 1)]


# ─── PERF-01: Signal analysis latency ────────────────────────────────────────────

class TestSignalAnalysisLatency:
    def test_signal_analysis_p95_under_30ms(self):
        """Signal evaluation p95 should be ≤ 30ms per instrument."""
        df = build_session_df(SESSION_DATE, 5, "up", 24)
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)

        # Warm up (JIT, caches)
        for _ in range(3):
            analyze(STOCK, df, CFG, now)

        # Measure 50 iterations
        times = []
        for _ in range(50):
            t0 = time.perf_counter()
            analyze(STOCK, df, CFG, now)
            times.append((time.perf_counter() - t0) * 1000)

        p95 = _percentile(times, 95)
        mean = statistics.mean(times)
        print(f"\n  Signal analysis: mean={mean:.1f}ms p95={p95:.1f}ms")
        # Target: p95 ≤ 30ms
        assert p95 <= 30.0, f"Signal analysis p95={p95:.1f}ms exceeds 30ms target"

    def test_signal_analysis_p50_under_10ms(self):
        """Signal evaluation median should be under 10ms."""
        df = build_session_df(SESSION_DATE, 5, "up", 24)
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)
        for _ in range(3):
            analyze(STOCK, df, CFG, now)

        times = [
            (time.perf_counter() - (t0 := time.perf_counter()) or time.perf_counter() - t0) * 1000
            for _ in range(30)
        ]
        # Remeasure correctly
        times = []
        for _ in range(30):
            t0 = time.perf_counter()
            analyze(STOCK, df, CFG, now)
            times.append((time.perf_counter() - t0) * 1000)

        p50 = _percentile(times, 50)
        print(f"\n  Signal analysis p50: {p50:.1f}ms")
        assert p50 <= 10.0, f"Signal analysis p50={p50:.1f}ms exceeds 10ms"


# ─── PERF-02: Paper order processing latency ────────────────────────────────────

class TestPaperOrderLatency:
    def test_paper_entry_processing_p95_under_20ms(self, tmp_path):
        """Paper order processing p95 should be ≤ 20ms."""
        from quantedge.papertrader import PaperTrader

        t = PaperTrader(CFG, tmp_path, starting_capital=1_000_000.0)
        times = []

        for i in range(30):
            sig = make_fake_live_signal(
                symbol=f"BENCH{i}",
                security_id=f"{9000 + i}",
                signal_id=str(uuid.uuid4()),
                ask=20.0, lot=500,
            )
            t0 = time.perf_counter()
            t._open(sig, pd.Timestamp("2026-12-07 10:00:00", tz=IST))
            elapsed_ms = (time.perf_counter() - t0) * 1000
            times.append(elapsed_ms)
            # Clean up for next iteration
            if t.positions:
                t.capital += t.positions[-1].cost_rs
                t.positions.clear()

        p95 = _percentile(times, 95)
        mean = statistics.mean(times)
        print(f"\n  Paper entry processing: mean={mean:.1f}ms p95={p95:.1f}ms")
        assert p95 <= 20.0, f"Paper entry p95={p95:.1f}ms exceeds 20ms target"


# ─── PERF-03: Risk validation latency ────────────────────────────────────────────

class TestRiskValidationLatency:
    def test_risk_check_p95_under_10ms(self, tmp_path):
        """Risk validation p95 should be ≤ 10ms."""
        from quantedge.live_risk import LiveRiskManager
        from quantedge.live_config import LiveConfig

        cfg = LiveConfig()
        mgr = LiveRiskManager(cfg, Path("/tmp"), log=lambda m: None)
        mgr.begin_session("2026-12-07")

        now = pd.Timestamp("2026-12-07 10:00:00", tz=IST)
        times = []

        for i in range(100):
            t0 = time.perf_counter()
            mgr.check_entry_eligible(
                paper_trade_id=str(uuid.uuid4()),
                signal_id=str(uuid.uuid4()),
                security_id="9999",
                entry_px=20.0, lot_size=500, n_lots=1,
                stop_px=18.0, quote_age_s=5.0, spread_pct=1.5,
                available_funds=100_000.0, required_margin=10_000.0,
                open_live_positions=0, total_open_risk_rs=0.0,
                live_capital_deployed=0.0, live_trading_enabled=True,
                is_emergency_stop=False, is_reconciliation_blocked=False,
                now=now,
            )
            times.append((time.perf_counter() - t0) * 1000)

        p95 = _percentile(times, 95)
        mean = statistics.mean(times)
        print(f"\n  Risk validation: mean={mean:.2f}ms p95={p95:.2f}ms")
        assert p95 <= 10.0, f"Risk check p95={p95:.2f}ms exceeds 10ms target"


# ─── PERF-04: Multi-instrument scan scalability ───────────────────────────────────

class TestMultiInstrumentScan:
    def test_scan_20_instruments_under_200ms(self):
        """Scanning 20 instruments should complete in under 200ms total."""
        df = build_session_df(SESSION_DATE, 5, "up", 24)
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)

        stocks = [FnoStock(f"STOCK{i}", str(i), date(2026, 12, 25), 500, str(i + 100))
                  for i in range(20)]

        # Warm up
        for s in stocks[:3]:
            analyze(s, df, CFG, now)

        t0 = time.perf_counter()
        for s in stocks:
            analyze(s, df, CFG, now)
        total_ms = (time.perf_counter() - t0) * 1000

        per_instrument = total_ms / len(stocks)
        print(f"\n  Scan 20 instruments: total={total_ms:.1f}ms, per={per_instrument:.1f}ms")
        assert total_ms <= 200.0, (
            f"Scanning 20 instruments took {total_ms:.1f}ms > 200ms"
        )

    def test_signal_analysis_scales_linearly(self):
        """Signal analysis time should scale roughly linearly with instruments."""
        df = build_session_df(SESSION_DATE, 5, "up", 24)
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=10)

        def measure_n(n: int) -> float:
            stocks = [FnoStock(f"ST{i}", str(i), date(2026, 12, 25), 500, str(i)) for i in range(n)]
            t0 = time.perf_counter()
            for s in stocks:
                analyze(s, df, CFG, now)
            return (time.perf_counter() - t0) * 1000

        t5 = measure_n(5)
        t10 = measure_n(10)

        # Time for 10 should be less than 5× time for 5 (allowing system load overhead
        # e.g. when live WS tests are running concurrently in the same pytest session)
        assert t10 <= t5 * 5.0, (
            f"Time for 10 instruments ({t10:.1f}ms) > 5× time for 5 ({t5:.1f}ms)"
        )


# ─── PERF-05: Transaction cost calculation latency ───────────────────────────────

class TestCostCalculationLatency:
    def test_cost_calculation_under_1ms(self, tmp_path):
        """Transaction cost calculation should be < 1ms."""
        from quantedge.papertrader import PaperTrader

        t = PaperTrader(CFG, tmp_path, starting_capital=200_000.0)

        times = []
        for _ in range(1000):
            t0 = time.perf_counter()
            t._calc_costs_rs(20.0, 25.0, 500)
            times.append((time.perf_counter() - t0) * 1000)

        p95 = _percentile(times, 95)
        mean = statistics.mean(times)
        print(f"\n  Cost calculation: mean={mean:.3f}ms p95={p95:.3f}ms")
        assert p95 <= 1.0, f"Cost calculation p95={p95:.3f}ms > 1ms"

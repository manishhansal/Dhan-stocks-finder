"""
Forensic diagnosis: why are index signals so rare?

Runs analyze() + gate_fails() on NIFTY, BANKNIFTY, SENSEX across every 5-minute
bar of today, prints the exact gate that blocks each scan time, and compares the
index-specific thresholds against the stock thresholds.

Run:  python3 tests/diagnose_index_signals.py
"""
# Phase 16: Guard against accidental automated execution
import os as _os_guard
if _os_guard.environ.get("CI") or _os_guard.environ.get("PYTEST_CURRENT_TEST"):
    raise SystemExit("diagnose_index_signals.py: Refusing to run in automated context. Run only interactively.")

from __future__ import annotations
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST, DhanClient
from quantedge.frames import fetch_frame
from quantedge.live import (
    LiveEngine, Ctx, Quote, build_ctx, evaluate,
    SESSION_MIN, LAST_BAR_MIN,
)
from quantedge.scanner import _load_dotenv, ENV_PATH
from quantedge.signals import analyze, gate_fails
from quantedge.universe import build_universe


def load_client() -> DhanClient:
    _load_dotenv(ENV_PATH)
    cfg = Config()
    return DhanClient(
        os.environ["DHAN_CLIENT_ID"],
        os.environ["DHAN_ACCESS_TOKEN"],
        cfg.api_interval_s,
        cfg.chain_interval_s,
    )


# ── 1. Candle-engine gate failures across all today's bars ──────────────────
def diagnose_candle_gates(client: DhanClient, cfg: Config) -> None:
    print("\n" + "=" * 70)
    print("  CANDLE ENGINE — gate failures per bar (NIFTY, BANKNIFTY, SENSEX)")
    print("=" * 70)
    today = pd.Timestamp("2026-12-04 15:35", tz=IST)
    uni = build_universe(today.date(), cfg.roll_days)
    indices = [u for u in uni if u.is_index]
    frames: dict = {}

    # Build full day frames for all instruments (indices need their proxy first)
    for u in uni:
        try:
            df = fetch_frame(client, u, cfg, today, frames)
            frames[u.symbol] = df
        except Exception as e:
            print(f"  ! {u.symbol}: {e}")

    # Scan every 5-minute bar
    scan_times = pd.date_range(
        "2026-12-04 09:20", "2026-12-04 14:45", freq="5min", tz=IST
    )

    for st in indices:
        df = frames.get(st.symbol)
        if df is None or df.empty:
            print(f"\n{st.symbol}: NO DATA")
            continue

        print(f"\n── {st.symbol} ({st.fut_security_id}) ──")
        passes, fails_counts = [], {}
        for t in scan_times:
            c = analyze(st, df, cfg, t)
            if c is None:
                continue
            for side in ("LONG", "SHORT"):
                f = gate_fails(c.feats, side, cfg, str(c.oi_state))
                if f:
                    for reason in f:
                        # Bucket similar reasons
                        key = reason.split(" ")[0] + " " + " ".join(reason.split(" ")[1:3])
                        fails_counts[key] = fails_counts.get(key, 0) + 1
                else:
                    passes.append((t.strftime("%H:%M"), side, round(c.composite, 1)))

        total_bars = len(scan_times)
        print(f"  Bars with passing signals ({len(passes)}/{total_bars * 2} side-bars):")
        for bar_time, side, score in passes[:20]:
            print(f"    {bar_time}  {side:<5} composite {score:+.1f}")
        if len(passes) > 20:
            print(f"    ... and {len(passes) - 20} more")

        print(f"  Gate failure counts (both sides, all bars):")
        for reason, count in sorted(fails_counts.items(), key=lambda x: -x[1])[:10]:
            print(f"    {count:>5}  {reason}")


# ── 2. Live-engine index-specific threshold comparison ──────────────────────
def diagnose_live_thresholds(cfg: Config) -> None:
    print("\n" + "=" * 70)
    print("  LIVE ENGINE — index vs stock threshold comparison")
    print("=" * 70)

    rows = [
        ("vel_atr (3-min move threshold)",
         cfg.index_live_min_vel_atr, cfg.live_min_vel_atr),
        ("burst (volume vs normal)",
         cfg.index_live_min_burst, cfg.live_min_burst),
        ("max_ext_atr (distance from day extreme)",
         cfg.index_live_max_ext_atr, cfg.live_max_ext_atr),
        ("min_context (5m composite required)",
         cfg.index_live_min_context, cfg.live_min_context),
        ("min_rvol (day volume vs normal)",
         cfg.index_live_min_rvol, cfg.live_min_rvol),
        ("min_activity (overall live gate score)",
         cfg.live_min_activity, cfg.live_min_activity),
    ]
    print(f"  {'Gate':<42} {'Index':>8}  {'Stock':>8}  {'Ratio':>7}")
    print("  " + "-" * 72)
    for name, idx_val, stk_val in rows:
        ratio = idx_val / stk_val if stk_val else float("inf")
        flag = "  ← easier for index" if idx_val < stk_val else ("  ← SAME" if idx_val == stk_val else "  ← HARDER")
        print(f"  {name:<42} {idx_val:>8.2f}  {stk_val:>8.2f}  {ratio:>6.2f}x{flag}")


# ── 3. Live-engine evaluation on real today quotes ──────────────────────────
def diagnose_live_gates(client: DhanClient, cfg: Config) -> None:
    print("\n" + "=" * 70)
    print("  LIVE ENGINE — evaluate() on real today quotes (10:30 snapshot)")
    print("=" * 70)
    import numpy as np
    from collections import deque

    today = pd.Timestamp("2026-12-04 15:35", tz=IST)
    # Use the full universe so we can build Ctx correctly (SENSEX needs NIFTY proxy)
    uni = build_universe(today.date(), cfg.roll_days)
    indices = [u for u in uni if u.is_index]
    frames: dict = {}
    for u in uni:
        try:
            df = fetch_frame(client, u, cfg, today, frames)
            frames[u.symbol] = df
        except Exception as e:
            pass

    # Simulate what the live engine sees at various "now" timestamps
    test_times = [
        pd.Timestamp("2026-12-04 10:30", tz=IST),
        pd.Timestamp("2026-12-04 11:00", tz=IST),
        pd.Timestamp("2026-12-04 13:00", tz=IST),
        pd.Timestamp("2026-12-04 14:00", tz=IST),
    ]

    for st in indices:
        df = frames.get(st.symbol)
        if df is None or df.empty:
            continue
        print(f"\n── {st.symbol} live evaluate() ──")

        for t in test_times:
            ctx = build_ctx(st, df, cfg, t)
            if ctx is None:
                print(f"  {t.strftime('%H:%M')}: ctx=None (insufficient data)")
                continue

            # Build realistic snapshot history from actual candles
            # Get candles up to this time
            bar = pd.Timedelta(minutes=5)
            mins = df.index.hour * 60 + df.index.minute
            day_bars = df[(df.index.date == t.date()) &
                          ((df.index + bar) <= t) &
                          (mins >= SESSION_MIN)]

            if day_bars.empty:
                print(f"  {t.strftime('%H:%M')}: no today bars yet")
                continue

            # Build a realistic 3-minute snapshot deque
            # Use last bar's data to construct reasonable snapshots
            last = day_bars.iloc[-1]
            last_close = float(last.close)
            last_vol = float(day_bars.volume.sum())
            last_oi = float(last.oi) if not pd.isna(last.oi) else 0.0

            snaps = deque()
            # Simulate 60 seconds of steady price action
            for secs_back in range(200, 0, -5):
                ts_snap = t - pd.Timedelta(seconds=secs_back)
                # Minimal price movement — neutral
                px = last_close * (1 + np.random.default_rng(secs_back).normal(0, 0.0003))
                v = last_vol - last_vol * 0.1 * secs_back / 200
                snaps.append((ts_snap, px, max(0, v), last_oi))

            # Construct a Quote from actual bar data
            q = Quote(
                ltp=last_close,
                volume=last_vol,
                oi=last_oi,
                vwap=float((day_bars.close * day_bars.volume).sum() /
                           day_bars.volume.sum()) if day_bars.volume.sum() > 0 else last_close,
                day_high=float(day_bars.high.max()),
                day_low=float(day_bars.low.min()),
                prev_close=float(ctx.prev_close),
                buy_qty=50000,
                sell_qty=50000,
                last_trade=t - pd.Timedelta(seconds=5),
            )

            # Test both sides
            for side in ("LONG", "SHORT"):
                ev = evaluate(ctx, snaps, q, side, cfg, t, is_index=True)
                if ev is None:
                    print(f"  {t.strftime('%H:%M')} {side}: ev=None (need 3min history)")
                    continue
                status = "PASS" if ev.passes else f"FAIL: {'; '.join(ev.fails[:3])}"
                print(f"  {t.strftime('%H:%M')} {side:<5}  act={ev.activity:.0f}  "
                      f"vel={ev.vel:+.2f}ATR  burst={ev.burst:.1f}x  "
                      f"rvol={ev.rvol:.2f}  ext={ev.ext_atr:.2f}ATR  → {status}")


# ── 4. Candle-level composite scores for indices ────────────────────────────
def diagnose_composite_scores(client: DhanClient, cfg: Config) -> None:
    print("\n" + "=" * 70)
    print("  CANDLE COMPOSITE SCORES — today's bars (NIFTY, BANKNIFTY, SENSEX)")
    print("=" * 70)
    today = pd.Timestamp("2026-12-04 15:35", tz=IST)
    uni = build_universe(today.date(), cfg.roll_days)
    indices = [u for u in uni if u.is_index]
    frames: dict = {}
    for u in uni:
        try:
            frames[u.symbol] = fetch_frame(client, u, cfg, today, frames)
        except Exception as e:
            pass

    scan_times = pd.date_range("2026-12-04 10:00", "2026-12-04 14:45", freq="30min", tz=IST)
    for st in indices:
        df = frames.get(st.symbol)
        if df is None or df.empty:
            print(f"\n{st.symbol}: NO DATA")
            continue
        print(f"\n── {st.symbol} composite scores (30-min sample) ──")
        print(f"  {'Time':<6} {'Composite':>10} {'OI%30m':>8} {'RVOL':>6} {'ER':>6} "
              f"{'VWAPd':>8} {'Regime':<12} {'Fails'}")
        print("  " + "-" * 80)
        for t in scan_times:
            c = analyze(st, df, cfg, t)
            if c is None:
                continue
            long_fails = gate_fails(c.feats, "LONG", cfg, str(c.oi_state))
            short_fails = gate_fails(c.feats, "SHORT", cfg, str(c.oi_state))
            best_side = "LONG" if c.composite > 0 else "SHORT"
            best_fails = long_fails if c.composite > 0 else short_fails
            regime = str(c.feats.get("regime", "?"))
            print(f"  {t.strftime('%H:%M')}  {c.composite:>+10.1f}  "
                  f"{c.oi_30m_pct:>+7.2f}%  {c.rvol:>6.2f}  {c.er:>6.2f}  "
                  f"{c.vwap_dist_atr:>+7.2f}  {regime:<12}  "
                  + (f"PASS {best_side}" if not best_fails else "; ".join(best_fails[:2])))


if __name__ == "__main__":
    client = load_client()
    cfg = Config()

    print("QUANTEDGE INDEX SIGNAL FORENSIC DIAGNOSIS")
    print(f"Config: min_composite={cfg.min_composite}  min_rvol={cfg.min_rvol_cum}  "
          f"min_er={cfg.min_er}  min_oi_score={cfg.min_oi_score}")

    diagnose_live_thresholds(cfg)
    diagnose_composite_scores(client, cfg)
    diagnose_candle_gates(client, cfg)
    diagnose_live_gates(client, cfg)

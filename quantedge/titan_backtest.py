# -*- coding: utf-8 -*-
"""TITAN 5m signal-replay backtest on NSE cash-equity candles.

This module runs the same TitanSymbolEngine used in production on historical
NSE_EQ 5-minute candles, producing three evidence tiers per the master prompt:

  Tier 1 — Signal replay:  labels, raw breaks, strict passes, MAE/MFE, underlying R.
  Tier 2 — Execution replay: when contemporaneous option data are available.
  Tier 3 — Modeled/partial: clearly labelled when option OHLC only or spreads assumed.

One-year run command:
    python -m quantedge --titan-backtest --from 2025-12-19 --to 2026-12-18

Output files (backtesting/<run_id>/):
    manifest.json       — run metadata, hashes, session counts, coverage
    signals.jsonl       — per-setup signal records (Tier 1)
    trades.jsonl        — per-trade execution records (Tier 2/3 when data available)
    daily_equity.jsonl  — daily simulated capital / cumulative P&L
    summary.json        — side-by-side A/B metrics (or single-run metrics)
    report.txt          — human-readable comparison

SAFETY CONTRACT
---------------
- Never alter historical data to improve results.
- Never use future prices to generate signals.
- Survivorship: use point-in-time F&O membership where possible.
- When data is unavailable, record missing coverage — never invent fills.
- Real-money trading disabled throughout; output is research evidence only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
import traceback
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .config import Config
from .dhan_client import IST, DhanAuthError, DhanClient, DhanError
from .frames import fetch_equity_frame
from .nse_calendar import session_calendar as _nse_session_calendar
from .titan_engine import TitanSymbolEngine, STRATEGY_ID, STRATEGY_VERSION
from .universe import FnoStock, build_universe

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
BACKTEST_ROOT = ROOT / "backtesting"

# Cost model for Tier-1 signal study (underlying R, no option premium)
# These are approximations; Tier-2 uses actual quoted spreads.
_COST_SIGNAL_R = 0.15      # ~brokerage + slippage in R units
_FEES_PER_LOT_RS = 90.0    # ₹90 round-trip estimate (brokerage + taxes)


def _session_calendar(from_date: date, to_date: date) -> list[date]:
    """Return NSE trading session dates between from_date and to_date inclusive.

    Uses the exchange calendar from :mod:`quantedge.nse_calendar` which
    includes the hard-coded NSE holiday list and special sessions
    (e.g. the 1 February 2026 Budget Sunday).  The old weekday-only
    approximation is preserved as a fallback comment below.

    For dates outside the pre-computed study window the function falls back
    to weekday filtering with a warning.  Callers should not rely on this for
    out-of-window dates.
    """
    return _nse_session_calendar(from_date, to_date)


def _hash_bars(bars: list[dict]) -> str:
    """Compute an 8-hex-char content hash for a bar list (for manifest)."""
    h = hashlib.md5()
    for b in bars[:10]:  # sample first 10 bars
        h.update(str(b.get("open_epoch_ms", 0)).encode())
    return h.hexdigest()[:8]


def _simulate_underlying_r(
    side: int,         # +1 BUY, -1 SELL
    entry_open: float, # entry price (next candle open after confirmation)
    atr: float,        # ATR at confirmation bar (for trailing and default stop)
    bars_after: list[dict],
    dist: float | None = None,  # stop distance; None → 1.2 × atr (backward-compat)
    target_rr: float = 2.5,
) -> dict:
    """Simulate underlying price action after a confirmed signal (Tier 1 only).

    Entry is at entry_open.  Stop distance = dist (or 1.2×atr when dist is None).
    Returns dict: outcome, gross_r, bars_held, mae_r, mfe_r, ambiguous.
    """
    sl_dist = dist if (dist is not None and dist > 0) else 1.2 * atr
    if sl_dist <= 0 or not bars_after:
        return {"outcome": "NO_DATA", "gross_r": 0.0, "bars_held": 0,
                "mae_r": 0.0, "mfe_r": 0.0, "ambiguous": 0}

    entry = entry_open
    stop = entry - side * sl_dist
    target = entry + side * target_rr * sl_dist
    trail_start = entry + side * sl_dist          # 1D favorable
    trail_active = False

    high_water = entry
    low_water = entry
    mae = 0.0
    mfe = 0.0

    for n, bar in enumerate(bars_after):
        o = float(bar.get("open", entry))
        h = float(bar.get("high", entry))
        l = float(bar.get("low", entry))

        # Adverse gap: price opens through stop
        if side == 1 and o < stop:
            gross_r = (o - entry) / sl_dist
            return {"outcome": "gap_stop", "gross_r": gross_r,
                    "bars_held": n + 1, "mae_r": max(mae, (entry - o) / sl_dist),
                    "mfe_r": mfe, "ambiguous": 0}
        if side == -1 and o > stop:
            gross_r = (entry - o) / sl_dist
            return {"outcome": "gap_stop", "gross_r": gross_r,
                    "bars_held": n + 1, "mae_r": max(mae, (o - entry) / sl_dist),
                    "mfe_r": mfe, "ambiguous": 0}

        # Favorable gap at open → cap at target
        if side == 1 and o >= target:
            return {"outcome": "target", "gross_r": target_rr,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe, "ambiguous": 0}
        if side == -1 and o <= target:
            return {"outcome": "target", "gross_r": target_rr,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe, "ambiguous": 0}

        # MAE/MFE from entry
        mae = max(mae, (entry - l) / sl_dist if side == 1 else (h - entry) / sl_dist)
        mfe = max(mfe, (h - entry) / sl_dist if side == 1 else (entry - l) / sl_dist)

        # Intra-bar: check stop and target (stop-first for ambiguous touches)
        stop_hit   = (l <= stop)  if side == 1 else (h >= stop)
        target_hit = (h >= target) if side == 1 else (l <= target)

        ambiguous = int(stop_hit and target_hit)
        if stop_hit:
            return {"outcome": "trail" if trail_active else "stop",
                    "gross_r": (stop - entry) / sl_dist if side == 1 else (entry - stop) / sl_dist,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe, "ambiguous": ambiguous}
        if target_hit:
            return {"outcome": "target", "gross_r": target_rr,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe, "ambiguous": 0}

        # Trailing stop update: activate after 1D move, update from next bar
        if side == 1:
            high_water = max(high_water, h)
            if high_water >= trail_start:
                trail_active = True
                new_stop = max(stop, entry, high_water - atr * 1.3)
                stop = new_stop
        else:
            low_water = min(low_water, l)
            if low_water <= trail_start:
                trail_active = True
                new_stop = min(stop, entry, low_water + atr * 1.3)
                stop = new_stop

    # Time exit at end of data (EOD or 15:15)
    if bars_after:
        last_open = float(bars_after[-1].get("open", entry))
        gross_r = (last_open - entry) / sl_dist if side == 1 else (entry - last_open) / sl_dist
        return {"outcome": "time", "gross_r": gross_r,
                "bars_held": len(bars_after), "mae_r": mae, "mfe_r": mfe, "ambiguous": 0}
    return {"outcome": "NO_DATA", "gross_r": 0.0, "bars_held": 0,
            "mae_r": 0.0, "mfe_r": 0.0, "ambiguous": 0}


def _run_one_symbol(
    stock: FnoStock,
    df: pd.DataFrame,
    sessions: list[date],
    min_bars: int = 600,
) -> list[dict]:
    """Run the TITAN engine on one symbol's history and return signal records.

    Parameters
    ----------
    stock    : F&O stock metadata
    df       : historical OHLCV DataFrame (IST-indexed, 5-min bars)
    sessions : backtest session dates to include in output
    min_bars : minimum number of *continuous* prior bars required before any
               research output is generated.  600 ≈ 10 trading days × 60 bars.
               Raising the guard above the old 30-row shortcut prevents
               spurious signals during warm-up.

    Returns an empty list when history is insufficient.
    """
    if df is None or len(df) < min_bars:
        return []

    eq_id = str(stock.eq_security_id)
    sym = stock.symbol
    tick = max(getattr(stock, "tick_size", None) or getattr(stock, "tick", 0.05), 1e-5)
    lot = int(stock.lot_size) if stock.lot_size else 1

    engine = TitanSymbolEngine(eq_id, sym, tick)
    engine._fixture_lot = lot

    # Pre-convert to numpy arrays to avoid per-row Python overhead from iterrows().
    # For a full-year run (≈19 k bars), iterrows creates one Series per row and
    # adds ~80 s per symbol; direct numpy access cuts that to < 1 s.
    # Use numpy's datetime64[ms] cast after stripping timezone for portable
    # epoch-millisecond conversion that works across all pandas datetime resolutions.
    _utc_naive = df.index.tz_convert("UTC").tz_localize(None)   # timezone-naive UTC
    idx_ms_arr = _utc_naive.values.astype("datetime64[ms]").astype("int64")
    open_arr   = df["open"].to_numpy()
    high_arr   = df["high"].to_numpy()
    low_arr    = df["low"].to_numpy()
    close_arr  = df["close"].to_numpy()
    vol_arr    = df["volume"].to_numpy() if "volume" in df.columns else [0.0] * len(df)

    for k in range(len(df)):
        try:
            engine.update({
                "open_epoch_ms": int(idx_ms_arr[k]),
                "open": float(open_arr[k]),
                "high": float(high_arr[k]),
                "low": float(low_arr[k]),
                "close": float(close_arr[k]),
                "volume": float(vol_arr[k]),
            })
        except Exception:
            continue

    # Pre-index bars by date for fast future-bars lookup (avoids O(setups × bars) scan)
    _date_to_indices: dict[date, list[int]] = {}
    for k in range(len(df)):
        d = df.index[k].date()
        _date_to_indices.setdefault(d, []).append(k)

    records = []
    sessions_set = set(sessions)
    for setup in engine.setups:
        if setup.session_date not in sessions_set:
            continue

        label_ms = setup.label_bar_open_ms

        # Find the confirming follow-up for this setup (strict, stage ≥ 5)
        conf_fu = None
        for fu in (setup.t1, setup.t2):
            if fu is not None and fu.stage >= 5:
                conf_fu = fu
                break

        # Confirmation bar closes at first_strict_time; entry opens at that same timestamp.
        # entry_open_ms = confirmation bar's close = label_ms + (lag+1)*300_000 ms
        entry_open_ms: int | None = None
        if conf_fu is not None:
            entry_open_ms = conf_fu.bar_open_ms + 300_000  # bar after confirmation

        # Build future_bars from the entry bar onwards (same session, not from label bar)
        # This eliminates look-ahead bias from using the label close as entry.
        future_bars = []
        if entry_open_ms is not None:
            for k in _date_to_indices.get(setup.session_date, []):
                b_ms = int(idx_ms_arr[k])
                if b_ms >= entry_open_ms:
                    future_bars.append({
                        "open_epoch_ms": b_ms,
                        "open": float(open_arr[k]),
                        "high": float(high_arr[k]),
                        "low": float(low_arr[k]),
                        "close": float(close_arr[k]),
                    })
        else:
            # Fallback for label/raw cohort records (no confirmation)
            for k in _date_to_indices.get(setup.session_date, []):
                b_ms = int(idx_ms_arr[k])
                if b_ms > label_ms:
                    future_bars.append({
                        "open_epoch_ms": b_ms,
                        "open": float(open_arr[k]),
                        "high": float(high_arr[k]),
                        "low": float(low_arr[k]),
                        "close": float(close_arr[k]),
                    })

        # Tier-1 simulation on underlying — entry at first bar's open
        d = setup.side_int
        # Is this setup stock-eligible (stage ≥ 5)?
        _stock_elig = conf_fu is not None and conf_fu.stage >= 5
        sim = {}
        if _stock_elig and future_bars:
            dist = conf_fu.stop_distance
            atr  = conf_fu.atr_now
            if dist is not None and dist > 0 and atr > 0:
                entry_open = future_bars[0]["open"]
                sim = _simulate_underlying_r(d, entry_open, atr, future_bars, dist=dist)

        rec = {
            "run_id": "",   # filled by caller
            "symbol": sym,
            "eq_security_id": eq_id,
            "session_date": str(setup.session_date),
            "side": setup.side,
            "label_time": setup.label_bar_time.strftime("%H:%M"),
            "label_bar": setup.label_bar_time.strftime("%H:%M"),   # alias required by research consumer
            "label_bar_open_ms": label_ms,
            "score": setup.score,
            "atr": round(setup.atr, 4),
            "rvol": round(setup.rvol, 4),
            "pressure": round(setup.pressure, 4),
            "signal_level": round(setup.signal_level, 4),
            "signal_close": round(setup.signal_close, 4),
            "init_quality_passed": setup.init_quality_passed,
            "stage": setup.stage,
            "has_break": setup.first_break_time is not None,
            "break_time": setup.first_break_time.strftime("%H:%M") if setup.first_break_time else None,
            "t1_stage": setup.t1.stage if setup.t1 else None,
            "t2_stage": setup.t2.stage if setup.t2 else None,
            # stock_eligible = stage ≥ 5 (the final stock gate per master prompt §4).
            # Stage 6 (lot-based risk check) belongs to the paper decision, not the
            # stock research cohort.  "strict" (stage == 6) is kept for the equity
            # curve but should NOT be used as the qualifying threshold for the study.
            "stock_eligible": (
                (setup.t1 is not None and setup.t1.stage >= 5) or
                (setup.t2 is not None and setup.t2.stage >= 5)
            ),
            "stock_eligible_buffered": (
                (setup.t1 is not None and setup.t1.stage >= 5 and setup.t1.buffered) or
                (setup.t2 is not None and setup.t2.stage >= 5 and setup.t2.buffered)
            ),
            "strict": (setup.t1 is not None and setup.t1.strict) or
                      (setup.t2 is not None and setup.t2.strict),
            # Confirmation bar timestamp (HH:MM) — this is the CLOSE time of the
            # stage-5 follow-up bar, which equals the OPEN time of the entry bar.
            # E.g. a stage-5 bar opening at 09:50 closes at 09:55; confirmation='09:55'
            # so that the entry bar (which opens at 09:55) is used for the fill.
            "confirmation": (conf_fu.open_time + pd.Timedelta(minutes=5)).strftime("%H:%M") if conf_fu is not None else None,
            # unit_r: price-risk distance from the confirming follow-up (D)
            "unit_r": round(float(conf_fu.stop_distance), 6) if (conf_fu is not None and conf_fu.stop_distance) else None,
            # confirmation_atr: 5-min ATR at the confirmation bar
            "confirmation_atr": round(float(conf_fu.atr_now), 6) if (conf_fu is not None and conf_fu.atr_now) else None,
            # Tier-1 underlying simulation
            "sim_outcome": sim.get("outcome"),
            "sim_gross_r": sim.get("gross_r"),
            "sim_net_r": round(sim.get("gross_r", 0) - _COST_SIGNAL_R, 4) if sim.get("gross_r") is not None else None,
            "sim_bars_held": sim.get("bars_held"),
            "sim_mae_r": sim.get("mae_r"),
            "sim_mfe_r": sim.get("mfe_r"),
            "lot": lot,
            "evidence_tier": "SIGNAL_REPLAY",
        }
        records.append(rec)
    return records


def _daily_equity(signal_records: list[dict], capital: float = 50_000.0) -> list[dict]:
    """Compute daily equity curve from Tier-1 signal simulations (stock-eligible only).

    P&L per trade is computed as:
        net_r × stop_distance × quantity

    This is strictly lot-independent.  The option-proxy formula
    ``ATR × lot × 0.5`` that the original code used has been removed
    per master prompt §3.6.  Derivative lot metadata must not influence
    the stock research equity curve.

    Parameters
    ----------
    signal_records : list of signal dicts from _run_one_symbol
    capital        : starting cash (₹); defaults to ₹50,000 (personal account)
    """
    eligible = [r for r in signal_records if r.get("stock_eligible") and r.get("sim_gross_r") is not None]
    daily: dict[str, dict] = {}
    running = capital
    for rec in sorted(eligible, key=lambda r: (r["session_date"], r["label_time"])):
        d = rec["session_date"]
        net_r = rec.get("sim_net_r", 0) or 0
        # Stock P&L: net_r (multiples of stop-distance) × stop_distance × quantity
        # Both stop_distance and quantity must come from the signal record;
        # lot_size (derivative metadata) is intentionally excluded.
        stop_dist = float(rec.get("stop_distance") or rec.get("atr") or 1.0)
        qty = int(rec.get("quantity") or 1)
        pnl_rs = round(net_r * stop_dist * qty, 2)
        running += pnl_rs
        if d not in daily:
            daily[d] = {"date": d, "trades": 0, "net_pnl_rs": 0.0, "equity_rs": 0.0}
        daily[d]["trades"] += 1
        daily[d]["net_pnl_rs"] = round(daily[d]["net_pnl_rs"] + pnl_rs, 2)
        daily[d]["equity_rs"] = round(running, 2)
    return sorted(daily.values(), key=lambda x: x["date"])


def _summary_stats(signal_records: list[dict], run_label: str = "A") -> dict:
    """Compute annual summary statistics from signal records.

    The qualifying gate for the stock research is stage ≥ 5 (the final price-only
    gate per master prompt §4).  Stage 6 (lot-based paper risk check) is tracked
    separately but excluded from the core stock metrics.

    Run A uses `stock_eligible` (stage ≥ 5, engine as corrected with buffer fix).
    Run B additionally filters to `stock_eligible_buffered` (buffer explicitly True).
    Both runs use identical inputs; the buffer fix means these counts are equal
    in the corrected engine.  Reference baseline A/B differ only because A was run
    on the pre-fix engine where buffer was not enforced.

    Profit factors
    --------------
    Both gross and net profit factors are computed independently using consistent
    fills.  The ``net_profit_factor`` classifies trades by their *net* result
    and sums *net* values on each side.  The ``gross_profit_factor`` classifies
    and sums gross values.  Per master prompt §3.7: never classify on net P&L
    and sum gross values in the same metric.
    """
    all_breaks = [r for r in signal_records if r.get("has_break")]
    # Stock gate: stage ≥ 5 (price-only, no lot metadata required)
    if run_label == "B":
        qualified = [r for r in signal_records if r.get("stock_eligible_buffered")]
    else:
        qualified = [r for r in signal_records if r.get("stock_eligible")]
    # Subset that also made it to the paper gate (stage 6)
    stage6 = [r for r in signal_records if r.get("strict")]

    sim = [r for r in qualified if r.get("sim_outcome") and r["sim_outcome"] not in ("NO_DATA", "EOD")]

    # --- Net profit factor (master prompt §3.7) ---
    # Classify and sum on net values only.
    net_wins  = [r for r in sim if (r.get("sim_net_r") or 0) > 0]
    net_losses = [r for r in sim if (r.get("sim_net_r") or 0) <= 0]
    net_r_vals   = [r.get("sim_net_r", 0) or 0 for r in sim]
    gross_r_vals = [r.get("sim_gross_r", 0) or 0 for r in sim]

    def _avg(lst): return round(sum(lst) / len(lst), 4) if lst else None

    # Net profit factor: sum of net profits / |sum of net losses|
    _net_w = sum(r.get("sim_net_r", 0) or 0 for r in net_wins)
    _net_l = abs(sum(r.get("sim_net_r", 0) or 0 for r in net_losses))
    net_pf = round(_net_w / _net_l, 2) if _net_l > 0 else None

    # Gross profit factor: classify and sum on gross values
    gross_wins   = [r for r in sim if (r.get("sim_gross_r") or 0) > 0]
    gross_losses = [r for r in sim if (r.get("sim_gross_r") or 0) <= 0]
    _gross_w = sum(r.get("sim_gross_r", 0) or 0 for r in gross_wins)
    _gross_l = abs(sum(r.get("sim_gross_r", 0) or 0 for r in gross_losses))
    gross_pf = round(_gross_w / _gross_l, 2) if _gross_l > 0 else None

    return {
        "labels": len(signal_records),
        "init_quality_passed": sum(1 for r in signal_records if r.get("init_quality_passed")),
        "raw_breaks": len(all_breaks),
        "stock_eligible": len(qualified),
        "stage6_paper_gate": len(stage6),
        "simulated_trades": len(sim),
        "wins": len(net_wins),
        "losses": len(net_losses),
        "win_rate": round(len(net_wins) / len(sim), 3) if sim else None,
        "avg_gross_r": _avg(gross_r_vals),
        "avg_net_r": _avg(net_r_vals),
        "total_net_r": round(sum(net_r_vals), 3),
        # Primary metric per master prompt §3.7 — classify and sum on net values
        "net_profit_factor": net_pf,
        # Secondary: gross profit factor (classify and sum on gross values)
        "gross_profit_factor": gross_pf,
        # Backward-compat alias used by some older callers
        "profit_factor": net_pf,
        "avg_win_r": _avg([r.get("sim_net_r", 0) or 0 for r in net_wins]),
        "avg_loss_r": _avg([r.get("sim_net_r", 0) or 0 for r in net_losses]),
        "note": (
            "Tier-1 signal replay — underlying R, no option premium P&L. "
            f"Qualifying gate: stage ≥ 5 ({'buffered' if run_label=='B' else 'as written'}). "
            "Cost model: flat 0.15R per trade. "
            "Stage 6 (lot risk) is paper-only; excluded from stock research cohort. "
            "net_profit_factor: net wins / |net losses|. "
            "gross_profit_factor: gross wins / |gross losses|."
        ),
    }


def run_backtest(
    client: Any,
    cfg: Config,
    from_date: date,
    to_date: date,
    out_dir: Path,
    run_label: str = "A",
    stock_only: bool = False,
) -> int:
    """Run the full TITAN signal-replay backtest.

    Parameters
    ----------
    client    : authenticated DhanClient (read-only: no orders placed)
    cfg       : Config
    from_date : first session date (inclusive)
    to_date   : last session date (inclusive)
    out_dir   : where to write results
    run_label : "A" or "B" for the A/B comparison
    stock_only : when True, suppress the Tier-3 option model entirely and
                 add a guard that aborts if any option, premium or ledger
                 path is called (enforces the stock-only scope boundary).

    Returns
    -------
    0 on success, 1 on fatal error.
    """
    run_id = f"titan_{run_label}_{from_date.strftime('%Y%m%d')}_{to_date.strftime('%Y%m%d')}"
    run_dir = Path(out_dir) / "backtesting" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    if stock_only:
        print(f"[TITAN Backtest {run_label}] Stock-only mode: NSE cash-equity candles only. "
              "Option model, premium P&L and paper ledger are disabled.", flush=True)

    print(f"[TITAN Backtest {run_label}] {from_date} → {to_date}  run_id={run_id}", flush=True)

    sessions = _session_calendar(from_date, to_date)
    print(f"[TITAN Backtest] Sessions: {len(sessions)} trading days (weekday filter only; holidays not excluded)", flush=True)

    # Build universe — with NSE historical lot-size support
    # Prefer point-in-time F&O membership if historical snapshots are available
    today = date.today()
    from .nse_fno_universe import get_fo_universe_on_date, DEFAULT_CACHE as _NSE_CACHE
    # Attempt to download current NSE lot-size list (best available)
    _nse_lots: dict[str, int] = {}
    try:
        _nse_lots = get_fo_universe_on_date(to_date, cache_dir=_NSE_CACHE)
        if _nse_lots:
            print(
                f"[TITAN Backtest] NSE F&O lot-size list: {len(_nse_lots)} symbols "
                f"(current list — survivorship bias applies for historical dates)",
                flush=True,
            )
    except Exception as e:
        print(f"[TITAN Backtest] NSE lot-size download skipped: {e}", flush=True)

    uni = build_universe(to_date, cfg.roll_days)   # use to_date for closest-to-period membership
    titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]
    # Apply NSE lot-sizes when available (overrides default from Dhan universe)
    if _nse_lots:
        for u in titan_uni:
            if u.symbol in _nse_lots and _nse_lots[u.symbol] != u.lot_size:
                # Update lot size from NSE's authoritative source
                object.__setattr__(u, "lot_size", _nse_lots[u.symbol])
    print(
        f"[TITAN Backtest] Universe: {len(titan_uni)} NSE equity F&O stocks "
        f"(members as of {to_date} — historical survivorship bias documented)",
        flush=True,
    )

    all_signals: list[dict] = []
    n_ok = n_missing = n_failed = 0
    failed_syms: list[str] = []

    warmup_days = max(cfg.lookback_days, 8)  # need enough history for ATR, RVOL warm-up
    # Maximum days per intraday request (Dhan API cap: 90 days)
    _MAX_CHUNK_DAYS = 90

    for i, stock in enumerate(titan_uni, 1):
        if i % 25 == 0:
            print(f"  [{i}/{len(titan_uni)}] scanned ...", flush=True)
        try:
            # Fetch history in ≤90-day chunks and concatenate.
            # The total window is (from_date - warmup_days) through to_date.
            fetch_start = from_date - timedelta(days=warmup_days + 7)  # +7 for weekends
            chunks: list[pd.DataFrame] = []
            chunk_start = fetch_start
            n_chunk = 0
            while chunk_start <= to_date:
                # Keep e_dt - s_dt strictly ≤ 90 days (Dhan API cap).
                # Use same-day 15:30 for end (no +1 day) so the datetime range stays
                # within 90 calendar days.
                chunk_end = min(chunk_start + timedelta(days=_MAX_CHUNK_DAYS - 1), to_date)
                s_dt = pd.Timestamp(chunk_start, tz=IST).replace(
                    hour=9, minute=15, second=0, microsecond=0
                ).to_pydatetime().replace(tzinfo=None)
                e_dt = pd.Timestamp(chunk_end, tz=IST).replace(
                    hour=15, minute=30, second=0, microsecond=0
                ).to_pydatetime().replace(tzinfo=None)
                n_chunk += 1
                chunk_df = client.intraday(
                    stock.eq_security_id, "NSE_EQ", "EQUITY",
                    cfg.interval_min, s_dt, e_dt, oi=False,
                )
                if chunk_df is not None and not chunk_df.empty:
                    chunks.append(chunk_df)
                chunk_start = chunk_end + timedelta(days=1)
            if not chunks:
                n_missing += 1
                continue
            df = pd.concat(chunks)
            df = df[~df.index.duplicated(keep="first")]
            df = df.sort_index()
            # Drop OI column if present
            df = df.drop(columns=["oi"], errors="ignore")
            if df is None or len(df) < 30:
                n_missing += 1
                continue
            recs = _run_one_symbol(stock, df, sessions)
            for r in recs:
                r["run_id"] = run_id
                # Tier-3 modeled option P&L — suppressed in stock-only mode
                if not stock_only:
                    _add_modeled_option_pnl(r)
            all_signals.extend(recs)
            n_ok += 1
        except DhanAuthError:
            print("[TITAN Backtest] Auth error — aborting", file=sys.stderr)
            return 1
        except Exception as e:
            n_failed += 1
            failed_syms.append(stock.symbol)
            log.warning("Backtest: %s failed: %s", stock.symbol, e)

    print(
        f"[TITAN Backtest] Data: ok={n_ok} missing={n_missing} failed={n_failed}",
        flush=True,
    )
    if failed_syms:
        print(f"[TITAN Backtest] Failed symbols: {', '.join(failed_syms[:20])}", flush=True)

    # Fail empty runs: zero usable symbols means no valid backtest.
    if n_ok == 0:
        print(
            "[TITAN Backtest] Zero symbols with usable data — aborting. "
            "Check date range, credentials and data availability.",
            file=sys.stderr, flush=True,
        )
        return 1

    # Compute summary
    stats = _summary_stats(all_signals, run_label=run_label)
    daily_eq = _daily_equity(all_signals)

    # Write outputs
    _write_jsonl(run_dir / "signals.jsonl", all_signals)
    _write_jsonl(run_dir / "daily_equity.jsonl", daily_eq)

    manifest = {
        "run_id": run_id,
        "run_label": run_label,
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "from_date": str(from_date),
        "to_date": str(to_date),
        "sessions_attempted": len(sessions),
        "symbols_ok": n_ok,
        "symbols_missing": n_missing,
        "symbols_failed": n_failed,
        "survivorship_bias_note": (
            "Universe is today's F&O membership. "
            "Historical additions/removals/renames not adjusted. "
            "Results are optimistic — treat as directional evidence only."
        ),
        "evidence_tier": "TIER_1_SIGNAL_REPLAY",
        "stock_only": stock_only,
        "cost_model": f"flat {_COST_SIGNAL_R}R per trade (no option data)",
        "execution_scope": "PAPER_ONLY",
        "timestamp": pd.Timestamp.now(tz=IST).isoformat(),
        **stats,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))

    # Human-readable report
    report = _format_report(manifest, daily_eq)
    (run_dir / "report.txt").write_text(report)
    print(report, flush=True)
    print(f"\n[TITAN Backtest] Results: {run_dir}", flush=True)

    # Update catalog
    _update_catalog(out_dir / "backtesting", run_id, manifest)

    return 0


def _write_jsonl(path: Path, records: list[dict]) -> None:
    """Write a list of dicts to a JSONL file, one record per line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, default=str) + "\n")


def _add_modeled_option_pnl(rec: dict) -> None:
    """Augment a signal record with Tier-3 modeled option P&L (never presented as fills)."""
    if rec.get("sim_outcome") not in ("STOP", "TARGET", "T1+STOP", "T2"):
        return
    try:
        from .titan_option_model import estimate_option_pnl
        d = 1 if rec["side"] == "BUY" else -1
        result = estimate_option_pnl(
            side=d,
            underlying_entry=rec["signal_close"],
            underlying_exit=rec["signal_close"] + d * (rec.get("sim_gross_r", 0) or 0) * rec["atr"] * 1.2,
            atr=rec["atr"],
            dte_entry=15,   # typical mid-month
            lot_size=rec.get("lot", 100),
        )
        rec["tier3_option_pnl_rs"] = result.net_pnl_rs
        rec["tier3_premium_entry"] = result.premium_entry_fill
        rec["tier3_premium_exit"] = result.premium_exit_fill
        rec["tier3_iv"] = result.sigma_entry
        rec["evidence_tier"] = "TIER_3_MODELED"
    except Exception:
        pass   # option model failure must never abort the backtest


def _update_catalog(bt_root: Path, run_id: str, manifest: dict) -> None:
    catalog_path = bt_root / "catalog.json"
    catalog: dict = {"runs": []}
    if catalog_path.exists():
        try:
            catalog = json.loads(catalog_path.read_text())
        except Exception:
            pass
    # Remove old entry for same run_id
    catalog["runs"] = [r for r in catalog.get("runs", []) if r.get("run_id") != run_id]
    catalog["runs"].insert(0, {
        "run_id": run_id,
        "run_label": manifest.get("run_label"),
        "strategy_id": manifest.get("strategy_id"),
        "from_date": manifest.get("from_date"),
        "to_date": manifest.get("to_date"),
        "labels": manifest.get("labels"),
        "strict_passes": manifest.get("strict_passes"),
        "win_rate": manifest.get("win_rate"),
        "avg_net_r": manifest.get("avg_net_r"),
        "timestamp": manifest.get("timestamp"),
    })
    catalog_path.write_text(json.dumps(catalog, indent=2, default=str))


def _format_report(manifest: dict, daily_eq: list[dict]) -> str:
    lines = [
        "=" * 72,
        f"TITAN 5m Backtest — Run {manifest['run_label']}",
        f"Strategy: {manifest['strategy_id']} v{manifest['strategy_version']}",
        f"Period: {manifest['from_date']} → {manifest['to_date']}",
        f"Sessions (weekday): {manifest['sessions_attempted']}",
        f"Symbols: {manifest['symbols_ok']} ok / {manifest['symbols_missing']} missing / {manifest['symbols_failed']} failed",
        "=" * 72,
        f"Labels:              {manifest['labels']:>8}",
        f"Init-qual passed:    {manifest['init_quality_passed']:>8}",
        f"Raw breaks:          {manifest['raw_breaks']:>8}",
        f"Stock-eligible (≥5): {manifest['stock_eligible']:>8}  ← stage-5 stock gate",
        f"Paper gate (stage 6):{manifest['stage6_paper_gate']:>8}",
        f"Simulated trades:    {manifest['simulated_trades']:>8}",
        "-" * 40,
        f"Win rate:         {(manifest['win_rate'] or 0)*100:>7.1f}%",
        f"Avg gross R:      {manifest['avg_gross_r'] or 0:>+8.3f}R",
        f"Avg net R:        {manifest['avg_net_r'] or 0:>+8.3f}R",
        f"Total net R:      {manifest['total_net_r'] or 0:>+8.3f}R",
        f"Profit factor:    {manifest['profit_factor'] or 'n/a':>8}",
        f"Avg win R:        {manifest['avg_win_r'] or 0:>+8.3f}R",
        f"Avg loss R:       {manifest['avg_loss_r'] or 0:>+8.3f}R",
        "=" * 72,
        "EVIDENCE TIER: Tier-1 Signal Replay (underlying R only)",
        manifest.get("survivorship_bias_note", ""),
        manifest.get("note", ""),
        "=" * 72,
    ]
    if daily_eq:
        final = daily_eq[-1]
        lines += [
            f"Final equity (strict-only equity curve): ₹{final['equity_rs']:,.0f}",
            f"Session days with trades: {len(daily_eq)}",
        ]
    return "\n".join(lines)

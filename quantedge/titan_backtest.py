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

    Uses a weekday filter (Mon–Fri) as a conservative approximation.
    Holiday exclusion requires a live NSE calendar — not available offline.
    Returns dates in chronological order.
    """
    sessions = []
    d = from_date
    while d <= to_date:
        if d.weekday() < 5:   # Monday=0, Friday=4
            sessions.append(d)
        d += timedelta(days=1)
    return sessions


def _hash_bars(bars: list[dict]) -> str:
    """Compute an 8-hex-char content hash for a bar list (for manifest)."""
    h = hashlib.md5()
    for b in bars[:10]:  # sample first 10 bars
        h.update(str(b.get("open_epoch_ms", 0)).encode())
    return h.hexdigest()[:8]


def _simulate_underlying_r(
    side: int,       # +1 BUY, -1 SELL
    signal_close: float,
    atr: float,
    bars_after: list[dict],
    target_rr: float = 2.5,
    max_risk_atr: float = 2.5,
) -> dict:
    """Simulate underlying price action after a confirmed signal (Tier 1 only).

    Returns a dict with keys: outcome, gross_r, bars_held, mae_r, mfe_r.
    Uses sl_mult=1.2, target=2.5R, trailing=1.3ATR from 1R.
    """
    sl_dist = atr * 1.2
    target = signal_close + side * sl_dist * target_rr
    stop = signal_close - side * sl_dist
    trail_start = signal_close + side * sl_dist * 1.0   # 1R
    trail_atr = 1.3

    high_water = signal_close
    low_water = signal_close
    mae = 0.0   # max adverse excursion in R
    mfe = 0.0   # max favourable excursion in R

    for n, bar in enumerate(bars_after):
        h = float(bar.get("high", signal_close))
        l = float(bar.get("low", signal_close))
        c = float(bar.get("close", signal_close))

        # MAE / MFE tracking
        adverse = (stop - l) / sl_dist if side == 1 else (h - stop) / sl_dist
        favourable = (h - signal_close) / sl_dist if side == 1 else (signal_close - l) / sl_dist
        mae = max(mae, adverse)
        mfe = max(mfe, favourable)

        # Stop hit
        if side == 1 and l <= stop:
            px = min(stop, float(bar.get("open", stop)))
            return {"outcome": "STOP", "gross_r": (px - signal_close) / sl_dist,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe}
        if side == -1 and h >= stop:
            px = max(stop, float(bar.get("open", stop)))
            return {"outcome": "STOP", "gross_r": (signal_close - px) / sl_dist,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe}

        # Target hit
        if side == 1 and h >= target:
            return {"outcome": "TARGET", "gross_r": target_rr,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe}
        if side == -1 and l <= target:
            return {"outcome": "TARGET", "gross_r": target_rr,
                    "bars_held": n + 1, "mae_r": mae, "mfe_r": mfe}

        # Trailing stop
        if side == 1:
            high_water = max(high_water, h)
            if high_water >= trail_start:
                trail_stop = high_water - atr * trail_atr
                trail_stop = max(trail_stop, signal_close)
                stop = max(stop, trail_stop)
        else:
            low_water = min(low_water, l)
            if low_water <= trail_start:
                trail_stop = low_water + atr * trail_atr
                trail_stop = min(trail_stop, signal_close)
                stop = min(stop, trail_stop)

    # End of data
    if bars_after:
        c = float(bars_after[-1].get("close", signal_close))
        gross_r = side * (c - signal_close) / sl_dist
        return {"outcome": "EOD", "gross_r": gross_r,
                "bars_held": len(bars_after), "mae_r": mae, "mfe_r": mfe}
    return {"outcome": "NO_DATA", "gross_r": 0.0, "bars_held": 0, "mae_r": 0.0, "mfe_r": 0.0}


def _run_one_symbol(
    stock: FnoStock,
    df: pd.DataFrame,
    sessions: list[date],
    min_bars: int = 587,
) -> list[dict]:
    """Run the TITAN engine on one symbol's history and return signal records."""
    if df is None or len(df) < 30:
        return []

    eq_id = str(stock.eq_security_id)
    sym = stock.symbol
    tick = max(getattr(stock, "tick_size", None) or getattr(stock, "tick", 0.05), 1e-5)
    lot = int(stock.lot_size) if stock.lot_size else 1

    engine = TitanSymbolEngine(eq_id, sym, tick)
    engine._fixture_lot = lot

    # Feed all bars chronologically
    for idx, row in df.iterrows():
        bar_ms = int(idx.timestamp() * 1000) if isinstance(idx, pd.Timestamp) else int(idx)
        try:
            engine.update({
                "open_epoch_ms": bar_ms,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row.get("volume", 0)),
            })
        except Exception:
            continue

    records = []
    for setup in engine.setups:
        if setup.session_date not in set(sessions):
            continue

        d = setup.side_int
        # Find bars after label bar for simulation
        label_ms = setup.label_bar_open_ms
        future_bars = []
        for idx, row in df.iterrows():
            b_ms = int(idx.timestamp() * 1000) if isinstance(idx, pd.Timestamp) else int(idx)
            if b_ms > label_ms and idx.date() == setup.session_date:
                future_bars.append({
                    "open_epoch_ms": b_ms,
                    "open": float(row["open"]), "high": float(row["high"]),
                    "low": float(row["low"]), "close": float(row["close"]),
                })

        # Tier-1 simulation on underlying
        sim = {}
        if setup.stage >= 1 and future_bars and setup.atr > 0:
            sim = _simulate_underlying_r(d, setup.signal_close, setup.atr, future_bars)

        rec = {
            "run_id": "",   # filled by caller
            "symbol": sym,
            "eq_security_id": eq_id,
            "session_date": str(setup.session_date),
            "side": setup.side,
            "label_time": setup.label_bar_time.strftime("%H:%M"),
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
            "strict": (setup.t1 is not None and setup.t1.strict) or
                      (setup.t2 is not None and setup.t2.strict),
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


def _daily_equity(signal_records: list[dict], capital: float = 75_000.0) -> list[dict]:
    """Compute daily equity curve from Tier-1 signal simulations (strict passes only)."""
    # Only use strict stage-6 setups for the equity curve
    strict = [r for r in signal_records if r.get("strict") and r.get("sim_gross_r") is not None]
    daily: dict[str, dict] = {}
    running = capital
    for rec in sorted(strict, key=lambda r: (r["session_date"], r["label_time"])):
        d = rec["session_date"]
        net_r = rec.get("sim_net_r", 0) or 0
        # Convert R to Rs: use ATR × lot × 0.5 as a rough premium proxy
        pnl_rs = round(net_r * rec["atr"] * rec["lot"] * 0.5, 2)
        running += pnl_rs
        if d not in daily:
            daily[d] = {"date": d, "trades": 0, "net_pnl_rs": 0.0, "equity_rs": 0.0}
        daily[d]["trades"] += 1
        daily[d]["net_pnl_rs"] = round(daily[d]["net_pnl_rs"] + pnl_rs, 2)
        daily[d]["equity_rs"] = round(running, 2)
    return sorted(daily.values(), key=lambda x: x["date"])


def _summary_stats(signal_records: list[dict]) -> dict:
    """Compute annual summary statistics from signal records."""
    all_breaks = [r for r in signal_records if r.get("has_break")]
    strict = [r for r in signal_records if r.get("strict")]
    sim = [r for r in strict if r.get("sim_outcome") and r["sim_outcome"] not in ("NO_DATA", "EOD")]
    wins = [r for r in sim if (r.get("sim_net_r") or 0) > 0]
    losses = [r for r in sim if (r.get("sim_net_r") or 0) <= 0]
    net_r_vals = [r.get("sim_net_r", 0) or 0 for r in sim]
    gross_r_vals = [r.get("sim_gross_r", 0) or 0 for r in sim]

    def _avg(lst): return round(sum(lst) / len(lst), 4) if lst else None
    def _pf(w, l):
        gross_w = sum(r.get("sim_gross_r", 0) or 0 for r in w)
        gross_l = abs(sum(r.get("sim_gross_r", 0) or 0 for r in l))
        return round(gross_w / gross_l, 2) if gross_l > 0 else None

    return {
        "labels": len(signal_records),
        "init_quality_passed": sum(1 for r in signal_records if r.get("init_quality_passed")),
        "raw_breaks": len(all_breaks),
        "strict_passes": len(strict),
        "simulated_trades": len(sim),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(sim), 3) if sim else None,
        "avg_gross_r": _avg(gross_r_vals),
        "avg_net_r": _avg(net_r_vals),
        "total_net_r": round(sum(net_r_vals), 3),
        "profit_factor": _pf(wins, losses),
        "avg_win_r": _avg([r.get("sim_net_r", 0) or 0 for r in wins]),
        "avg_loss_r": _avg([r.get("sim_net_r", 0) or 0 for r in losses]),
        "note": (
            "Tier-1 signal replay only — underlying R, NOT option premium P&L. "
            "Cost model: flat 0.15R per trade. "
            "Option execution tier requires contemporaneous option data (not included)."
        ),
    }


def run_backtest(
    client: DhanClient,
    cfg: Config,
    from_date: date,
    to_date: date,
    out_dir: Path,
    run_label: str = "A",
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

    Returns
    -------
    0 on success, 1 on fatal error.
    """
    run_id = f"titan_{run_label}_{from_date.strftime('%Y%m%d')}_{to_date.strftime('%Y%m%d')}"
    run_dir = Path(out_dir) / "backtesting" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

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

    uni = build_universe(today, cfg.roll_days)
    titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]
    # Apply NSE lot-sizes when available (overrides default from Dhan universe)
    if _nse_lots:
        for u in titan_uni:
            if u.symbol in _nse_lots and _nse_lots[u.symbol] != u.lot_size:
                # Update lot size from NSE's authoritative source
                object.__setattr__(u, "lot_size", _nse_lots[u.symbol])
    print(f"[TITAN Backtest] Universe: {len(titan_uni)} NSE equity F&O stocks (today's members — survivorship bias applies)", flush=True)

    all_signals: list[dict] = []
    n_ok = n_missing = n_failed = 0
    failed_syms: list[str] = []

    warmup_days = max(cfg.lookback_days, 8)  # need enough history for ATR, RVOL warm-up

    for i, stock in enumerate(titan_uni, 1):
        if i % 25 == 0:
            print(f"  [{i}/{len(titan_uni)}] scanned ...", flush=True)
        try:
            # Fetch the full history window covering from_date - warmup through to_date.
            # Previously fetch_start was computed but not passed to fetch_equity_frame,
            # so only the last 6 calendar days were fetched regardless of from_date.
            # Fix: pass the actual required lookback as an explicit days count.
            warmup_total = (to_date - from_date).days + warmup_days + 7  # +7 for weekends
            df = fetch_equity_frame(client, stock.eq_security_id, cfg,
                                    pd.Timestamp(to_date + timedelta(days=1), tz=IST),
                                    lookback_days=warmup_total)
            if df is None or len(df) < 30:
                n_missing += 1
                continue
            # Restrict to warm-up + backtest window
            df = df[df.index.date >= (from_date - timedelta(days=warmup_days))]  # type: ignore
            df = df[df.index.date <= to_date]  # type: ignore
            recs = _run_one_symbol(stock, df, sessions)
            for r in recs:
                r["run_id"] = run_id
                # Tier-3 modeled option P&L (clearly labelled)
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

    # Compute summary
    stats = _summary_stats(all_signals)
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
        f"Labels:          {manifest['labels']:>8}",
        f"Init-qual passed:{manifest['init_quality_passed']:>8}",
        f"Raw breaks:      {manifest['raw_breaks']:>8}",
        f"Strict passes:   {manifest['strict_passes']:>8}",
        f"Simulated trades:{manifest['simulated_trades']:>8}",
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

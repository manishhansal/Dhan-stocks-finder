"""Diagnose the stop-sizing mismatch that caused 7/9 stop-outs today.

For every filled trade from the paper_report, compare:
  budget_stop  = fill - Rs500/lot  (what the simulation used)
  signal_stop  = opt["stop"]       (what option_plan.py calculated: delta × underlying risk)
  stop_pct     = stop_distance / entry × 100%
"""
# Phase 16: Guard against accidental automated execution
import os as _os_guard
if _os_guard.environ.get("CI") or _os_guard.environ.get("PYTEST_CURRENT_TEST"):
    raise SystemExit("diagnose_paper_stops.py: Refusing to run in automated context. Run only interactively.")

import json
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
TODAY = "20261204"

# Re-build the signal pool, focus on the 9 trades that filled in paper_candle_journal
# Read the paper candle journal for today
pj_path = OUT / "paper_candle_journal.csv"
if not pj_path.exists():
    print("paper_candle_journal.csv not found — run --paper-report first")
    raise SystemExit(1)

journal = pd.read_csv(pj_path)
today_j = journal[journal["date"] == "2026-12-04"]
print(f"Filled trades today: {len(today_j)}")

# Build lookup from signal files
files = sorted(OUT.glob(f"signals_{TODAY}*.json"))
signals_by_key = {}   # (side, symbol, rough_time) -> option dict
for f in files:
    try:
        d = json.loads(f.read_text())
    except Exception:
        continue
    ts = d.get("asof", "")[:16]  # YYYY-MM-DD HH:MM
    for block in ("LONG", "SHORT", "INDEX"):
        for sig in d.get(block, []):
            opt = sig.get("option")
            if not opt:
                continue
            side = sig.get("side", block)
            sym  = sig["symbol"]
            key  = (side, sym)
            if key not in signals_by_key:
                signals_by_key[key] = {
                    "first_ts"   : ts,
                    "entry"      : float(opt.get("entry") or 0),
                    "sig_stop"   : float(opt.get("stop")  or 0),
                    "lot"        : int(opt.get("lot")     or 1),
                    "spread_pct" : float(opt.get("spread_pct") or 0),
                    "delta"      : float((opt.get("greeks") or {}).get("delta") or 0),
                    "opt_name"   : opt.get("name", ""),
                }

LOSS_LIMIT = 500.0
PROFIT_TARGET = 2000.0

print()
print(f"{'#':<3} {'Side':<6} {'Symbol':<14} {'Option':<28}  "
      f"{'Entry':>8}  {'SigStop':>8}  {'BudgStop':>8}  "
      f"{'SigPct':>7}  {'BudgPct':>7}  {'Outcome':<18}  Verdict")
print("-" * 135)

for _, row in today_j.iterrows():
    side = row.get("side", "")
    sym  = row.get("symbol", "")
    key  = (side, sym)
    sig  = signals_by_key.get(key)
    if sig is None:
        continue

    entry     = float(row.get("entry_ask") or row.get("fill_px") or sig["entry"])
    lot       = int(row.get("lot") or sig["lot"])
    fill_px   = float(row.get("fill_px") or entry)
    outcome   = str(row.get("outcome", ""))
    opt_name  = str(row.get("contract", sig["opt_name"]))

    sig_stop_abs   = sig["sig_stop"]                        # from option_plan delta calculation
    buget_stop_abs = round(fill_px - LOSS_LIMIT / lot, 2)  # Rs 500/lot flat cap

    sig_stop_dist   = fill_px - sig_stop_abs
    budget_stop_dist = fill_px - buget_stop_abs

    sig_pct    = sig_stop_dist   / fill_px * 100 if fill_px > 0 else 0
    budget_pct = budget_stop_dist / fill_px * 100 if fill_px > 0 else 0

    # Risk/reward with each stop
    target_px = fill_px + PROFIT_TARGET / lot
    rr_budget = (target_px - fill_px) / budget_stop_dist if budget_stop_dist > 0 else 0
    rr_signal = (target_px - fill_px) / sig_stop_dist  if sig_stop_dist  > 0 else 0

    verdict = ""
    if budget_pct < 3.0:
        verdict = "⚠ BUDGET STOP TOO TIGHT (<3%)"
    elif rr_budget < 0.5:
        verdict = "⚠ BAD RR with budget stop"

    n = int(row.get("index", 0)) + 1 if hasattr(row, "index") else 0
    print(f"{side:<6} {sym:<14} {opt_name[:27]:<28}  "
          f"{fill_px:>8.2f}  {sig_stop_abs:>8.2f}  {buget_stop_abs:>8.2f}  "
          f"{sig_pct:>6.1f}%  {budget_pct:>6.1f}%  "
          f"{outcome[:17]:<18}  {verdict}")

print()
print("KEY FINDING:")
print("  SigPct  = signal's delta-adjusted stop distance as % of premium (from option_plan)")
print("  BudgPct = Rs 500/lot flat stop as % of premium (what the simulation actually used)")
print()
print("  When BudgPct < 3-5%: the flat Rs 500 budget creates a stop tighter than bid-ask")
print("  noise → stops out on the FIRST tick of normal intraday volatility.")
print("  Fix: use the signal's delta-adjusted stop (SigPct), not the flat budget stop.")

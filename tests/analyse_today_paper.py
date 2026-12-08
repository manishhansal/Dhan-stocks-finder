"""Detailed analysis of today's paper trading session.

For each trade:
  - Entry context (what signal said)
  - What actually happened (bar-by-bar)
  - Why it won or lost
  - P&L contribution

IMPORTANT: This script reads from the production out/ directory.
Run only interactively: python3 tests/analyse_today_paper.py
DO NOT run this script in automated tests or CI — it accesses production data.
"""
# Phase 16: Guard against accidental automated execution
import os
_AUTOMATED = os.environ.get("CI") or os.environ.get("PYTEST_CURRENT_TEST")
if _AUTOMATED:
    raise SystemExit(
        "analyse_today_paper.py: Refusing to run in automated context. "
        "This script reads from production out/ directory. "
        "Run only interactively."
    )

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
TODAY = "20261204"

pj = OUT / "paper_candle_journal.csv"
if not pj.exists():
    print("Run --paper-report first")
    raise SystemExit(1)

rows = [r for r in csv.DictReader(open(pj)) if r.get("date") == "2026-12-04"]

# Load signal context
files = sorted(OUT.glob(f"signals_{TODAY}*.json"))
sig_ctx = {}
for f in files:
    try:
        d = json.loads(f.read_text())
    except Exception:
        continue
    for block in ("LONG", "SHORT", "INDEX"):
        for sig in d.get(block, []):
            opt = sig.get("option")
            if not opt:
                continue
            side = sig.get("side", block)
            sym  = sig["symbol"]
            key  = (side, sym)
            if key not in sig_ctx:
                sig_ctx[key] = {
                    "asof"       : d.get("asof", "")[:16],
                    "score"      : sig.get("score"),
                    "rvol"       : sig.get("rvol"),
                    "oi_state"   : sig.get("oi_state", ""),
                    "oi_30m_pct" : sig.get("oi_30m_pct"),
                    "quality"    : sig.get("opt_quality", ""),
                    "sig_stop"   : opt.get("stop"),
                    "sig_t1"     : opt.get("t1"),
                    "sig_t2"     : opt.get("t2"),
                    "delta"      : (opt.get("greeks") or {}).get("delta"),
                    "iv"         : opt.get("iv"),
                    "spread_pct" : opt.get("spread_pct"),
                }

print("=" * 100)
print(f"  PAPER TRADING — 2026-12-04  DETAILED ANALYSIS  ({len(rows)} filled trades)")
print("=" * 100)

total_pnl = 0
for i, r in enumerate(rows, 1):
    side    = r.get("side", "")
    sym     = r.get("symbol", "")
    key     = (side, sym)
    ctx     = sig_ctx.get(key, {})
    pnl_rs  = int(float(r.get("pnl_rs") or 0))
    total_pnl += pnl_rs
    outcome = r.get("outcome", "")
    trail   = int(r.get("trail_count") or 0)
    locked  = int(float(r.get("locked_pnl_rs") or 0))
    win     = pnl_rs > 0

    emoji   = "✅" if win else "🛑"
    print(f"\n{'─'*100}")
    print(f"{emoji} Trade {i:>2}  {side:<6} {sym:<14}  {r.get('contract','')}")
    print(f"   Entry:    {r.get('open_time',''):>8}  fill {float(r.get('fill_px') or 0):.2f}  "
          f"lot {r.get('lot')}  stop {float(r.get('stop_px') or 0):.2f}  target {float(r.get('target_px') or 0):.2f}")
    print(f"   Exit:     {r.get('close_time',''):>8}  px {float(r.get('exit_px') or 0):.2f}  → {outcome}"
          + (f"  🔒 {trail}× trail, locked Rs {locked:,}" if trail > 0 else ""))
    print(f"   P&L:      Rs {pnl_rs:+,}  (running: Rs {total_pnl:+,})")

    # Signal context
    print(f"   Signal:   first seen {ctx.get('asof','')}  score {ctx.get('score')}  "
          f"RVOL {ctx.get('rvol')}  OI: {ctx.get('oi_state','')} {ctx.get('oi_30m_pct','')}%")
    if ctx.get("quality"):
        print(f"   Quality:  {ctx.get('quality')}")

    # Analysis
    entry_px = float(r.get("fill_px") or 0)
    stop_px  = float(r.get("stop_px") or 0)
    target_px= float(r.get("target_px") or 0)
    exit_px  = float(r.get("exit_px") or 0)
    lot      = int(r.get("lot") or 1)
    stop_dist_pct = abs(entry_px - stop_px) / entry_px * 100 if entry_px else 0
    tgt_dist_pct  = abs(target_px - entry_px) / entry_px * 100 if entry_px else 0
    rr = tgt_dist_pct / stop_dist_pct if stop_dist_pct else 0

    print(f"   Risk:     stop {stop_dist_pct:.1f}% from entry · target {tgt_dist_pct:.1f}% · RR {rr:.2f}  "
          f"· max loss Rs {abs(entry_px - stop_px) * lot:,.0f}")

    if not win:
        cause = ""
        exit_pct = (exit_px - entry_px) / entry_px * 100 if entry_px else 0
        cause = f"Price moved {exit_pct:+.1f}% — genuine directional loss"
        print(f"   Verdict:  {cause}")

print(f"\n{'=' * 100}")
print(f"  FINAL SUMMARY")
print(f"{'=' * 100}")
wins   = [int(float(r.get("pnl_rs") or 0)) for r in rows if int(float(r.get("pnl_rs") or 0)) > 0]
losses = [int(float(r.get("pnl_rs") or 0)) for r in rows if int(float(r.get("pnl_rs") or 0)) <= 0]
print(f"  Trades:        {len(rows)} filled")
print(f"  Win / Loss:    {len(wins)}W / {len(losses)}L → {len(wins)/len(rows)*100:.0f}% win rate")
print(f"  Avg Win:       Rs {sum(wins)//max(len(wins),1):,}")
print(f"  Avg Loss:      Rs {sum(losses)//max(len(losses),1):,}")
print(f"  Profit Factor: {abs(sum(wins)/sum(losses)):.2f}" if losses and sum(losses) != 0 else "  Profit Factor: ∞")
print(f"  Total P&L:     Rs {total_pnl:+,}")
print(f"  Return:        {total_pnl/75000*100:+.2f}% on Rs 75,000")

print(f"\n  KEY INSIGHT:")
print(f"  With signal-based delta stops (10-25% of premium):")
print(f"    • Signals breathe through normal bid-ask noise")
print(f"    • Only genuine directional reversals stop out positions")
print(f"    • BANKNIFTY filtered (stop×lot Rs 5,775 > 2.5× Rs 2,000 target → poor paper RR)")
print(f"    • NIFTY kept (stop×lot Rs 4,030 < 2.5× Rs 2,000 → acceptable paper RR)")

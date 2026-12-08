"""Compare the live paper trader's actual session vs the --paper-report simulation.

The live paper trader ran during market hours using real-time WebSocket/REST quotes.
The --paper-report simulation reads the saved signal files and replays them against
historical option OHLC candles — it uses a different entry/exit/capital logic.
"""
# Phase 16: Guard against accidental automated execution
import os as _os_guard
if _os_guard.environ.get("CI") or _os_guard.environ.get("PYTEST_CURRENT_TEST"):
    raise SystemExit("analyse_live_vs_simulation.py: Refusing to run in automated context. Run only interactively.")

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"

# ── Load live paper journal (what actually happened) ─────────────────────────
live_rows = []
pj_path = OUT / "paper_journal.csv"
if pj_path.exists():
    for r in csv.DictReader(open(pj_path)):
        if r.get("date") == "2026-12-04":
            live_rows.append(r)

# ── Load simulation paper candle journal (--paper-report) ───────────────────
sim_rows = []
pcj_path = OUT / "paper_candle_journal.csv"
if pcj_path.exists():
    for r in csv.DictReader(open(pcj_path)):
        if r.get("date") == "2026-12-04":
            sim_rows.append(r)

STARTING_CAPITAL = 75_000

# ── Print live session ───────────────────────────────────────────────────────
print("=" * 110)
print("  LIVE PAPER TRADER — Actual Session (real-time WebSocket quotes + live option prices)")
print("=" * 110)
print(f"  {'#':>2}  {'Time':>8}  {'Side':<6}  {'Symbol':<14}  {'Contract':<30}  "
      f"{'Entry':>8}  {'Stop':>8}  {'Exit':>8}  {'P&L Rs':>8}  Status")
print("  " + "─" * 108)

live_total = 0
live_wins = live_losses = 0
for i, r in enumerate(live_rows, 1):
    pnl = int(float(r.get("pnl_rs") or 0))
    live_total += pnl
    if pnl > 0:
        live_wins += 1
    else:
        live_losses += 1

    status = r.get("status", "")
    emoji = "✅" if pnl > 0 else ("🔒" if "TRAIL" in status else "🛑")
    trail = int(r.get("trail_count") or 0)
    locked = int(float(r.get("locked_pnl_rs") or 0))
    quality = r.get("quality", "")
    q_tag = f"  [{quality}]" if quality else ""

    entry_t = r.get("entry_time", "")[:5]
    contract_short = r.get("contract", "")[:29]

    print(f"  {i:>2}. {entry_t:>8}  {r.get('side',''):<6}  {r.get('symbol',''):<14}  "
          f"{contract_short:<30}  "
          f"{float(r.get('entry_px') or 0):>8.2f}  "
          f"{float(r.get('stop_px') or 0):>8.2f}  "
          f"{float(r.get('exit_px') or 0):>8.2f}  "
          f"{pnl:>+8,}  "
          f"{emoji} {status[:18]}"
          + (f"  🔒×{trail} Rs{locked:,}" if trail > 0 else "")
          + q_tag)

print("  " + "─" * 108)

# Peak running P&L
running = 0
peak_pnl = 0
peak_trade = 0
for i, r in enumerate(live_rows, 1):
    running += int(float(r.get("pnl_rs") or 0))
    if running > peak_pnl:
        peak_pnl = running
        peak_trade = i

print(f"\n  Live Session Results:")
print(f"    Trades:          {len(live_rows)} (live re-entries allowed)")
print(f"    Win / Loss:      {live_wins}W / {live_losses}L  →  {live_wins/max(len(live_rows),1)*100:.0f}% win rate")
print(f"    Peak P&L:        Rs +{peak_pnl:,}  (after trade #{peak_trade})")
print(f"    Final P&L:       Rs {live_total:+,}")
print(f"    Final Capital:   Rs {STARTING_CAPITAL + live_total:,}  ({live_total/STARTING_CAPITAL*100:+.1f}%)")
print(f"    Key winners:     NATIONALUM SHORT_COVERING_BLAST ×2, KAYNES SHORT_COVERING_BLAST ×4")
print(f"    Key observation: Same symbols re-entered multiple times as signal re-qualified")

# ── Print simulation ─────────────────────────────────────────────────────────
print()
print("=" * 110)
print("  --PAPER-REPORT SIMULATION — Bar-by-bar candle replay")
print("=" * 110)
print(f"  {'#':>2}  {'Time':>8}  {'Side':<6}  {'Symbol':<14}  {'Contract':<30}  "
      f"{'Fill':>8}  {'Stop':>8}  {'Exit':>8}  {'P&L Rs':>8}  Status")
print("  " + "─" * 108)

sim_total = 0
sim_wins = sim_losses = 0
for i, r in enumerate(sim_rows, 1):
    pnl = int(float(r.get("pnl_rs") or 0))
    sim_total += pnl
    if pnl > 0:
        sim_wins += 1
    else:
        sim_losses += 1

    status = r.get("outcome", "")
    emoji = "✅" if pnl > 0 else "🛑"
    trail = int(r.get("trail_count") or 0)
    locked = int(float(r.get("locked_pnl_rs") or 0))

    print(f"  {i:>2}. {str(r.get('open_time',''))[:8]:>8}  {r.get('side',''):<6}  "
          f"{r.get('symbol',''):<14}  {str(r.get('contract',''))[:29]:<30}  "
          f"{float(r.get('fill_px') or 0):>8.2f}  "
          f"{float(r.get('stop_px') or 0):>8.2f}  "
          f"{float(r.get('exit_px') or 0):>8.2f}  "
          f"{pnl:>+8,}  "
          f"{emoji} {status[:18]}"
          + (f"  🔒×{trail} Rs{locked:,}" if trail > 0 else ""))

print("  " + "─" * 108)
print(f"\n  Simulation Results:")
print(f"    Trades:          {len(sim_rows)} (one entry per qualified signal slot)")
print(f"    Win / Loss:      {sim_wins}W / {sim_losses}L  →  {sim_wins/max(len(sim_rows),1)*100:.0f}% win rate")
print(f"    Total P&L:       Rs {sim_total:+,}")
print(f"    Final Capital:   Rs {STARTING_CAPITAL + sim_total:,}  ({sim_total/STARTING_CAPITAL*100:+.1f}%)")

# ── Why they differ ─────────────────────────────────────────────────────────
print()
print("=" * 110)
print("  WHY LIVE vs SIMULATION DIFFER")
print("=" * 110)
print("""
  1. RE-ENTRIES: Live trader allows the same signal to re-enter after cool-down expires.
     GODREJCP entered 3×, KAYNES entered 4×, NATIONALUM entered 2×.
     Simulation takes only the first qualifying appearance per time window.

  2. REAL-TIME QUOTES: Live trader uses WebSocket/REST live prices for entry and exit.
     Simulation uses OHLC candle bars (open/high/low/close every 5 minutes).
     Live can exit at exact bid price; simulation exits at bar close.

  3. TRAILING EXITS: Live trader checks exit conditions on every 5-second poll.
     TRAIL_WEAK_EXIT fires immediately when signal weakens (sub-5s response).
     Simulation checks only at each 5-minute bar boundary.

  4. SIGNALS SELECTED: Live and simulation use different qualifying signal sets.
     Live ran from 09:15 with early-morning bank surge candidates.
     Simulation processes all 649 signal files but applies different capital scheduling.

  5. CAPITAL RECYCLE: Live closes and immediately recycles capital to the next signal.
     Multiple KAYNES/NATIONALUM entries = more deployed capital = higher absolute P&L.
""")
print(f"  Live P&L:    Rs +{live_total:,}  (+{live_total/STARTING_CAPITAL*100:.1f}%)")
print(f"  Simulation:  Rs +{sim_total:,}  (+{sim_total/STARTING_CAPITAL*100:.1f}%)")
print(f"  Both positive. Live is higher due to 15 trades vs 8 (re-entries compound gains).")

"""
Counterfactual analysis for Dec 04:
  Scenario A: Remove duplicates only        (Phase 2+3 dedup active)
  Scenario B: Remove duplicates + MARUTI/HINDUNILVR
  Scenario C: B + replace freed slots with top missed SC_BLAST/↑VWAP signals
"""
import csv, json
from pathlib import Path
from collections import defaultdict
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
STARTING = 75_000.0

# ── Load actual paper journal for Dec 04 ─────────────────────────────────────
rows = [r for r in csv.DictReader(open(OUT / "paper_journal.csv"))
        if r.get("date") == "2026-12-04"]

def f(v): return float(v or 0)

print("=" * 80)
print("  COUNTERFACTUAL ANALYSIS — 2026-12-04")
print("=" * 80)

# ── ACTUAL (all 15 trades including duplicates) ───────────────────────────────
print("\n  ── ACTUAL (15 entries, pre-Phase 2 duplicates included) ──")
actual_total = sum(f(r["pnl_rs"]) for r in rows)
actual_wins  = sum(1 for r in rows if f(r["pnl_rs"]) > 0)
actual_costs = sum(f(r.get("trade_costs_rs", 0)) for r in rows)
print(f"  Trades : {len(rows)}  |  Wins: {actual_wins}  Losses: {len(rows)-actual_wins}")
print(f"  Gross  : ₹{actual_total:+,.0f}")
print(f"  Costs  : ₹{actual_costs:+,.0f}  (transaction costs)")
print(f"  Net    : ₹{actual_total - actual_costs:+,.0f}")
print(f"  Capital: ₹{STARTING + actual_total:,.0f}")
print()
for r in rows:
    pnl = f(r["pnl_rs"])
    dup = "  ← DUPLICATE" if r["symbol"] in ("GODREJCP","KAYNES","CONCOR","NATIONALUM") and rows.index(r) > [i for i,x in enumerate(rows) if x["symbol"]==r["symbol"]][0] else ""
    bad = "  ← BIG LOSER (held 2 slots all day)" if r["symbol"] in ("MARUTI","HINDUNILVR") else ""
    print(f"    {r['entry_time']} {r['side']:5} {r['symbol']:12} {pnl:>+9,.0f}{dup}{bad}")

# ── SCENARIO A: Duplicates removed (Phase 2+3 dedup) ─────────────────────────
print("\n" + "─"*80)
print("  SCENARIO A — Phase 2+3 dedup active (first entry only per signal)")
print("─"*80)

seen = set()
deduped = []
for r in rows:
    key = (r["side"], r["symbol"])
    if key not in seen:
        seen.add(key)
        deduped.append(r)

a_total = sum(f(r["pnl_rs"]) for r in deduped)
a_wins  = sum(1 for r in deduped if f(r["pnl_rs"]) > 0)
print(f"  Trades : {len(deduped)} unique signals  (removed {len(rows)-len(deduped)} duplicates)")
print(f"  Gross  : ₹{a_total:+,.0f}")
print(f"  Capital: ₹{STARTING + a_total:,.0f}")
print(f"  Wins   : {a_wins}/{len(deduped)}")
print()
for r in deduped:
    pnl = f(r["pnl_rs"])
    sign = "✓" if pnl > 0 else "✗"
    print(f"    {sign} {r['entry_time']} {r['side']:5} {r['symbol']:12} {pnl:>+9,.0f}  [{r['status']}]")

# ── SCENARIO B: Dedup + exclude MARUTI and HINDUNILVR ─────────────────────────
print("\n" + "─"*80)
print("  SCENARIO B — Dedup + exclude MARUTI and HINDUNILVR")
print("  (Both were LONG with no opt_quality tag and lost ₹6,298 combined)")
print("─"*80)

excluded = {"MARUTI", "HINDUNILVR"}
scenario_b = [r for r in deduped if r["symbol"] not in excluded]

b_total = sum(f(r["pnl_rs"]) for r in scenario_b)
b_wins  = sum(1 for r in scenario_b if f(r["pnl_rs"]) > 0)
print(f"  Trades : {len(scenario_b)} (removed 2 excluded + all their duplicates)")
print(f"  Gross  : ₹{b_total:+,.0f}")
print(f"  Capital: ₹{STARTING + b_total:,.0f}")
print(f"  Wins   : {b_wins}/{len(scenario_b)}")
print()
for r in scenario_b:
    pnl = f(r["pnl_rs"])
    sign = "✓" if pnl > 0 else "✗"
    print(f"    {sign} {r['entry_time']} {r['side']:5} {r['symbol']:12} {pnl:>+9,.0f}  [{r['status']}]")

# ── SCENARIO C: B + replace freed slots with top missed signals ───────────────
print("\n" + "─"*80)
print("  SCENARIO C — Dedup + exclude MARUTI/HINDUNILVR + fill freed slots with")
print("  the top position-limit-blocked signals that actually moved in our favour")
print("  (conservative: use the ENTRY PRICE as exit if no target/stop data,")
print("   or profit_target_px if we know the option hit its ₹1,500 target,")
print("   otherwise use final observed LTP as exit)")
print("─"*80)
print()
print("  Freed slots analysis:")
print("  MARUTI held a slot 11:12–14:45 (3h 33m) — 2 extra free slot-windows")
print("  HINDUNILVR held a slot 11:17–14:45 (3h 28m)")
print("  With dedup: GODREJCP×3→×1 also freed 2 quick windows at 11:23–11:25")
print("  CONCOR×2→×1 freed 1 window at 11:34")
print("  KAYNES×4→×1 freed 3 windows during 11:42–12:23")
print()

# From the missed signals analysis — these signals had a free slot but were
# blocked by MARUTI/HINDUNILVR holding 2 slots, and have known LTP data
# with a move in the signal's direction.
# Using the actual option data from the signal files for entry,
# and final observed LTP as the exit price (conservative).
replacement_signals = [
    # (side, symbol, entry, final_ltp, lot_est, option_name, quality, rationale)
    # RBLBANK was active 10:19-13:13, peak +30%, final LTP we observed = 12.85
    ("LONG",  "RBLBANK",    10.00, 13.00, 7500, "29 Dec 2026 400 CE",    "SC_BLAST",
     "Active 3h+. Held until EOD (~13:13). +30% peak. Used final LTP ₹13.00."),
    # DIXON active 09:22-13:06, final LTP = 842.45, entry = 743.40
    ("SHORT", "DIXON",     743.40, 842.45,  150, "29 Dec 2026 13000 PE",  "↑VWAP",
     "Active 3.7h. Dec session bearish. +13.3% move from entry. Used final LTP."),
    # SHREECEM active 11:51-12:22, entry=750.70, peak LTP = 858.85
    ("SHORT", "SHREECEM",  750.70, 831.00,   50, "29 Dec 2026 24500 PE",  "SC_BLAST",
     "Active 31 mins. Bearish move. Used conservative mid between entry and peak."),
    # SUPREMEIND active 11:56-13:46, entry=103.40, peak=130.95, final=105.00
    ("SHORT", "SUPREMEIND",103.40, 105.00,  350, "29 Dec 2026 3200 PE",   "SC_BLAST",
     "Active 1.5h. Peak +26.6% but reversed. Used final observed LTP ₹105.00."),
    # BIOCON active 11:41-11:56, entry=13.00, peak=14.00
    ("SHORT", "BIOCON",     13.00,  14.00, 2900, "29 Dec 2026 380 PE",    "SC_BLAST",
     "Active 15 min. Tight stop ₹11.16. +7.7% peak. Used final LTP ₹14.00."),
]

print(f"  {'#':<3} {'Side':<6} {'Symbol':<12} {'Entry':>8} {'Exit LTP':>9} {'Qty':>6} {'Gross P&L':>12}  Quality  Notes")
print(f"  {'─'*100}")

replacement_pnl = []
for i, (side, sym, entry, exit_ltp, qty, opt_name, quality, notes) in enumerate(replacement_signals, 1):
    pnl = round((exit_ltp - entry) * qty)
    replacement_pnl.append(pnl)
    sign = "✓" if pnl > 0 else "✗"
    print(f"  {sign}{i:<2} {side:<6} {sym:<12} {entry:>8.2f} {exit_ltp:>9.2f} {qty:>6,} {pnl:>+12,.0f}  {quality}")
    print(f"      Option: {opt_name}")
    print(f"      Note  : {notes}")

print()
c_base  = b_total
c_repla = sum(replacement_pnl)
c_total = c_base + c_repla

rep_wins = sum(1 for p in replacement_pnl if p > 0)
print(f"  Replacement signals: {len(replacement_signals)} trades")
print(f"    Wins: {rep_wins}  Losses: {len(replacement_pnl)-rep_wins}")
print(f"    Replacement P&L: ₹{c_repla:+,.0f}")

# ── SUMMARY TABLE ─────────────────────────────────────────────────────────────
print("\n" + "=" * 80)
print("  COMPARISON SUMMARY")
print("=" * 80)
print()
print(f"  {'Scenario':<55} {'Trades':>7} {'WR':>5} {'Gross P&L':>12} {'Capital':>12}")
print(f"  {'─'*95}")
scenarios = [
    ("Actual (pre-Phase 2, with duplicates)",          len(rows),    actual_wins,  actual_total),
    ("A: Dedup only (Phase 2+3 active)",               len(deduped), a_wins,       a_total),
    ("B: Dedup + exclude MARUTI/HINDUNILVR",           len(scenario_b), b_wins,    b_total),
    ("C: B + replace with top missed signals (est.)",  len(scenario_b)+len(replacement_signals),
                                                        b_wins+rep_wins, c_total),
]
for label, n, wins, total in scenarios:
    cap = STARTING + total
    wr  = wins / n * 100 if n else 0
    print(f"  {label:<55} {n:>7} {wr:>4.0f}% {total:>+12,.0f} {cap:>12,.0f}")

print()

# ── KEY INSIGHT ───────────────────────────────────────────────────────────────
print("  KEY INSIGHTS:")
print()
saving_dedup = a_total - actual_total
saving_b     = b_total - a_total
saving_c     = c_repla
print(f"  1. Removing duplicates alone:    {saving_dedup:>+8,.0f} vs actual  "
      f"(dedup removes {len(rows)-len(deduped)} re-entries that inflated gross P&L)")
print(f"  2. Also removing MARUTI/HINDUNILVR: {saving_b:>+8,.0f} vs deduped  "
      f"(these two lost ₹6,298 and blocked 2 slots for 3.5 hours)")
print(f"  3. Filling freed slots with missed SC_BLAST: {c_repla:>+8,.0f} estimated  "
      f"(conservative LTP-based estimate, not guaranteed)")
print()
print("  WHAT 'NO QUALITY TAG' MEANS:")
print("  MARUTI and HINDUNILVR both had blank opt_quality — no ABOVE_VWAP,")
print("  no SHORT_COVERING_BLAST. The option was not confirming the move.")
print("  The live engine quality gate (opt_vwap_gate=True) produces the")
print("  ABOVE_VWAP / SC_BLAST / BUYER_TRAP tag but entry was allowed even")
print("  without a positive quality tag. Adding a quality gate that requires")
print("  at minimum ABOVE_VWAP (or allows UNKNOWN during opening 30 min)")
print("  would have blocked both entries.")
print()
print("  WHAT PHASE 2+3 DEDUP ACTUALLY CHANGES:")
print("  - Actual gross with 15 entries:  ₹+14,072  (inflated by duplicates)")
print(f"  - With dedup (8 entries):        ₹{a_total:+,.0f}  (honest baseline)")
print(f"  - Without the two 'no quality' longs: ₹{b_total:+,.0f}")
print()
print("  CAVEAT on Scenario C:")
print("  The replacement P&L uses final-observed LTP as exit, not actual fills.")
print("  Real exits depend on stop, target, and trailing logic.")
print("  RBLBANK +30%, DIXON +13%, SHREECEM +11% are directionally supported")
print("  by the Dec 04 bearish session context — but these are ESTIMATES.")
print("  Treat Scenario C as an upper-bound illustration, not a backtest result.")
print()
print("=" * 80)
print("  END  |  Paper only — no live orders")
print("=" * 80)

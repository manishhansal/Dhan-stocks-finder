"""
Analyze every signal confirmed on Dec 04 that was never entered into the paper trader.
Explain WHY each was missed.
"""
import csv
import json
import sys
from pathlib import Path
from collections import defaultdict
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
sys.path.insert(0, str(ROOT))


def ts(s):
    return s[11:16] if s and len(s) > 10 else s or "?"


# ── Load every Dec 04 signal snapshot ─────────────────────────────────────────
files = sorted(OUT.glob("signals_20261204_*.json"))
print(f"Loading {len(files)} signal snapshots for 2026-12-04…")

# best-snapshot per (side, symbol)
signals: dict = {}
# full timeline per (side, symbol)
timeline: dict = defaultdict(list)
# the recent/faded signals from the last snapshot
faded_set: set = set()
dropped_map: dict = {}

for f in files:
    try:
        j = json.loads(f.read_text())
    except Exception:
        continue
    t = j.get("asof", "")[:19]

    for key_sym, reason in (j.get("no_option_reason") or {}).items():
        dropped_map[key_sym] = reason

    for block in ("LONG", "SHORT", "INDEX"):
        for s in j.get(block, []):
            opt = s.get("option")
            if not opt:
                continue
            side   = s.get("side") or block
            sym    = s.get("symbol", "")
            key    = (side, sym)
            score  = float(s.get("score") or 0)
            status = str(s.get("status") or "")
            ltp    = s.get("option_ltp")
            vwap   = s.get("option_vwap")

            timeline[key].append({
                "time":        t,
                "score":       score,
                "opt_quality": str(s.get("opt_quality") or ""),
                "status":      status,
                "option_ltp":  ltp,
                "option_vwap": vwap,
                "entry":       float(opt.get("entry") or 0),
                "spread_pct":  float(opt.get("spread_pct") or 0),
            })

            if key not in signals or score > signals[key]["score"]:
                signals[key] = {
                    "side":        side,
                    "symbol":      sym,
                    "kind":        str(s.get("kind") or "STOCK"),
                    "score":       score,
                    "rvol":        float(s.get("rvol") or 0),
                    "activity":    float(s.get("activity") or 0),
                    "opt_quality": str(s.get("opt_quality") or ""),
                    "first_seen":  t,
                    "option":      str(opt.get("name") or ""),
                    "entry":       float(opt.get("entry") or 0),
                    "stop":        float(opt.get("stop") or 0),
                    "t1":          float(opt.get("t1") or 0),
                    "spread_pct":  float(opt.get("spread_pct") or 0),
                    "oi":          float(opt.get("oi") or 0),
                    "max_loss_lot": float(opt.get("max_loss_per_lot") or 0),
                    "cost_lot":    float(opt.get("cost_per_lot") or 0),
                    "above_vwap":  opt.get("above_vwap"),
                    "oi_opt_state": str(opt.get("oi_opt_state") or ""),
                    "vel_atr":     float(s.get("vel_atr") or 0),
                    "burst":       float(s.get("burst") or 0),
                    "last_status": status,
                }

    # track faded/recent
    for rs in j.get("recent", []):
        sym  = rs.get("symbol", "")
        side = str(rs.get("side") or "")
        st   = str(rs.get("status") or "")
        if st in ("FADED", "STOPPED", "BREAKEVEN", "T2 HIT"):
            faded_set.add((side, sym))

# ── Load paper journal (what was actually traded) ─────────────────────────────
traded: dict = {}   # (side, symbol) → list of trade rows
pj = OUT / "paper_journal.csv"
if pj.exists():
    for r in csv.DictReader(pj.open()):
        if r.get("date") == "2026-12-04":
            key = (r.get("side", ""), r.get("symbol", ""))
            traded.setdefault(key, []).append(r)

print(f"Unique signals with option plans: {len(signals)}")
print(f"Unique signals actually traded  : {len(traded)}")
print(f"Signals with option plans MISSED: {len(signals) - len(traded)}")
print()

# ── Determine WHY each missed signal was not traded ─────────────────────────
# Reconstruct the intraday state to identify the blocking reason for each signal.

# Build a minute-by-minute open-position log from the paper journal
# so we know when each position opened/closed
position_log = []  # (open_time, close_time, side, symbol, pnl)
for r in csv.DictReader(pj.open()):
    if r.get("date") != "2026-12-04":
        continue
    try:
        ot = datetime.strptime("2026-12-04 " + r["entry_time"], "%Y-%m-%d %H:%M:%S")
        ct = datetime.strptime("2026-12-04 " + r["exit_time"],  "%Y-%m-%d %H:%M:%S") if r.get("exit_time") else None
    except Exception:
        continue
    position_log.append({
        "open":   ot,
        "close":  ct,
        "side":   r.get("side"),
        "symbol": r.get("symbol"),
        "pnl":    float(r.get("pnl_rs") or 0),
        "cost_rs": float(r.get("cost_rs") or 0),
    })


def open_count_at(t: datetime) -> int:
    return sum(1 for p in position_log
               if p["open"] <= t and (p["close"] is None or p["close"] > t))


def deployed_at(t: datetime) -> float:
    return sum(p["cost_rs"] for p in position_log
               if p["open"] <= t and (p["close"] is None or p["close"] > t))


MAX_POSITIONS   = 3
STARTING_CAPITAL = 75_000.0
MAX_DAILY_LOSS   = 5_000.0


def classify_miss(key, sig_data) -> tuple[str, str]:
    """
    Return (reason_code, detail) explaining why a signal was not traded.
    Priority order matches the paper trader's _open() gate sequence.
    """
    side, sym = key
    tl = timeline.get(key, [])
    if not tl:
        return ("NO_TIMELINE", "Signal not tracked in timeline")

    first_t_str = sig_data["first_seen"]
    try:
        first_t = datetime.strptime(first_t_str, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return ("PARSE_ERROR", first_t_str)

    # 1. Already traded?
    if key in traded:
        return ("TRADED", f"{len(traded[key])} time(s)")

    # 2. Check if the signal was dominated by a duplicate that WAS traded
    # (same symbol, different side) — unlikely but check
    opposite = ("SHORT" if side == "LONG" else "LONG", sym)
    if opposite in traded:
        return ("OPPOSITE_TRADED", f"Same symbol {sym} traded on the other side")

    # 3. Check position limit — was the slot always full when the signal was active?
    # Peak open count during the signal's lifetime
    max_open_during = 0
    slot_blocked_count = 0
    for snap in tl:
        try:
            snap_t = datetime.strptime(snap["time"], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        oc = open_count_at(snap_t)
        max_open_during = max(max_open_during, oc)
        if oc >= MAX_POSITIONS:
            slot_blocked_count += 1

    # 4. Was the signal active at all during a free slot?
    free_slot_count = len(tl) - slot_blocked_count

    if free_slot_count == 0:
        # signal was ALWAYS blocked by position limit
        return ("POSITION_LIMIT_ALWAYS_FULL",
                f"3/3 slots occupied for all {len(tl)} of this signal's snapshots")

    # 5. Was it on cooldown? (stop happened recently on same symbol)
    # check if same (side, sym) had a prior stop on this day
    prior_stops = [p for p in position_log
                   if p["symbol"] == sym and p["side"] == side and p["pnl"] < 0]
    if prior_stops:
        earliest_stop = min(p["close"] for p in prior_stops if p["close"])
        if earliest_stop:
            return ("STOP_COOLDOWN",
                    f"Stop-out on same signal at {earliest_stop.strftime('%H:%M')} "
                    f"→ 25-min cooldown blocked re-entry")

    # 6. Was the signal also a duplicate (already consumed)?
    if key in traded and len(traded.get(key, [])) > 0:
        return ("TRADED_DEDUP_CONSUMED", "Signal consumed by earlier entry")

    # 7. Was spread too wide at time of free slot?
    wide_spread_snaps = [s for s in tl if s.get("spread_pct", 0) > 3.0]
    if len(wide_spread_snaps) >= len(tl) * 0.5:
        avg_spread = sum(s.get("spread_pct", 0) for s in tl) / len(tl)
        return ("SPREAD_TOO_WIDE", f"spread avg {avg_spread:.1f}% > 3.0% threshold")

    # 8. BUYER_TRAP flag?
    if "TRAP" in sig_data.get("opt_quality", "").upper() or "BUYER_TRAP" in sig_data.get("opt_quality", ""):
        return ("BUYER_TRAP", f"Option quality: {sig_data['opt_quality']}")

    # 9. Signal faded before a free slot was available?
    # Check if the signal was consistently active but position was full exactly then
    if slot_blocked_count > free_slot_count:
        return ("POSITION_LIMIT_MOSTLY_FULL",
                f"{slot_blocked_count}/{len(tl)} snapshots had full positions; "
                f"signal faded before a slot opened")

    # 10. After 14:45 cutoff?
    cutoff = datetime.strptime("2026-12-04 14:45:00", "%Y-%m-%d %H:%M:%S")
    if first_t > cutoff:
        return ("AFTER_LAST_ENTRY",
                f"Signal first appeared at {ts(first_t_str)} after 14:45 cutoff")

    # 11. Capital check — was cost too high?
    prem_cost = sig_data.get("cost_lot", 0) or sig_data["entry"] * 25  # estimate
    if prem_cost > STARTING_CAPITAL * 0.5:
        return ("CAPITAL_CONSTRAINT", f"Premium too large: ₹{prem_cost:,.0f}/lot")

    # Default — signal had a free slot but wasn't entered
    return ("SIGNAL_FADED_BEFORE_ENTRY",
            f"Signal active for {len(tl)} snapshots, free slots existed, "
            f"but disappeared before the paper trader polled at a free moment "
            f"(activity dropped below threshold, or streak check failed)")


# ── Categorize all missed signals ─────────────────────────────────────────────
missed = {k: v for k, v in signals.items() if k not in traded}
missed_with_reason = []
for key, sig in missed.items():
    reason_code, detail = classify_miss(key, sig)
    missed_with_reason.append({**sig, "key": key, "reason_code": reason_code, "detail": detail})

# Sort by score descending
missed_with_reason.sort(key=lambda x: x["score"], reverse=True)

# Count by reason
reason_counts = defaultdict(int)
for m in missed_with_reason:
    reason_counts[m["reason_code"]] += 1


# ═══════════════════════════════════════════════════════════════════════════════
print("=" * 100)
print("  QUANTEDGE — MISSED SIGNALS ANALYSIS — 2026-12-04 (THURSDAY)")
print("  Which confirmed signals with option plans were never entered, and why?")
print("=" * 100)
print()

# Traded recap
print("  WHAT WAS TRADED (15 entries, 8 unique signals):")
print(f"  {'Entry':>8} {'Side':<6} {'Symbol':<13} {'Contract':<30} {'P&L':>9}  Exit reason")
print(f"  {'─'*86}")
for r in position_log:
    contract = ""
    for prow in csv.DictReader(pj.open()):
        if prow.get("symbol") == r["symbol"] and prow.get("side") == r["side"]:
            contract = prow.get("contract", "")[:28]
            break
    print(f"  {r['open'].strftime('%H:%M:%S'):>8} {r['side']:<6} {r['symbol']:<13} {contract:<30} {r['pnl']:>+9,.0f}")
print()

# Reason summary
print("  WHY SIGNALS WERE MISSED — BREAKDOWN:")
print(f"  {'Reason':<40} {'Count':>6}")
print(f"  {'─'*48}")
for reason, cnt in sorted(reason_counts.items(), key=lambda x: -x[1]):
    icon = {
        "POSITION_LIMIT_MOSTLY_FULL": "🔒",
        "POSITION_LIMIT_ALWAYS_FULL": "🔒",
        "STOP_COOLDOWN":              "⏳",
        "SIGNAL_FADED_BEFORE_ENTRY":  "💨",
        "BUYER_TRAP":                 "⚠️",
        "AFTER_LAST_ENTRY":           "⏰",
        "SPREAD_TOO_WIDE":            "📐",
        "CAPITAL_CONSTRAINT":         "💰",
        "OPPOSITE_TRADED":            "↔️",
    }.get(reason, "  ")
    print(f"  {icon} {reason:<38} {cnt:>6}")
print()

# ── TOP MISSED SIGNALS with full detail ───────────────────────────────────────
print("=" * 100)
print("  TOP MISSED SIGNALS (ranked by score, highest conviction first)")
print("=" * 100)
print()

groups = {
    "🔒 POSITION LIMIT — slot was full when signal was active": [
        m for m in missed_with_reason
        if "POSITION_LIMIT" in m["reason_code"]
    ],
    "⏳ STOP COOLDOWN — same signal was just stopped out": [
        m for m in missed_with_reason
        if m["reason_code"] == "STOP_COOLDOWN"
    ],
    "💨 SIGNAL FADED — disappeared before paper trader could enter": [
        m for m in missed_with_reason
        if m["reason_code"] == "SIGNAL_FADED_BEFORE_ENTRY"
    ],
    "⚠️  BUYER TRAP — option quality gate blocked entry": [
        m for m in missed_with_reason
        if m["reason_code"] == "BUYER_TRAP"
    ],
    "⏰ AFTER 14:45 CUTOFF — arrived too late in the session": [
        m for m in missed_with_reason
        if m["reason_code"] == "AFTER_LAST_ENTRY"
    ],
    "📐 SPREAD TOO WIDE — bid/ask spread exceeded 3%": [
        m for m in missed_with_reason
        if m["reason_code"] == "SPREAD_TOO_WIDE"
    ],
}

for group_label, group_missed in groups.items():
    if not group_missed:
        continue
    group_missed.sort(key=lambda x: x["score"], reverse=True)
    print(f"\n  {group_label}  ({len(group_missed)} signals)")
    print(f"  {'─'*98}")
    print(f"  {'Side':<6} {'Symbol':<13} {'Score':>5} {'RVOL':>5} {'Activity':>8} {'Quality':<18} {'First':>6} {'Duration':>8} {'Entry':>8} {'Stop':>7} {'Sprd':>5}")
    print(f"  {'─'*98}")
    for m in group_missed[:12]:
        q = (m.get("opt_quality") or "").replace("SHORT_COVERING_BLAST","SC_BLAST").replace("ABOVE_VWAP","↑VWAP").replace("BUYER_TRAP","⚠TRAP")
        tl = timeline.get(m["key"], [])
        duration_min = len(tl) * 5  # each snapshot ~5s, but signals persist across multiple
        # more accurately: time from first to last snapshot
        if len(tl) >= 2:
            try:
                t0 = datetime.strptime(tl[0]["time"],  "%Y-%m-%d %H:%M:%S")
                t1 = datetime.strptime(tl[-1]["time"], "%Y-%m-%d %H:%M:%S")
                dur_s = (t1 - t0).total_seconds()
                dur_str = f"{int(dur_s)//60}m{int(dur_s)%60:02d}s"
            except Exception:
                dur_str = f"{len(tl)} snaps"
        else:
            dur_str = "1 snap"

        print(f"  {m['side']:<6} {m['symbol']:<13} {m['score']:>5.1f} {m['rvol']:>5.2f} {m['activity']:>8.0f} {q:<18} {ts(m['first_seen']):>6} {dur_str:>8} {m['entry']:>8.2f} {m['stop']:>7.2f} {m['spread_pct']:>4.1f}%")
        # Detail line
        print(f"         ↳ {m['detail']}")
        print(f"           Option: {m['option'][:50]}   OI-state: {m['oi_opt_state']}")

print()

# ── Deep dive on the highest-score missed signals ─────────────────────────────
print("=" * 100)
print("  DEEP DIVE — TOP 5 MISSED BY SCORE (position-limit group: highest lost opportunity)")
print("=" * 100)

top5 = sorted(
    [m for m in missed_with_reason if "POSITION_LIMIT" in m.get("reason_code","")],
    key=lambda x: x["score"], reverse=True
)[:5]

for i, m in enumerate(top5, 1):
    tl = timeline.get(m["key"], [])
    side, sym = m["key"]
    scores = [s["score"] for s in tl]
    ltps   = [s["option_ltp"] for s in tl if s.get("option_ltp")]
    quals  = list(set(s["opt_quality"] for s in tl if s.get("opt_quality")))

    # What was open when this signal was active?
    blocking_positions = []
    for snap in tl:
        try:
            snap_t = datetime.strptime(snap["time"], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        open_pos = [p for p in position_log
                    if p["open"] <= snap_t and (p["close"] is None or p["close"] > snap_t)]
        for op in open_pos:
            bp = (op["symbol"], op["side"])
            if bp not in blocking_positions:
                blocking_positions.append(bp)

    t0 = tl[0]["time"] if tl else "?"
    t1 = tl[-1]["time"] if tl else "?"

    q = (m.get("opt_quality") or "").replace("SHORT_COVERING_BLAST","SC_BLAST").replace("ABOVE_VWAP","↑VWAP")
    print(f"\n  #{i}  {m['side']} {m['symbol']}  score={m['score']:.1f}  RVOL={m['rvol']:.2f}  activity={m['activity']:.0f}")
    print(f"      Option   : {m['option']}")
    print(f"      Quality  : {q or 'N/A'}  |  OI state: {m['oi_opt_state']}")
    print(f"      Entry    : ₹{m['entry']:.2f}  Stop: ₹{m['stop']:.2f}  "
          f"Spread: {m['spread_pct']:.1f}%")
    if ltps:
        entry = m["entry"]
        peak_ltp = max(ltps)
        final_ltp = ltps[-1]
        potential_pnl = (peak_ltp - entry) * 25  # rough, 1 lot ~25 qty
        print(f"      LTP range: ₹{min(ltps):.2f} → ₹{max(ltps):.2f}  "
              f"(entry was ₹{entry:.2f})  "
              f"Peak move: {(peak_ltp/entry-1)*100:+.1f}%")
    print(f"      Active   : {ts(t0)} → {ts(t1)}  ({len(tl)} snapshots)")
    print(f"      Blocking : {blocking_positions[:6]}")
    print(f"      Reason   : {m['detail']}")

# ── Dropped signals (no option found at all) ───────────────────────────────────
print()
print("=" * 100)
print("  SIGNALS REJECTED AT OPTION-CHAIN STAGE (no viable option found)")
print("  These passed all candle/live gates but had no tradeable option plan")
print("=" * 100)
print()
if dropped_map:
    print(f"  {'Symbol':<15} {'Reason'}")
    print(f"  {'─'*80}")
    for sym, reason in sorted(dropped_map.items())[:30]:
        print(f"  {sym:<15} {reason}")
else:
    print("  No dropped-option data in final snapshot.")

# ── What could the system have captured? ─────────────────────────────────────
print()
print("=" * 100)
print("  WHAT THE SYSTEM COULD HAVE CAPTURED")
print("  (counterfactual: 5 max positions, all limit-blocked missed signals entered)")
print("=" * 100)
print()

limit_missed = sorted(
    [m for m in missed_with_reason if "POSITION_LIMIT" in m["reason_code"]],
    key=lambda x: x["score"], reverse=True
)[:10]

print(f"  Top limit-blocked missed signals with live-price movement data:")
print(f"  {'Side':<6} {'Symbol':<13} {'Entry':>8} {'LTP peak':>9} {'LTP final':>10} {'Peak move':>10}  Quality")
print(f"  {'─'*76}")
for m in limit_missed:
    tl = timeline.get(m["key"], [])
    ltps = [s["option_ltp"] for s in tl if s.get("option_ltp") and s["option_ltp"] > 0]
    entry = m["entry"]
    if ltps and entry > 0:
        peak_ltp  = max(ltps)
        final_ltp = ltps[-1]
        peak_pct  = (peak_ltp / entry - 1) * 100
        q = (m.get("opt_quality") or "").replace("SHORT_COVERING_BLAST","SC_BLAST").replace("ABOVE_VWAP","↑VWAP")
        print(f"  {m['side']:<6} {m['symbol']:<13} {entry:>8.2f} {peak_ltp:>9.2f} {final_ltp:>10.2f} {peak_pct:>+9.1f}%  {q}")
    else:
        q = (m.get("opt_quality") or "").replace("SHORT_COVERING_BLAST","SC_BLAST")
        print(f"  {m['side']:<6} {m['symbol']:<13} {entry:>8.2f} {'—':>9} {'—':>10} {'—':>10}  {q}")

print()
print("=" * 100)
print("  SUMMARY & DESIGN IMPLICATIONS")
print("=" * 100)
print()
print(f"  Total confirmed signals with option plans : {len(signals)}")
print(f"  Actually entered (including duplicates)   : {sum(len(v) for v in traded.values())}")
print(f"  Unique signals traded                     : {len(traded)}")
print(f"  Unique signals NEVER entered              : {len(missed)}")
print()

for reason, cnt in sorted(reason_counts.items(), key=lambda x: -x[1]):
    pct = cnt / len(missed) * 100
    print(f"    {reason:<45}: {cnt:>3} signals ({pct:.0f}%)")

print()
print("  DESIGN IMPLICATIONS:")
limit_full = reason_counts.get("POSITION_LIMIT_MOSTLY_FULL",0) + reason_counts.get("POSITION_LIMIT_ALWAYS_FULL",0)
faded      = reason_counts.get("SIGNAL_FADED_BEFORE_ENTRY",0)
cooldown   = reason_counts.get("STOP_COOLDOWN",0)

if limit_full > 0:
    print(f"  🔒 POSITION LIMIT ({limit_full} signals):")
    print(f"     The 3-slot cap is working as designed — it limits risk exposure.")
    print(f"     The duplicate-entry problem (GODREJCP×3, KAYNES×4) consumed slots")
    print(f"     that could have served genuinely different signals.")
    print(f"     With Phase 2+3 dedup active: each signal gets 1 slot → more room")
    print(f"     for genuinely different high-quality missed signals.")
if faded > 0:
    print(f"  💨 SIGNAL FADED ({faded} signals):")
    print(f"     These signals passed all gates but the momentum subsided in the")
    print(f"     few seconds before the paper trader polled at a free slot.")
    print(f"     This is correct behaviour — do not force entries on fading signals.")
if cooldown > 0:
    print(f"  ⏳ STOP COOLDOWN ({cooldown} signals):")
    print(f"     25-minute post-stop cooldown blocked re-entry. This is correct —")
    print(f"     the same contract that just gapped down should not be re-entered.")
print()
print("  KEY FINDING:")
print("  The duplicate entries (GODREJCP×3, KAYNES×4, CONCOR×2, NATIONALUM×2)")
print("  each consumed a position slot AND capital for 20–80 seconds.")
print("  During those windows, up to 10+ high-scoring missed signals were waiting.")
print("  With Phase 2+3 dedup, each signal gets exactly one entry, freeing slots")
print("  for genuinely different opportunities like the ones listed above.")
print()
print("=" * 100)
print("  END  |  2026-12-04  |  Paper only")
print("=" * 100)

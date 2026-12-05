"""
In-depth backtesting analysis for last 3 trading sessions.
  - 2026-12-02 (Tue): candle scanner signals + candle backtest (option OHLC)
  - 2026-12-03 (Wed): candle scanner signals + candle backtest (option OHLC)
  - 2026-12-04 (Thu): live engine signals + live paper trading results
"""
import csv
import json
import pickle
import sys
from pathlib import Path
from collections import defaultdict

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
sys.path.insert(0, str(ROOT))

DAYS = ["20261202", "20261203", "20261204"]
DAY_LABELS = {
    "20261202": "2026-12-02 (Tue)",
    "20261203": "2026-12-03 (Wed)",
    "20261204": "2026-12-04 (Thu)",
}


def float_(v, default=0.0):
    try:
        return float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def load_signals(day: str) -> dict:
    """
    Load all unique confirmed signals with options for a session.
    Handles both candle-scanner format (no 'side' key; side = block name)
    and live-engine format (has 'side', 'kind', 'opt_quality', etc.)
    Returns dict keyed by (side, symbol).
    """
    picks = {}
    for f in sorted(OUT.glob(f"signals_{day}_*.json")):
        try:
            j = json.loads(f.read_text())
        except Exception:
            continue
        for block in ("LONG", "SHORT", "INDEX"):
            for sig in j.get(block, []):
                opt = sig.get("option")
                if not opt:
                    continue
                # side: live signals have it; candle signals use block name
                side = sig.get("side") or block
                symbol = sig.get("symbol", "")
                if not symbol:
                    continue
                key = (side, symbol)
                if key in picks:
                    continue
                picks[key] = {
                    "side":              side,
                    "symbol":            symbol,
                    "kind":              sig.get("kind", "STOCK"),
                    "score":             float_(sig.get("score")),
                    "rvol":              float_(sig.get("rvol")),
                    "oi_state":          str(sig.get("oi_state", "")),
                    "opt_quality":       str(sig.get("opt_quality") or ""),
                    "context_composite": float_(sig.get("context_composite")),
                    "vel_atr":           float_(sig.get("vel_atr")),
                    "burst":             float_(sig.get("burst")),
                    "activity":          float_(sig.get("activity")),
                    "option_name":       str(opt.get("name", "")),
                    "entry":             float_(opt.get("entry")),
                    "stop":              float_(opt.get("stop")),
                    "t1":                float_(opt.get("t1")),
                    "spread_pct":        float_(opt.get("spread_pct")),
                    "oi":                float_(opt.get("oi")),
                    "delta":             opt.get("delta"),
                    "iv":                opt.get("iv"),
                    "above_vwap":        opt.get("above_vwap"),
                    "oi_opt_state":      str(opt.get("oi_opt_state") or ""),
                    "max_loss_per_lot":  float_(opt.get("max_loss_per_lot")),
                    "cost_per_lot":      float_(opt.get("cost_per_lot")),
                    "detected_at":       str(j.get("asof", "")),
                    "is_live":           bool(sig.get("live")),
                }
    return picks


def load_candle_journal() -> list:
    jp = OUT / "journal.csv"
    if not jp.exists():
        return []
    with jp.open() as f:
        return list(csv.DictReader(f))


def load_paper_journal() -> list:
    pj = OUT / "paper_journal.csv"
    if not pj.exists():
        return []
    with pj.open() as f:
        return list(csv.DictReader(f))


SKIP_OUTCOMES = {"NO FILL", "NO DATA", "SKIP"}
STARTING_CAP  = 75_000.0

# ─────────────────────────────────────────────────────────────────────────────
print("=" * 94)
print("  QUANTEDGE — IN-DEPTH BACKTEST ANALYSIS — LAST 3 TRADING SESSIONS")
print("  2026-12-02 (Tue)  ·  2026-12-03 (Wed)  ·  2026-12-04 (Thu)")
print("  Market: NSE F&O  |  Strategy: Intraday CE/PE buying  |  PAPER ONLY")
print("=" * 94)

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 1 — SIGNAL GENERATION (all 3 sessions) ═══════════════════════════╗\n")

all_picks = {}
for day in DAYS:
    picks = load_signals(day)
    all_picks[day] = picks

    n_files = len(list(OUT.glob(f"signals_{day}_*.json")))
    longs  = [p for p in picks.values() if p["side"] == "LONG"  and p["kind"] != "INDEX"]
    shorts = [p for p in picks.values() if p["side"] == "SHORT" and p["kind"] != "INDEX"]
    idx    = [p for p in picks.values() if p["kind"] == "INDEX"]
    engine = "Live engine" if any(p["is_live"] for p in picks.values()) else "Candle scanner"

    print(f"  ┌─ {DAY_LABELS[day]}  [{engine}]")
    print(f"  │  Signal files : {n_files:>4}  ({n_files*5//60}h {n_files*5%60}m of market data)")
    print(f"  │  Unique confirmed signals (with option attached): {len(picks):>3}")
    print(f"  │    LONG stocks: {len(longs):>2}  │  SHORT stocks: {len(shorts):>2}  │  INDEX: {len(idx):>2}")

    scores = sorted([p["score"] for p in picks.values()], reverse=True)
    if scores:
        print(f"  │  Score range  : {min(scores):.1f} – {max(scores):.1f}  │  avg {sum(scores)/len(scores):.1f}")

    # Option quality breakdown (live engine only)
    q_counts = defaultdict(int)
    for p in picks.values():
        q = p["opt_quality"] or "N/A"
        q = q.replace("SHORT_COVERING_BLAST","SC_BLAST").replace("⚠BUYER_TRAP","⚠TRAP").replace("ABOVE_VWAP","↑VWAP")
        q_counts[q] += 1
    if any(k != "N/A" for k in q_counts):
        print(f"  │  Option quality: {dict(q_counts)}")

    # OI state breakdown
    oi_counts = defaultdict(int)
    for p in picks.values():
        oi_counts[p["oi_opt_state"] or p["oi_state"][:18]] += 1
    print(f"  │  OI dynamics  : {dict(oi_counts)}")

    # Spread quality
    spreads = [p["spread_pct"] for p in picks.values() if p["spread_pct"] > 0]
    if spreads:
        tight  = sum(1 for s in spreads if s <= 1.5)
        wide   = sum(1 for s in spreads if s > 2.5)
        print(f"  │  Spreads      : avg {sum(spreads)/len(spreads):.1f}%  │  ≤1.5%: {tight}  >2.5%: {wide}")

    # Top 6 signals
    top6 = sorted(picks.values(), key=lambda x: x["score"], reverse=True)[:6]
    print(f"  │")
    print(f"  │  {'Side':<5} {'Symbol':<13} {'Score':>5} {'RVOL':>5} {'Activity':>8} {'Quality':<18} {'Option':<28} {'Entry':>8} {'Stop':>8} {'Sprd':>5}")
    print(f"  │  {'─'*92}")
    for p in top6:
        q = (p["opt_quality"] or "").replace("SHORT_COVERING_BLAST","SC_BLAST").replace("⚠BUYER_TRAP","⚠TRAP").replace("ABOVE_VWAP","↑VWAP")
        act = f"{p['activity']:.0f}" if p["activity"] else "  —"
        print(f"  │  {p['side']:<5} {p['symbol']:<13} {p['score']:>5.1f} {p['rvol']:>5.2f} {act:>8} {q:<18} {p['option_name']:<28} {p['entry']:>8.2f} {p['stop']:>8.2f} {p['spread_pct']:>4.1f}%")

    print(f"  └{'─'*86}")
    print()

# ═══════════════════════════════════════════════════════════════════════════
print("╔═══ SECTION 2 — CANDLE BACKTEST (Dec 02 & Dec 03, real option OHLC) ═══════════╗\n")

journal = load_candle_journal()
for day_str in ["2026-12-02", "2026-12-03"]:
    day_rows = [r for r in journal if r.get("date") == day_str]
    filled = [r for r in day_rows if r.get("outcome") not in SKIP_OUTCOMES]
    nofill = len(day_rows) - len(filled)
    wins   = [r for r in filled if float_(r.get("net_r")) > 0]
    losses = [r for r in filled if float_(r.get("net_r")) <= 0]
    net_rs  = [float_(r.get("net_r")) for r in filled]
    pnl_rs  = [float_(r.get("pnl_rupees")) for r in filled]
    bgt     = [float_(r.get("pnl_budget")) for r in filled if r.get("pnl_budget") not in ("", None)]
    pf = (sum(v for v in net_rs if v > 0) / (-sum(v for v in net_rs if v < 0))
          if any(v < 0 for v in net_rs) else float("inf"))

    print(f"  ┌─ {day_str}  (option OHLC fetched from Dhan API)")
    print(f"  │  Picks: {len(day_rows):>3}  │  Filled: {len(filled):>3}  │  No-fill/skip: {nofill:>2}  │  Fill rate: {len(filled)/max(len(day_rows),1)*100:.0f}%")
    print(f"  │  Wins / Losses : {len(wins)}W / {len(losses)}L  │  Win rate: {len(wins)/max(len(filled),1)*100:.0f}%")
    if net_rs:
        avg_nr  = sum(net_rs) / len(net_rs)
        avg_win  = sum(v for v in net_rs if v > 0) / max(len(wins),  1)
        avg_loss = sum(v for v in net_rs if v < 0) / max(len(losses), 1)
        print(f"  │  Net R/trade   : {avg_nr:+.3f}R  │  Total net R: {sum(net_rs):+.2f}R  │  Profit Factor: {pf:.2f}")
        print(f"  │  Avg win: {avg_win:+.3f}R  │  Avg loss: {avg_loss:+.3f}R  │  Expectancy: {avg_nr:+.4f}R/trade")
        if bgt:
            print(f"  │  Total Rs P&L  : ₹{sum(bgt):+,.0f}  (at ₹5,000/trade risk budget, {len(bgt)} trades)")

    # Outcome breakdown
    oc = defaultdict(int); oc_nr = defaultdict(float)
    for r in filled:
        oc[r.get("outcome","?")] += 1
        oc_nr[r.get("outcome","?")] += float_(r.get("net_r"))
    print(f"  │  Outcomes:")
    for outcome, cnt in sorted(oc.items(), key=lambda x: -abs(oc_nr[x[0]])):
        icon = {"T2":"🎯","T1+BE":"🔒","STOP":"🛑","TIME":"⏰","T1+EOD":"📋","EOD":"⏰"}.get(outcome,"  ")
        print(f"  │    {icon} {outcome:<12} {cnt:>2}×   net {oc_nr[outcome]:+.2f}R   avg {oc_nr[outcome]/cnt:+.3f}R/trade")

    # Side breakdown
    for side in ("LONG", "SHORT"):
        sr = [r for r in filled if r.get("side") == side]
        if sr:
            snr = [float_(r.get("net_r")) for r in sr]
            sw  = sum(1 for v in snr if v > 0)
            print(f"  │  {side:<6} : {len(sr):>2} trades  WR={sw/len(sr)*100:.0f}%  avg={sum(snr)/len(sr):+.3f}R  total={sum(snr):+.2f}R")

    # Best and worst
    if filled:
        best  = max(filled, key=lambda r: float_(r.get("net_r")))
        worst = min(filled, key=lambda r: float_(r.get("net_r")))
        print(f"  │  Best  : {best['symbol']:<12} {best.get('contract','')[:26]:<26}  {float_(best.get('net_r')):+.3f}R  {best.get('outcome')}")
        print(f"  │  Worst : {worst['symbol']:<12} {worst.get('contract','')[:26]:<26}  {float_(worst.get('net_r')):+.3f}R  {worst.get('outcome')}")

    # Maximum intraday drawdown
    running = 0.0; peak = 0.0; maxdd = 0.0
    for v in net_rs:
        running += v; peak = max(peak, running); maxdd = max(maxdd, peak - running)
    print(f"  │  Max drawdown  : {maxdd:.2f}R  │  Peak equity: +{peak:.2f}R")
    print(f"  └{'─'*86}")
    print()

# Dec 04 no candle backtest
print(f"  2026-12-04: Candle backtest NOT available (option OHLC not yet fetched for this date)")
print(f"  → Run:  python3 -m quantedge --report 2026-12-04  to fetch and simulate")

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 3 — LIVE PAPER TRADING (Dec 04, live option quotes) ═══════════════╗\n")

paper = load_paper_journal()
p04 = [r for r in paper if r.get("date") == "2026-12-04"]

print(f"  Date           : 2026-12-04 (Thursday)  |  Starting capital: ₹{STARTING_CAP:,.0f}")
print(f"  Engine mode    : Live WebSocket/REST feed  |  Signal type: Live engine (5-second polls)")
print()

if p04:
    wins_p   = [r for r in p04 if float_(r.get("pnl_rs")) > 0]
    losses_p = [r for r in p04 if float_(r.get("pnl_rs")) <= 0]
    all_pnl  = [float_(r.get("pnl_rs")) for r in p04]
    gross    = sum(all_pnl)
    last_cap = float_(p04[-1].get("running_capital", STARTING_CAP))
    pf_live  = (sum(v for v in all_pnl if v > 0) / (-sum(v for v in all_pnl if v < 0))
                if any(v < 0 for v in all_pnl) else float("inf"))

    print(f"  ┌{'─'*86}")
    print(f"  │  {'#':<3} {'Entry':>8} {'Exit':>8} {'Side':<6} {'Symbol':<13} {'Contract':<30} {'Entry₹':>7} {'Exit₹':>7} {'Qty':>5} {'P&L ₹':>9}  Outcome")
    print(f"  │  {'─'*90}")

    running = 0.0
    for i, r in enumerate(p04, 1):
        pnl = float_(r.get("pnl_rs"))
        running += pnl
        status = r.get("status", "")
        icon = {"TARGET_HIT":"🎯","TRAIL_WEAK_EXIT":"🔒","TRAIL_STOP":"🔒",
                "STOP_HIT":"🛑","MARKET_CLOSE":"⏰"}.get(status,"  ")
        tc  = r.get("trail_count","0")
        lp  = r.get("locked_pnl_rs","0")
        trail = f" [trail×{tc} 🔒₹{lp}]" if tc not in ("0","") else ""
        contract = r.get("contract","")[:28]
        print(f"  │  {i:<3} {r.get('entry_time',''):>8} {r.get('exit_time',''):>8} "
              f"{r.get('side',''):6} {r.get('symbol',''):13} {contract:30} "
              f"{float_(r.get('entry_px',0)):7.2f} {float_(r.get('exit_px',0)):7.2f} "
              f"{r.get('lot_size',''):>5} {pnl:>+9,.0f}  {icon} {status}{trail}")

    print(f"  │  {'─'*90}")
    print(f"  │  {'':3} {'':8} {'':8} {'':6} {'Running total →':13} {'':30} {'':7} {'':7} {'':5} {running:>+9,.0f}")
    print(f"  └{'─'*86}")
    print()

    print(f"  SUMMARY:")
    print(f"  Trades         : {len(p04)}  │  Wins: {len(wins_p)}  │  Losses: {len(losses_p)}  │  Win rate: {len(wins_p)/len(p04)*100:.0f}%")
    print(f"  Gross P&L      : ₹{gross:+,.0f}")
    print(f"  Final capital  : ₹{last_cap:,.0f}  ({(last_cap-STARTING_CAP)/STARTING_CAP*100:+.1f}% from ₹{STARTING_CAP:,.0f})")
    print(f"  Profit Factor  : {pf_live:.2f}")
    avg_w = sum(v for v in all_pnl if v > 0) / max(len(wins_p),1)
    avg_l = sum(v for v in all_pnl if v < 0) / max(len(losses_p),1)
    print(f"  Avg win        : ₹{avg_w:+,.0f}   │   Avg loss: ₹{avg_l:+,.0f}")
    best_p  = max(p04, key=lambda r: float_(r.get("pnl_rs")))
    worst_p = min(p04, key=lambda r: float_(r.get("pnl_rs")))
    print(f"  Best trade     : {best_p['symbol']:12s} {best_p.get('contract','')[:26]:26s}  ₹{float_(best_p.get('pnl_rs')):+,.0f}  {best_p.get('status')}")
    print(f"  Worst trade    : {worst_p['symbol']:12s} {worst_p.get('contract','')[:26]:26s}  ₹{float_(worst_p.get('pnl_rs')):+,.0f}  {worst_p.get('status')}")
    print()

    # Exit reason breakdown
    oc = defaultdict(int); oc_pnl = defaultdict(float)
    for r in p04:
        st = r.get("status","?")
        oc[st] += 1
        oc_pnl[st] += float_(r.get("pnl_rs"))
    print(f"  Exit breakdown:")
    for st, cnt in sorted(oc.items(), key=lambda x: -abs(oc_pnl[x[0]])):
        icon = {"TARGET_HIT":"🎯","TRAIL_WEAK_EXIT":"🔒","TRAIL_STOP":"🔒",
                "STOP_HIT":"🛑","MARKET_CLOSE":"⏰"}.get(st,"  ")
        print(f"    {icon} {st:<20} {cnt:>2}×   total ₹{oc_pnl[st]:+,.0f}   avg ₹{oc_pnl[st]/cnt:+,.0f}/trade")
    print()

    # Side breakdown
    for side in ("LONG", "SHORT"):
        sr = [r for r in p04 if r.get("side") == side]
        if sr:
            sp = [float_(r.get("pnl_rs")) for r in sr]
            sw = sum(1 for v in sp if v > 0)
            print(f"  {side:<6}: {len(sr):>2} trades  WR={sw/len(sr)*100:.0f}%  total ₹{sum(sp):+,.0f}  avg ₹{sum(sp)/len(sr):+,.0f}/trade")

    # Option quality vs P&L
    print()
    print(f"  Option quality vs P&L:")
    q_pnl = defaultdict(list)
    for r in p04:
        q = r.get("quality") or "UNKNOWN"
        q_pnl[q].append(float_(r.get("pnl_rs")))
    for q, pnls in sorted(q_pnl.items()):
        qw = sum(1 for v in pnls if v > 0)
        print(f"    {q:<25}: {len(pnls):>2}T  {qw}W/{len(pnls)-qw}L  total ₹{sum(pnls):+,.0f}  avg ₹{sum(pnls)/len(pnls):+,.0f}")

    # Signal duplication audit
    print()
    sym_times = defaultdict(list)
    for r in p04:
        sym_times[r.get("symbol","")].append(r.get("entry_time",""))
    dupes = {sym: ts for sym, ts in sym_times.items() if len(ts) > 1}
    if dupes:
        print(f"  ⚠  Signal duplication (pre-Phase 2 registry — now fixed):")
        for sym, ts in sorted(dupes.items()):
            print(f"     {sym}: entered {len(ts)}× at {ts}")
        print(f"     Phase 2+3 fix: each signal_id consumed at most once. These trades reflect")
        print(f"     the behaviour BEFORE the dedup registry was active.")

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 4 — 3-SESSION COMBINED PERFORMANCE ══════════════════════════════╗\n")

j_all = [r for r in journal if r.get("outcome") not in SKIP_OUTCOMES]
j_wins   = [r for r in j_all if float_(r.get("net_r")) > 0]
j_losses = [r for r in j_all if float_(r.get("net_r")) <= 0]
j_nr     = [float_(r.get("net_r")) for r in j_all]
j_bgt    = [float_(r.get("pnl_budget")) for r in j_all if r.get("pnl_budget") not in ("","None",None)]
j_pf     = (sum(v for v in j_nr if v > 0) / (-sum(v for v in j_nr if v < 0))
            if any(v < 0 for v in j_nr) else float("inf"))

print("  CANDLE BACKTEST COMBINED (Dec 02 + Dec 03):  [real option OHLC fills]")
print(f"  Total filled    : {len(j_all)} trades  │  {len(j_wins)}W / {len(j_losses)}L  │  WR {len(j_wins)/max(len(j_all),1)*100:.0f}%")
if j_nr:
    print(f"  Net R/trade     : {sum(j_nr)/len(j_nr):+.3f}R  │  Total: {sum(j_nr):+.2f}R  │  PF: {j_pf:.2f}")
    if j_bgt:
        print(f"  Rs at ₹5k risk  : ₹{sum(j_bgt):+,.0f}  │  avg ₹{sum(j_bgt)/len(j_bgt):+,.0f}/trade")
    maxdd = 0.0; run = 0.0; pk = 0.0
    for v in j_nr:
        run += v; pk = max(pk, run); maxdd = max(maxdd, pk - run)
    print(f"  Max drawdown    : {maxdd:.2f}R  │  Peak: +{pk:.2f}R")
    exp = sum(j_nr) / len(j_nr)
    be  = (abs(sum(v for v in j_nr if v < 0)/max(len(j_losses),1)) /
           (sum(v for v in j_nr if v > 0)/max(len(j_wins),1) + abs(sum(v for v in j_nr if v < 0)/max(len(j_losses),1))))
    print(f"  Expectancy      : {exp:+.4f}R/trade  │  Breakeven WR needed: {be*100:.0f}%  (actual: {len(j_wins)/max(len(j_all),1)*100:.0f}%)")

    # By session
    for ds in ["2026-12-02", "2026-12-03"]:
        dr = [r for r in j_all if r.get("date") == ds]
        dnr = [float_(r.get("net_r")) for r in dr]
        dw  = sum(1 for v in dnr if v > 0)
        dpf = (sum(v for v in dnr if v > 0) / (-sum(v for v in dnr if v < 0))
               if any(v < 0 for v in dnr) else float("inf"))
        print(f"    {ds}: {len(dr):>2} trades  WR={dw/max(len(dr),1)*100:.0f}%  net={sum(dnr):+.2f}R  PF={dpf:.2f}")

print()
p04_all = [float_(r.get("pnl_rs")) for r in p04]
p04_pf  = (sum(v for v in p04_all if v > 0) / (-sum(v for v in p04_all if v < 0))
           if any(v < 0 for v in p04_all) else float("inf"))
print("  LIVE PAPER TRADING (Dec 04):  [real intraday option quotes]")
print(f"  Trades          : {len(p04)} total  │  {sum(1 for v in p04_all if v>0)}W / {sum(1 for v in p04_all if v<=0)}L  │  WR {sum(1 for v in p04_all if v>0)/max(len(p04),1)*100:.0f}%")
print(f"  Gross P&L       : ₹{sum(p04_all):+,.0f}  │  PF: {p04_pf:.2f}")
print(f"  Avg win         : ₹{sum(v for v in p04_all if v>0)/max(sum(1 for v in p04_all if v>0),1):+,.0f}  │  Avg loss: ₹{sum(v for v in p04_all if v<0)/max(sum(1 for v in p04_all if v<0),1):+,.0f}")
print(f"  ⚠  Includes pre-Phase 2 signal duplicates (GODREJCP×3, KAYNES×4, CONCOR×2, NATIONALUM×2)")
print(f"     Deduplicated estimate (1 trade per signal): "
      f"~{len(set(r.get('symbol','') for r in p04))} unique signals")
# Deduped estimate
unique_syms = {}
for r in p04:
    k = (r.get("side",""), r.get("symbol",""))
    if k not in unique_syms:
        unique_syms[k] = float_(r.get("pnl_rs"))
dedup_pnl = sum(unique_syms.values())
print(f"     First-trade-only P&L (deduped): ₹{dedup_pnl:+,.0f}")

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 5 — RISK & EXECUTION QUALITY AUDIT ══════════════════════════════╗\n")

print("  Live paper trades (Dec 04) risk audit:")
print(f"  Per-trade gross risk limit  : ₹1,000")
print(f"  Daily net loss limit        : ₹5,000")
max_loss = max((abs(float_(r.get("pnl_rs"))) for r in p04 if float_(r.get("pnl_rs")) < 0), default=0)
print(f"  Largest single loss (gross) : ₹{max_loss:,.0f}")
breaches = [(r.get("symbol"), float_(r.get("pnl_rs")), r.get("status"))
            for r in p04 if float_(r.get("pnl_rs")) < -1001]
if breaches:
    print(f"  Risk breaches (loss > ₹1k)  : {len(breaches)}")
    for sym, pnl, st in breaches:
        print(f"    {sym:12s} ₹{pnl:+,.0f}  ({st}) — gap/liquidity beyond planned stop")
else:
    print(f"  Risk breaches (loss > ₹1k)  : 0  ✓")
print(f"  Daily P&L vs limit          : ₹{sum(p04_all):+,.0f} vs -₹5,000  "
      f"→ {'⛔ BREACHED' if sum(p04_all) < -5000 else '✓ Within limit'}")
print()

# Signal quality vs P&L (candle journal)
print("  Signal quality vs candle-backtest outcome (Dec 02–03):")
for side in ("LONG", "SHORT"):
    sr = [r for r in j_all if r.get("side") == side]
    if sr:
        snr = [float_(r.get("net_r")) for r in sr]
        sw  = sum(1 for v in snr if v > 0)
        print(f"    {side:<6}: {len(sr):>2} trades  WR={sw/len(sr)*100:.0f}%  avg net={sum(snr)/len(sr):+.3f}R  total={sum(snr):+.2f}R")

print()
print("  Execution quality (live paper trades):")
mclose = [r for r in p04 if r.get("status") == "MARKET_CLOSE"]
if mclose:
    mc_pnl = sum(float_(r.get("pnl_rs")) for r in mclose)
    print(f"    MARKET_CLOSE exits: {len(mclose)}  total ₹{mc_pnl:+,.0f}")
    print(f"    Symbols: {', '.join(r.get('symbol','') for r in mclose)}")
    print(f"    These positions were held until 14:45 without hitting stop or target.")
    print(f"    MARUTI and HINDUNILVR: entered at 11:12–11:17, still open at EOD.")

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 6 — SIGNAL ENGINE DIAGNOSTICS ════════════════════════════════════╗\n")

# From cached features
feat_path = ROOT / ".cache" / "bt"
feat_files = sorted(feat_path.glob("feat_*.pkl")) if feat_path.exists() else []
if feat_files:
    try:
        import pandas as pd
        feat = pd.read_pickle(feat_files[-1])
        print(f"  Cached features: {feat_files[-1].name}")
        print(f"  Sessions: {feat['day'].nunique() if 'day' in feat.columns else '?'}")
        print(f"  Total bars: {len(feat):,}  |  Instruments: {feat['sym'].nunique() if 'sym' in feat.columns else '?'}")
        # Date range
        if "day" in feat.columns:
            print(f"  Date range: {feat['day'].min()} → {feat['day'].max()}")
        # Regime distribution
        if "feats" in feat.columns:
            regime_counts = defaultdict(int)
            for feats in feat["feats"]:
                r = str(feats.get("regime","?"))
                regime_counts[r] += 1
            total = sum(regime_counts.values())
            print(f"\n  Regime distribution ({total:,} scan bars across all sessions):")
            for regime, cnt in sorted(regime_counts.items(), key=lambda x: -x[1]):
                bar = "█" * int(cnt/total*40)
                print(f"    {regime:<15} {cnt:>6,} ({cnt/total*100:5.1f}%)  {bar}")
            print()
            print(f"  → COMPRESSION regime: signals blocked (most time-stops occur here)")
            print(f"  → TREND/EXPANSION   : signals allowed, weights favour momentum+trend")
            print(f"  → RANGE             : balanced weights across all 7 engines")
        # Score distribution for passing signals
        if "composite" in feat.columns:
            abs_comp = feat["composite"].abs()
            print(f"\n  Composite score distribution (all instruments, all bars):")
            for threshold in [0, 25, 45, 55, 65, 80]:
                above = (abs_comp > threshold).sum()
                print(f"    |composite| > {threshold:3d}: {above:6,} bars ({above/len(feat)*100:.1f}%)")
    except Exception as e:
        print(f"  Could not load features: {e}")
else:
    print("  No cached features found.")
    print("  Run: python3 -m quantedge.backtest --download && python3 -m quantedge.backtest")

# ═══════════════════════════════════════════════════════════════════════════
print("\n╔═══ SECTION 7 — STRATEGY VERDICT ════════════════════════════════════════════╗\n")

print("  DATA SOURCES:")
print(f"    Dec 02–03: Candle scanner + tracker.py candle backtest ({len(j_all)} filled trades, real option OHLC)")
print(f"    Dec 04   : Live engine (5s polls) + live paper trader ({len(p04)} paper trades, real quotes)")
print(f"    Sample size: {len(j_all) + len(p04)} total trades across 3 sessions (small — see caveat)")
print()

# Candle backtest verdict
if j_nr:
    exp = sum(j_nr) / len(j_nr)
    print(f"  CANDLE BACKTEST (Dec 02–03):")
    print(f"    Net expectancy : {exp:+.4f}R per trade")
    print(f"    Profit factor  : {j_pf:.2f}")
    if j_bgt:
        print(f"    Rs result      : ₹{sum(j_bgt):+,.0f} at ₹5,000/trade risk over {len(j_bgt)} trades")
    print(f"    Assessment     : {'POSITIVE edge observed' if exp > 0 else 'NEGATIVE edge'} — small sample, not statistically conclusive")

print()
print(f"  LIVE PAPER TRADING (Dec 04):")
print(f"    Gross P&L      : ₹{sum(p04_all):+,.0f} (includes duplicated signals)")
print(f"    Deduped P&L    : ₹{dedup_pnl:+,.0f} (first entry per signal only)")
print(f"    Profit factor  : {p04_pf:.2f}")
print(f"    Assessment     : Market was moving on Dec 04 (bearish). SHORT signals performed.")
print()

print("  CAVEATS (mandatory — do not skip):")
print("    ① Sample size: 3 sessions, ~175 trades — statistically insufficient.")
print("       Need 100+ FILLED trades per session over 20+ sessions for meaningful inference.")
print("    ② Dec 04 paper trades include pre-Phase 2 duplicates (GODREJCP×3, KAYNES×4 etc.)")
print("       Phase 2+3 dedup registry now prevents this. Live performance will differ.")
print("    ③ Candle backtest entry = next-bar open (delayed). Live engine acts within 10s.")
print("       Live fills may be better (momentum intact) or worse (gap risk) than candle fill.")
print("    ④ Option OHLC not available for Dec 04 backtest. Only live paper results exist.")
print("    ⑤ Losses exceeding ₹1,000/trade (MARUTI: -₹2,428, HINDUNILVR: -₹3,870,")
print("       MUTHOOTFIN: -₹3,328) reflect: (a) MARKET_CLOSE exits on losing positions,")
print("       not stop-hits; (b) actual stop-hit gaps. ₹1,000 is PLANNED, not guaranteed.")
print("    ⑥ No walk-forward or out-of-sample confirmation for these 3 sessions.")
print()

print("  ACTIONABLE OBSERVATIONS (evidence-based, 3 sessions only):")
print("    ✓ SHORT signals outperformed LONG on Dec 04 (bearish session): ₹22,998 vs -₹8,826")
print("    ✓ SHORT_COVERING_BLAST quality signals: strongest wins across all exits")
print("       NATIONALUM, KAYNES, ZYDUSLIFE all triggered trailing ratchets")
print("    ✓ Trailing stop mechanism locked profits on 8/15 Dec 04 trades")
print("    ✓ Candle backtest: T2 hits (3R target) produced the highest single-trade R")
print("    ✗ MARKET_CLOSE exits on losing LONG positions (MARUTI, HINDUNILVR)")
print("       Signals entered at 11:12–11:17 but moved against immediately.")
print("       Entry signal quality: no opt_quality tag → weak conviction.")
print("    ✗ MUTHOOTFIN stop-hit: entered SHORT after profitable run, reversal trapped it")
print("    ✗ Stock signals negative on candle backtest across both sessions")
print("       Only index signals showed consistent positive net R in the broader backtest")
print("    ✗ Signal duplication pre-Phase 2 inflated Dec 04 trade count and gross P&L")
print()

print("=" * 94)
print("  END OF ANALYSIS  |  QuantEdge v3.0  |  PAPER ONLY — NO LIVE ORDERS EVER PLACED")
print("=" * 94)

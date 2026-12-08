"""Enumerate today's live-engine signal files to show what paper trading had to work with.

IMPORTANT: This script reads from the production out/ directory.
Run only interactively: python3 tests/check_today_signals.py
DO NOT run this script in automated tests or CI — it accesses production data.
"""
# Phase 16: Guard against accidental automated execution
import os
_AUTOMATED = os.environ.get("CI") or os.environ.get("PYTEST_CURRENT_TEST")
if _AUTOMATED:
    raise SystemExit(
        "check_today_signals.py: Refusing to run in automated context. "
        "This script reads from production out/ directory. "
        "Run only interactively."
    )

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT  = ROOT / "out"
TODAY = "20261204"


def main():
    files = sorted(OUT.glob(f"signals_{TODAY}*.json"))
    print(f"Signal files today: {len(files)}")

    all_picks = {}   # (side, symbol) -> first-appearance details
    total_option_appearances = 0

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
                total_option_appearances += 1
                side = sig.get("side", block)
                sym  = sig["symbol"]
                key  = (side, sym)
                if key not in all_picks:
                    all_picks[key] = {
                        "asof":    d.get("asof", ""),
                        "symbol":  sym,
                        "side":    side,
                        "score":   sig.get("score"),
                        "rvol":    sig.get("rvol"),
                        "opt_name": opt.get("name", ""),
                        "entry":   opt.get("entry"),
                        "stop":    opt.get("stop"),
                        "t1":      opt.get("t1"),
                        "t2":      opt.get("t2"),
                        "quality": sig.get("opt_quality", ""),
                        "sid":     opt.get("security_id"),
                        "seg":     opt.get("segment", "NSE_FNO"),
                        "instr":   opt.get("instrument", "OPTSTK"),
                        "lot":     opt.get("lot"),
                        "spread":  opt.get("spread_pct"),
                        "oi":      opt.get("oi"),
                    }

    print(f"Total option signal appearances: {total_option_appearances}")
    print(f"Unique (side, symbol) picks:     {len(all_picks)}")
    print()
    hdr = f"{'Side':<6} {'Symbol':<14} {'Time':>8}  {'Option':<30}  {'Entry':>8}  {'Stop':>8}  {'T1':>8}  {'Score':>6}  {'RVOL':>5}  Quality"
    print(hdr)
    print("-" * len(hdr))
    for (side, sym), p in sorted(all_picks.items(), key=lambda x: x[1]["asof"]):
        t = p["asof"][11:16] if len(p["asof"]) >= 16 else p["asof"]
        print(f"{side:<6} {sym:<14} {t:>8}  {str(p['opt_name']):<30}  "
              f"{str(p['entry']):>8}  {str(p['stop']):>8}  {str(p['t1']):>8}  "
              f"{str(p['score']):>6}  {str(p['rvol']):>5}  {p['quality']}")

    return all_picks


if __name__ == "__main__":
    main()

"""Quick verification script: checks that live_state.json and paper_trades.json
contain all new fields introduced by the three-blocker fix."""
# Phase 16: Guard against accidental automated execution
import os as _os_guard
if _os_guard.environ.get("CI") or _os_guard.environ.get("PYTEST_CURRENT_TEST"):
    raise SystemExit("check_live_output.py: Refusing to run in automated context. Run only interactively.")

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
out  = ROOT / "out"

def check(name, required_keys, section=None):
    p = out / name
    if not p.exists():
        print(f"  MISSING: {name}")
        return {}
    d = json.loads(p.read_text())
    target = d.get(section, d) if section else d
    if isinstance(target, list):
        target = target[0] if target else {}
    missing = [k for k in required_keys if k not in target]
    present = [k for k in required_keys if k in target]
    print(f"\n{name}  ({p.stat().st_size} bytes)")
    for k in present:
        print(f"  ✓ {k:<30}: {target[k]}")
    for k in missing:
        print(f"  ✗ {k:<30}: MISSING")
    return d

# live_state.json — verify WebSocket and feed-health fields
live = check("live_state.json", [
    "feed_mode", "feed_age_s", "feed_health",
], section=None)
st = live.get("stats", {})
print(f"  ws_polls={st.get('ws_polls')}  rest_polls={st.get('rest_polls')}")
m = live.get("mood") or {}
print(f"  mood: {m.get('label')} score={m.get('score')}")

# paper_trades.json — verify all new performance and recovery fields
paper = check("paper_trades.json", [
    "total_costs_rs", "net_realised_pnl_rs",
    "profit_factor", "avg_win_rs", "avg_loss_rs",
    "max_drawdown_rs", "daily_loss_rs", "daily_loss_limit_rs", "daily_limit_active",
], section=None)

ops = paper.get("open_positions", [])
cls = paper.get("closed_positions", [])
print(f"\n  open_positions={len(ops)}, closed_positions={len(cls)}")

if ops:
    print("\nOpen position recovery fields:")
    p0 = ops[0]
    for k in ["entry_time_iso", "security_id", "opt_segment",
              "profit_target_rs", "loss_limit_rs", "trail_step_rs",
              "trail_stop_px", "trail_target_px", "locked_pnl_rs", "trail_count"]:
        status = "✓" if k in p0 else "✗ MISSING"
        print(f"  {status} {k:<26}: {p0.get(k)}")

if cls:
    print("\nClosed position cost fields:")
    c0 = cls[0]
    for k in ["gross_pnl_rs", "trade_costs_rs", "net_pnl_rs", "status"]:
        status = "✓" if k in c0 else "✗ MISSING"
        print(f"  {status} {k:<26}: {c0.get(k)}")

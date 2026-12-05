# Option Execution Validation
**Date**: 2026-12-06  
**Status**: Phase 1 fixes applied — paper trading only

---

## 1. Option Contract Selection (Verified)

**File**: `quantedge/option_plan.py`, `pick_option()`

### Selection criteria
- Strikes within `opt_strike_window` (3) of ATM.
- Must have bid AND ask (both positive, bid <= ask).
- Spread ≤ `opt_max_spread_pct` (3%).
- OI ≥ `opt_min_oi_lots × lot` (10 lots).
- Volume ≥ `opt_min_vol_lots × lot × early_factor` (2 lots normal, 0.5 lots early).
- Buyer-trap filter: `ltp >= vwap_opt × (1 - opt_vwap_trap_thr)` (not >2% below VWAP).
- Rank = `|delta - opt_target_delta| + 0.02 × spread - 0.08 × vwap_premium - 0.05 × oi_ok`.

### Rejection tracking
Rejected contracts: `self.dropped` dict keyed by symbol with reason string. Example: "no liquid strike with acceptable reward/risk". This is not currently persisted to the report audit trail.

---

## 2. Entry Execution Simulation

### Entry fill
`entry_fill = opt["entry"] + slippage_rs`  
Where `opt["entry"] = ask` at time of `attach_options()`.  
Default `paper_entry_slippage_pct = 0.0` (activate for realistic paper trading).

**Known gap**: `opt["entry"]` is set once in `attach_options()` and never refreshed. If the signal was confirmed at 10:00 and the paper trade opens at 10:20, the entry fill = ask from 10:00. The live `option_ltp` is refreshed every 5s but the entry ask is not.

**Phase 1 fix applied**: Stale QUOTES are now rejected. But the stale ASK issue remains partially (since it's from the option chain call, not from the quote feed). Full fix deferred to Phase 2: refresh `opt["entry"]` from `sig.option_ltp` immediately before `_open()`.

### Stop-loss calculation
```
sig_stop = opt["stop"]  (from option plan — delta-adjusted)
pct_floor_stop = max(entry × (1 - opt_max_loss_pct/100), 0.05)
risk_cap_stop = max(entry - max_loss / qty, pct_floor_stop)
final_stop = max(sig_stop, risk_cap_stop)  # tighter of the two
```

The stop uses the delta-projected option stop from `pick_option()`, clipped by the Rs risk budget. This correctly treats the option as the instrument being stopped, not the underlying.

### Exit execution
- STOP_HIT: `min(ltp, stop_px)` — gap-down model (conservative).
- TARGET_HIT: `profit_target_px` — exact target.
- TRAIL_STOP: `trail_stop_px`.
- MARKET_CLOSE: `ltp × (1 - exit_slippage_pct/100)`.

**Current default**: `paper_exit_slippage_pct = 0.0`. Activate for realistic paper trading.

---

## 3. Transaction Costs

Costs are calculated by `_calc_costs_rs()` for each closed trade and stored in `trade_costs_rs`. See RISK_MANAGEMENT_CERTIFICATION.md Section 4 for the detailed cost schedule.

---

## 4. Execution Quality Flags

| Flag | Condition | Action |
|---|---|---|
| `LIVE_BOOK_VALID` | Quote age ≤ 30s | Standard entry |
| `LTP_ONLY` | No quote timestamp | Entry allowed, flagged |
| `NO_EXECUTABLE_QUOTE` | No LTP at session end exit | P&L=0, risk event written |

**Phase 1 fix**: `LIVE_BOOK_STALE` now rejects the entry instead of proceeding.

---

## 5. Gaps for Future Phases

### Phase 2
- Refresh `opt["entry"]` (the ask) from live `option_ltp` immediately before `_open()`.
- Use `sig.option_ltp` as the entry fill when it differs significantly from `opt["entry"]`.
- Add quote age for `opt["entry"]` (plan_time stamp in `attach_options()`).

### Phase 3
- Wire option plan T1 (`opt["t1"]`) into `PaperPosition.profit_target_px`.
- Support partial exits (book half at T1, rest at T2 like signal plan intends).

### Phase 4
- Realistic option-level backtesting with actual historical bid/ask data.
- Multiple execution scenarios: optimistic, base, conservative, stress.
- Stop gap modelling with historical overnight gaps.

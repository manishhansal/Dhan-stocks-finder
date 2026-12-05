# Risk Management Certification
**Date**: 2026-12-06  
**Status**: PAPER TRADING ONLY — no live execution

---

## 1. Certification Scope

This document certifies the risk management controls for the QuantEdge **paper trading** system. It does not certify live execution readiness. Live trading must not be enabled without separate explicit authorization.

---

## 2. Risk Limit Architecture (Verified)

### Per-trade risk limits

| Parameter | Config Key | Default | Enforcement Layer |
|---|---|---|---|
| Max gross loss per trade | `paper_max_loss_per_trade_rs` | Rs 1,000 | `_open()` gate 6 |
| Max net risk per trade | `paper_max_net_risk_per_trade_rs` | 0 (disabled) | `_open()` gate 6b |
| Min entry price (penny option) | hardcoded `MIN_ENTRY_PX` | Rs 3 | `_open()` gate 6 |
| Min stop distance | hardcoded `MIN_STOP_PCT` | 5% of premium | `_open()` gate 6 |

### Session-level risk limits

| Parameter | Config Key | Default | Enforcement Layer |
|---|---|---|---|
| Max daily net loss | `paper_max_daily_loss_rs` | Rs 5,000 | `_enforce_daily_loss_limit()` |
| Max concurrent positions | `paper_max_positions` | 3 | `_try_open_positions()` |
| Max aggregate open risk | `paper_max_aggregate_risk_rs` | 0 (disabled) | `_open()` gate 7 |
| Last entry time | `last_entry` | 14:45 | `_try_open_positions()` |
| Hard exit time | `opt_hard_exit` | 15:15 | `check_exit()` + `close_all()` |

### Phase 1 fix: paper_max_positions now wired
Before Phase 1, `paper_max_positions` was not passed to `PaperTrader.load()` and the hardcoded constant was used. Fixed in Phase 1 (see CRITICAL_DEFECTS_AND_FIXES.md).

---

## 3. Kill Switches (Verified)

### Daily loss kill switch
When `_daily_net_pnl_rs <= -paper_max_daily_loss_rs`:
1. `_enforce_daily_loss_limit()` is called.
2. All open positions are closed at market (with slippage model).
3. `_pending` is cleared — no new entries.
4. `_try_open_positions()` returns early until end of session.
5. Logged clearly: `DAILY LOSS LIMIT BREACHED`.

### Session-end liquidation (hard exit)
`close_all()` is called in `run_live()` when `now > end` (where `end = opt_hard_exit = 15:15`). All open positions are closed. No overnight positions are possible.

### No live trading authorization
Live trading is not enabled. `run_live()` only manages paper positions. No order placement code exists in the codebase. Configuration for live execution requires a separate, explicit implementation step that is out of scope for this task.

---

## 4. Transaction Cost Model (Verified)

**File**: `quantedge/papertrader.py`, `_calc_costs_rs()`

| Component | Rate | Config key |
|---|---|---|
| Brokerage | Rs 20 flat per lot | `paper_brokerage_rs` |
| STT (sell side) | 0.0625% of sell turnover | `paper_stt_sell_pct` |
| Exchange charge | 0.0503% of combined turnover | `paper_exc_charge_pct` |
| SEBI fee | 0.0001% of turnover | `paper_sebi_pct` |
| GST | 18% of (brokerage + exchange) | `paper_gst_pct` |
| Stamp duty | 0.003% of buy turnover | `paper_stamp_duty_pct` |

**Verification**: Transaction costs are deducted from every closed trade's net P&L. The `net_pnl_rs` column in the journal is `gross_pnl_rs - trade_costs_rs`.

**Current default**: Slippage = 0% (conservative test baseline). To activate, set `paper_entry_slippage_pct > 0` and `paper_exit_slippage_pct > 0`.

---

## 5. Stale Quote Protection (Phase 1 Fix)

**Before Phase 1**: Stale option quotes (> 30s old) were logged but entry was not blocked.

**After Phase 1**: Entries with quote age > `paper_max_quote_age_s` are **rejected** with `EntryRejectionReason.STALE_QUOTE`. The signal_id is not consumed, allowing retry with a fresh quote.

This prevents paper trades from opening at prices that may be 1–30+ minutes stale.

---

## 6. Signal Deduplication (Verified)

**Mechanism**: `ConsumedSignalRegistry` persists consumed signal_ids to `out/consumed_signals.json`.

**Coverage**:
- Prevents duplicate position for the same signal_id.
- Persistent across process restarts (today's session).
- Crash-safe: entry checkpoint written before signal consumed.
- Revival-safe: revived signals preserve signal_id → no re-entry after first trade.

**Gap**: Signals with empty signal_id bypass dedup with a warning (not a hard block). This is a known limitation documented in the audit.

---

## 7. Reconciliation (Verified)

`PaperTrader.reconcile()` checks:
1. Journal trade count == memory closed count.
2. Journal gross P&L == memory gross P&L (tolerance: 0.5 Rs).
3. Capital invariant: `starting_capital + total_pnl - deployed = capital`.
4. No duplicate trade IDs.

Called: at startup (`load()`), at session end (`run_live()`). Result stored in `self._last_recon` for dashboard display.

---

## 8. Outstanding Risk Issues

| Issue | Status |
|---|---|
| `paper_max_aggregate_risk_rs` disabled by default | Acceptable for paper trading. Enable for production. |
| `paper_max_net_risk_per_trade_rs` disabled by default | Enable by setting to ~1060.0 to enforce true net-risk limit. |
| Slippage defaults to 0% | Activate for realistic paper trading: set entry/exit slippage 0.3–0.5%. |
| No portfolio correlation limit | CORRELATED positions (multiple NIFTY + BANKNIFTY) are not checked. Deferred to Phase 3. |
| Index and stock daily limit is shared | No separate limits by instrument category. Deferred to Phase 3. |

---

## 9. No Live Trading Certification

This system is certified for **paper trading only**.

Evidence:
- No order placement API endpoints called anywhere in the codebase.
- `dhan_client.py` comment: "Read-only: no order endpoints are used."
- `run_live()` only creates `PaperTrader` — no live execution path exists.
- No `DHAN_ORDER` or similar execution credentials required or used.

Any future transition to live trading must be a separate, explicitly authorized engineering project with its own risk certification.

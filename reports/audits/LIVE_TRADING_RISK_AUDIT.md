# Live Trading Risk Audit

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Auditor:** Kiro — Risk Architecture Review

---

## 1. Risk Separation Principle

Live trading risk controls are **completely independent** of paper trading risk controls. Changes to live risk limits do NOT affect paper trading behaviour, and paper risk limit changes do NOT affect live trading.

The `Config` dataclass holds paper trading parameters. All live trading risk parameters are in a separate `LiveConfig` dataclass.

---

## 2. Live Risk Parameters

| Parameter | Description | Default | Validation |
|-----------|-------------|---------|-----------|
| `max_live_capital_rs` | Maximum live allocation | 30,000 | > 0, < broker balance |
| `max_premium_per_trade_rs` | Max premium per single trade | 10,000 | > 0, ≤ max_live_capital |
| `max_risk_per_trade_rs` | Max loss per single live trade | 1,000 | > 0, < max_premium |
| `max_daily_loss_rs` | Daily loss limit for live trading | 3,000 | > 0 |
| `max_aggregate_risk_rs` | Total open-position risk limit | 5,000 | ≥ max_risk_per_trade |
| `max_concurrent_positions` | Max open live positions | 2 | ≥ 1 |
| `max_trades_per_day` | Daily trade count limit | 10 | ≥ 1 |
| `max_orders_per_day` | Daily order count limit | 20 | ≥ 1 |
| `max_quantity_per_order` | Maximum order quantity (units) | 300 | Multiple of lot_size |
| `max_spread_pct` | Maximum bid/ask spread % | 3.0 | > 0 |
| `max_slippage_pct` | Maximum acceptable slippage % | 1.0 | > 0 |
| `max_quote_age_s` | Maximum option quote age (seconds) | 30 | > 0 |
| `max_order_timeout_s` | Order fill timeout (seconds) | 60 | > 0 |
| `max_reprice_attempts` | Maximum order reprice count | 2 | ≥ 0 |
| `reprice_step_pct` | Price improvement per reprice | 0.5 | > 0 |
| `last_entry_time` | No new entries after this IST time | 14:30 | ≤ 14:45 |
| `square_off_time` | Hard intraday exit time | 15:15 | ≤ 15:25 |

---

## 3. Capital Protection Rules

### 3.1 Allocation vs. Broker Balance

```
broker_available_balance    ← fetched from Dhan /fundlimit
live_max_allocation         ← configured by user (default: 30,000)
live_capital_in_use         ← sum of deployed premium in open live positions
live_remaining_capacity     ← live_max_allocation - live_capital_in_use
```

**Rule**: Live trades may only be entered when `live_remaining_capacity ≥ trade_premium`.

**Never**: Use `broker_available_balance - paper_trade_capital` as available funds. Paper capital is simulated and does not reduce real broker funds.

### 3.2 Anti-Martingale Rules

The system enforces these invariants:
- Position size is calculated from risk budget, NOT from account equity growth
- After a losing trade, the next trade's size is NOT increased
- After a profitable paper day, live allocation does NOT auto-increase
- The configured allocation is a **hard ceiling**, not a starting point

### 3.3 Daily Loss Limit Enforcement

```python
# Computed daily:
live_daily_pnl = sum(net_pnl for t in closed_live_trades if t.date == today)
                 + sum(unrealized_pnl for t in open_live_trades)

# Check BEFORE every new entry:
if live_daily_pnl <= -max_daily_loss_rs:
    block_new_entries()
    emit_risk_event("DAILY_LOSS_LIMIT_REACHED")
```

**Important**: Unrealized P&L is included in the daily loss calculation. A position moving against us counts toward the daily loss limit even before it closes.

---

## 4. Live Risk Gates (Pre-Entry)

Every live trade must pass ALL these gates before order submission:

| Gate | Check | Reject Reason |
|------|-------|--------------|
| System enabled | live_trading_status == ENABLED | LIVE_TRADING_DISABLED |
| Auth valid | Dhan connection healthy | AUTH_FAILURE |
| Market open | 9:15 ≤ now ≤ last_entry_time | MARKET_CLOSED or AFTER_ENTRY_CUTOFF |
| Quote fresh | quote_age_s ≤ max_quote_age_s | STALE_QUOTE |
| Spread OK | spread_pct ≤ max_spread_pct | EXCESSIVE_SPREAD |
| Contract valid | security_id resolvable, lot_size confirmed | INVALID_CONTRACT |
| Capital available | remaining_capacity ≥ trade_premium | INSUFFICIENT_CAPITAL |
| Risk budget OK | planned_risk ≤ max_risk_per_trade_rs | RISK_BUDGET_EXCEEDED |
| Daily loss OK | daily_pnl > -max_daily_loss_rs | DAILY_LOSS_LIMIT |
| Position count OK | open_positions < max_concurrent_positions | MAX_POSITIONS_REACHED |
| Aggregate risk OK | total_open_risk + new_risk ≤ max_aggregate_risk_rs | AGGREGATE_RISK_CAP |
| No duplicate | paper_trade_id not in execution_registry | DUPLICATE_PAPER_TRADE |
| No conflict | no existing live trade for same (security_id, side) | POSITION_CONFLICT |
| Reconciliation OK | no MISMATCHED reconciliation state | RECONCILIATION_REQUIRED |
| No emergency stop | emergency_stop_active == False | EMERGENCY_STOP |
| Funds confirmed | broker margin available | INSUFFICIENT_MARGIN |

---

## 5. Live Risk Gates (Pre-Exit)

| Gate | Check | Action on Failure |
|------|-------|-------------------|
| Live trade exists | paper_trade_id in live_trades | Log warning, skip |
| Trade is open | live_trade.status == OPEN | Skip (already closed) |
| Broker qty > 0 | broker_net_qty > 0 | Mark as already closed, reconcile |
| Auth valid | Dhan connection healthy | Retry with backoff, escalate |

---

## 6. Emergency Stop Behaviour

The QuantEdge emergency stop is **different** from the Dhan kill switch.

| Feature | QuantEdge Emergency Stop | Dhan Kill Switch |
|---------|------------------------|-----------------|
| Scope | QuantEdge-managed positions only | Entire Dhan account |
| New orders | Blocked | Blocked |
| Existing orders | Cancelled (if entry pending) | All pending cancelled |
| Open positions | Optional forced square-off | Optional Dhan square-off |
| Duration | Until manually reset | Until DEACTIVATED |
| Reversibility | Reset via dashboard | Deactivate via API |

**Rule**: QuantEdge must NEVER automatically activate the Dhan kill switch. The kill switch must only be activated by explicit user action via a clearly labelled button with confirmation dialog.

---

## 7. Session-End Safety

### Time-Based Exit Rules

```
14:30:00  → last_entry_time: no new live entries
15:10:00  → start position monitoring for square-off
15:15:00  → square_off_time: initiate exits for all open positions
15:25:00  → hard deadline: escalate any position not yet confirmed closed
15:30:00  → market closes
```

### Square-Off Process

1. Stop new entries
2. Identify all open live positions
3. Cancel pending entry orders (if any)
4. Submit LIMIT exit orders for all open positions
5. Poll order status every 15 seconds
6. If order not filled in 2 minutes → reprice to market LIMIT
7. If order not filled by 15:25 → alert dashboard (cannot guarantee execution)
8. Mark session complete only when ALL broker positions confirm zero net quantity

---

## 8. Capital Protection Validation

Before enabling live trading, validate:
- `max_live_capital_rs ≤ broker_available_balance × 0.5` (warning if > 50%)
- `max_risk_per_trade_rs ≤ max_premium_per_trade_rs × 0.3` (stop ≤ 30% of premium)
- `max_daily_loss_rs ≤ max_live_capital_rs × 0.3` (daily loss ≤ 30% of allocation)
- `max_aggregate_risk_rs ≥ max_risk_per_trade_rs` (at least one trade worth of risk)

These are warnings, not hard blocks (the user may choose different risk parameters). But they must be shown clearly.

---

## 9. Risk Events Logged

Every risk gate event is written to `reports/live-trading/YYYY/MM/DD/risk-events.jsonl`:

```json
{
  "schema_version": "1.0",
  "event_id": "...",
  "timestamp_ist": "...",
  "timestamp_utc": "...",
  "event_type": "RISK_GATE_REJECTED",
  "paper_trade_id": "...",
  "rejection_reason": "DAILY_LOSS_LIMIT",
  "details": {
    "daily_pnl": -2500.0,
    "daily_limit": -3000.0,
    "new_trade_risk": 800.0
  }
}
```

---

## 10. Files Changed

None — this is an audit document.

---

## 11. Status

**AUDIT COMPLETE** — Risk architecture documented. Implementation proceeds to Phase 2.

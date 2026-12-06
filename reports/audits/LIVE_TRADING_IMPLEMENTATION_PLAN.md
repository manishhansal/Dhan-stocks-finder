# Live Trading Implementation Plan

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)

## Implementation Completed

### Phase 1 — Repository and API Audit ✅

Generated:
- `reports/audits/LIVE_TRADING_ARCHITECTURE_AUDIT.md`
- `reports/audits/DHAN_API_INTEGRATION_AUDIT.md`
- `reports/audits/PAPER_TO_LIVE_MIRRORING_AUDIT.md`
- `reports/audits/LIVE_TRADING_RISK_AUDIT.md`
- `reports/audits/LIVE_TRADING_IMPLEMENTATION_PLAN.md`

### Phase 2 — Dhan Trading Client ✅

New file: `quantedge/dhan_trading_client.py`

Implements:
- `DhanTradingClient` — full order management API client
- `FundLimits`, `BrokerPosition`, `OrderStatus`, `TradeExecution`, `PlaceOrderResult` — response models
- Rate limiters per API category
- Authentication error propagation (DhanAuthError)
- Retry policy (3 attempts, 429 / 5xx only — never retry order placement blindly)
- `make_correlation_id()` / `make_exit_correlation_id()` — deterministic idempotency keys
- `verify_connection()` — read-only auth health check
- All order management, fund, margin, position, trade book, kill switch endpoints
- Zero credentials in logs, stats, or return values

### Phase 3 — Live Trading States and Config ✅

Modified: `quantedge/states.py` — Added:
- `LiveOrderState` (15 states)
- `LiveTradeState` (7 states)
- `ReconciliationState` (6 states)
- `LiveTradingStatus` (7 states)
- `LiveRejectionReason` (20+ reasons)

New file: `quantedge/live_config.py`
- `LiveConfig` dataclass with all live trading parameters
- Validation and warning methods
- Persistence to/from JSON
- Completely independent of paper trading `Config`
- `enabled: bool = False` by default — ALWAYS

### Phase 4 — Live Risk Manager ✅

New file: `quantedge/live_risk.py`
- `LiveRiskManager` — 12+ pre-entry risk gates
- `RiskCheckResult` — structured gate result
- Daily loss calculation including unrealized P&L
- Quantity sizing with 5 binding constraints
- Risk event JSONL logging
- Anti-martingale enforcement

### Phase 5 — Live Execution Engine ✅

New file: `quantedge/live_execution.py`
- `OrderRecord` — complete order lifecycle record
- `ExecutionIntentRegistry` — persistent idempotency store
- `LiveOrderManager` — order state machine with JSONL audit
- Deterministic correlation ID before every submission
- Registry check → submit → track pattern
- Partial fill handling
- SUBMISSION_UNKNOWN resolution via correlation ID query
- Reprice and cancel support

### Phase 6 — Live Trader (Paper-to-Live Mirror) ✅

New file: `quantedge/live_trader.py`
- `LiveTrade` dataclass — complete lifecycle record
- `LiveTrader` — paper event callbacks → live execution
- `on_paper_trade_opened()` — evaluates eligibility, sizes qty, submits entry
- `on_paper_trade_closed()` — queries broker qty, submits exit
- `on_paper_stop_changed()` — syncs stop level update
- Emergency stop with separate confirmation requirement
- Session square-off at configured time
- State persistence — always DISABLED after restart
- P&L tracking (realized + unrealized)
- Charge calculation (STT, exchange, brokerage, SEBI, GST, stamp duty)

Modified: `quantedge/papertrader.py`
- Added `on_trade_opened_callback`, `on_trade_closed_callback`, `on_stop_changed_callback`
- Callbacks fire after every paper trade open/close
- Callback exceptions are caught and logged — never disrupt paper trading

### Phase 7 — Reconciliation ✅

New file: `quantedge/live_reconciliation.py`
- `LiveReconciliation` — compares internal state with broker
- Detects unknown broker positions, missing positions, qty mismatches
- `startup_reconciliation()` — called before enabling live trading
- `should_block_new_entries()` — pre-entry gate
- Reconciliation result JSONL logging

### Phase 8 — Backend API ✅

Modified: `quantedge/dashboard.py`
- Added `_handle_live_trading()` — 12 GET endpoints
- Added `do_POST()` — 7 POST endpoints with confirmation requirements
- File-based IPC command queue (`live_trading_commands.jsonl`)
- Enable requires `confirmed: true` AND `acknowledged_real_money: true`
- Emergency stop requires `confirmed: true` and optionally `square_off_confirmed: true`
- No broker credentials in any response

### Phase 9 — React Frontend ✅

New file: `dashboard/src/pages/LiveTrading.tsx`
- Full LiveTrading page with tabs: Open Positions | Closed Positions | Orders | Risk | Reconciliation
- Master ON/OFF toggle with two-step confirmation dialog
- Emergency stop button (only visible when enabled) with `CONFIRM` text requirement
- Account summary cards with real data only
- Open/closed positions tables with slippage columns
- Risk panel with daily loss progress bar
- Explicit `DISABLED` state shown when live trading is off
- No fabricated or mock data

Modified: `dashboard/src/components/NavBar.tsx`
- Added `live` page with ⚡ icon and red dot indicator
- Visual distinction: red highlight on Live Trading nav item

Modified: `dashboard/src/App.tsx`
- Added `LiveTradingPage` route at `'live'`

## Files Changed

| File | Action |
|------|--------|
| `quantedge/dhan_trading_client.py` | Created |
| `quantedge/live_config.py` | Created |
| `quantedge/live_risk.py` | Created |
| `quantedge/live_execution.py` | Created |
| `quantedge/live_trader.py` | Created |
| `quantedge/live_reconciliation.py` | Created |
| `quantedge/states.py` | Modified (added live trading enums) |
| `quantedge/papertrader.py` | Modified (added event callbacks) |
| `quantedge/dashboard.py` | Modified (added live trading API) |
| `dashboard/src/pages/LiveTrading.tsx` | Created |
| `dashboard/src/components/NavBar.tsx` | Modified |
| `dashboard/src/App.tsx` | Modified |
| `tests/test_live_trading.py` | Created |
| `reports/audits/*.md` | Created (5 audit reports) |

## Test Results

| Suite | Tests | Result |
|-------|-------|--------|
| Existing regression | 793 | PASS |
| test_live_trading.py | 60 | PASS |
| Total | 853 | PASS, 1 SKIP |

## Frontend Build

```
✓ 44 modules transformed
TypeScript: clean (0 errors)
Vite production build: 580ms
index.js: 72KB (16KB gzip)
```

## Known Limitations

1. **No Dhan sandbox**: Order placement can only be tested with live credentials. All order-related tests use mocked responses.
2. **Token renewal**: Dhan access tokens expire. No auto-renewal is implemented. Token expiry during active positions triggers DEGRADED state and requires manual re-authentication.
3. **Order update WebSocket**: Live order status changes are currently polled via REST (every 5s). The Dhan Order Update WebSocket (separate from market data) is not yet integrated — it would reduce latency for fill notifications.
4. **Charges**: Transaction costs at trade close are estimated. Confirmed charges from Dhan trade book are not automatically fetched. Marked with `~` in the UI.
5. **Command queue IPC**: The dashboard and engine communicate via file-based IPC (`live_trading_commands.jsonl`). The main engine must implement a command-queue processor to actually execute enable/disable actions.

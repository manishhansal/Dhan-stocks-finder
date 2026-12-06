# Live Trading Test Results

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Python:** 3.14  
**Test runner:** pytest 9.1.1

---

## Full Suite Results

```
853 passed, 1 skipped in 23.84s
```

**Baseline (pre-live-trading):** 793 passed, 1 skipped  
**New live trading tests:** 60 passed  
**Regressions:** 0

---

## New Test Classes and Counts

| Class | Tests | Status |
|-------|-------|--------|
| TestDhanTradingClient | 8 | PASS |
| TestLiveConfig | 9 | PASS |
| TestLiveRiskManager | 12 | PASS |
| TestLiveOrderManager | 6 | PASS |
| TestLiveTrader | 9 | PASS |
| TestPaperTraderCallbacks | 2 | PASS |
| TestLiveTradingStates | 5 | PASS |
| TestLiveTradingDashboardAPI | 2 | PASS |
| TestLiveReconciliation | 4 | PASS |
| TestLiveReportPersistence | 2 | PASS |
| **Total** | **60** | **PASS** |

---

## Critical Safety Verifications (Test Evidence)

| Requirement | Test | Result |
|-------------|------|--------|
| Live trading disabled by default | test_live_trading_disabled_by_default | PASS |
| Always disabled after restart | test_state_on_restart_always_disabled | PASS |
| Enable requires explicit auth check | test_enable_live_trading | PASS |
| Disabled state blocks paper mirroring | test_paper_trade_not_mirrored_when_disabled | PASS |
| Emergency stop blocks entries | test_emergency_stop_blocks_entries | PASS |
| Duplicate paper trade prevented | test_duplicate_paper_trade_prevented | PASS |
| Daily loss limit enforced | test_daily_loss_limit_blocks | PASS |
| Stale quote rejected | test_stale_quote_blocks | PASS |
| Excessive spread rejected | test_excessive_spread_blocks | PASS |
| After cutoff rejected | test_after_cutoff_blocks | PASS |
| Max positions enforced | test_max_positions_blocks | PASS |
| Insufficient capital rejected | test_insufficient_capital_blocks | PASS |
| Callback exception doesn't break paper | test_callback_exception_does_not_break_paper_trading | PASS |
| No credentials in stats/snapshots | test_no_credentials_in_stats | PASS |
| No credentials in status snapshot | test_status_snapshot_safe_fields | PASS |
| Correlation IDs are deterministic | test_correlation_id_deterministic | PASS |
| Reconciliation blocks on mismatch | test_should_block_entries_on_mismatch | PASS |
| Risk events written to JSONL | test_risk_event_written_to_jsonl | PASS |
| Order events written to JSONL | test_order_event_written_to_jsonl | PASS |
| Disable persists to disk | test_disable_persists_to_disk | PASS |

---

## Regression Tests (Pre-existing)

All 793 pre-existing tests continue to pass. Live trading changes do NOT affect:
- Signal generation (`test_live.py` — 61 tests)
- Paper trading (`test_paper_trading.py` — many tests)
- API contracts (`test_api_contract.py`)
- Risk controls (`test_risk_controls.py`)
- Backtest engine (`test_phase4_backtesting.py`)
- Reporting (`test_phase5_reporting.py`)
- Signal dedup (`test_signal_dedup.py`)
- WebSocket feed (`test_ws_live.py`)

---

## Frontend Type-Check and Build

```
TypeScript: 0 errors
Vite production build: 44 modules, 580ms
index.js: 72KB (16KB gzip)
```

---

## Tests NOT Run (Require Authorization)

| Test Category | Reason | Mitigation |
|---------------|--------|-----------|
| Place order against live Dhan | Requires live credentials + explicit authorization | Mocked |
| Modify order live | Requires live credentials + explicit authorization | Mocked |
| Cancel order live | Requires live credentials + explicit authorization | Mocked |
| Read-only fund limits from Dhan | Requires live credentials | Mocked |
| Read-only positions from Dhan | Requires live credentials | Mocked |
| Kill switch activation | High risk — affects entire account | Not implemented in tests |
| Session-end square-off in production | Requires live positions | Not safe to test automatically |

---

## Limitations Documented

1. No Dhan sandbox — order placement tested only with mocks
2. Access token renewal not implemented
3. Order update WebSocket (separate from market data feed) not integrated
4. Charges at close are estimates until trade book confirms
5. Command queue IPC requires engine-side processor

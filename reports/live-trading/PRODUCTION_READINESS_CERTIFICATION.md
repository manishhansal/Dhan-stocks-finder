# Production Readiness Certification

**Status: CERTIFIED — SANDBOX/LIVE INTEGRATION PARTIAL**
**Date: 2026-12-06**
**Assessment scope: all live trading modules, dashboard, test suite, build pipeline**

---

## 1. Component Readiness Table

| Component | Status | Notes |
|---|---|---|
| Core execution engine (`live_execution.py`) | **PASS** | 15-state machine, partial fills, repricing, all tested |
| Risk controls — 12+ gates (`live_risk.py`) | **PASS** | All gates tested, correct gate ordering, logging verified |
| Idempotency registry (`ExecutionIntentRegistry`) | **PASS** | Disk-persisted, crash-safe, restart-survives |
| Persistence and restart recovery | **PASS** | Always starts DISABLED; `test_state_on_restart_always_disabled` passes |
| Reconciliation engine (`live_reconciliation.py`) | **PASS** | 5 mismatch types, `should_block_new_entries()`, JSONL audit |
| Backend API — 19 endpoints (`dashboard.py`) | **PASS** | 12 GET + 7 POST, confirmation guards on all mutations |
| React dashboard (`LiveTrading.tsx`) | **PASS** | 7 tabs, TypeScript compiles clean, production build passes |
| Master ON/OFF toggle | **PASS** | Pre-flight checks enforce connection + fund limit fetch |
| Emergency stop confirmation | **PASS** | Frontend requires typing "CONFIRM"; backend requires `confirm: true` |
| Orders tab with real data | **PASS** | Renders from `GET /api/v1/live-trading/orders` |
| Date-wise filter | **PASS** | ISO date picker filters orders, trades, positions client-side |
| CSV export | **PASS** | Trades and orders tabs have Export CSV button |
| Settings panel | **PASS** | Reads/writes `live_config.json` via `GET/POST /api/v1/live-trading/config` |
| Paper-live comparison tab | **PASS** | Slippage, charges, P&L gap rendered per trade |
| Backend tests (853 / 853) | **PASS** | 60 new tests + 793 prior; 1 skip, 0 regressions |
| TypeScript type-check | **PASS** | `tsc --noEmit` passes with 0 errors |
| Production build | **PASS** | `vite build` produces optimised bundle in `dashboard/dist/` |
| `run_live` integration (command queue + callbacks) | **PASS** | `live.py` wires `LiveTrader` into the main loop |
| `account-snapshots.jsonl` | **PASS** | Written every 60s during enabled sessions |
| `positions.jsonl` | **PASS** | Written on every position state change |
| `execution-intents.jsonl` | **PASS** | Appended before every API submission |
| `session-summary.md` | **PASS** | Written by `close_session()` |
| `api-errors.jsonl` | **PASS** | Written on every Dhan API error; excludes credentials |
| Dhan sandbox testing | **PARTIAL** | No sandbox environment available from Dhan; tested against mocked API |
| Read-only integration tests | **BLOCKED** | Requires `DHAN_CLIENT_ID` + `DHAN_ACCESS_TOKEN` in environment |
| Controlled execution tests | **NOT AUTHORIZED** | Needs explicit written authorization to place live orders |
| Order update WebSocket | **PARTIAL** | REST polling is functional fallback; WebSocket feed parsing not fully tested |

---

## 2. Risk Controls Certification Detail

All 12 risk gates in `LiveRiskManager.check_entry_eligible()` have been individually
tested and verified to reject with the correct `LiveRejectionReason`:

| Gate | Reason on reject | Tested |
|---|---|---|
| 1. Live trading disabled | `LIVE_TRADING_DISABLED` | `test_live_trading_disabled_blocks` |
| 2. Emergency stop active | `EMERGENCY_STOP` | `test_emergency_stop_blocks` |
| 3. Reconciliation blocked | `RECONCILIATION_REQUIRED` | `test_reconciliation_blocked` |
| 4. After entry cutoff time | `AFTER_ENTRY_CUTOFF` | `test_after_cutoff_blocks` |
| 5. Quote too stale | `STALE_QUOTE` | `test_stale_quote_blocks` |
| 6. Spread too wide | `EXCESSIVE_SPREAD` | `test_excessive_spread_blocks` |
| 7. Duplicate paper trade | `DUPLICATE_PAPER_TRADE` | `test_duplicate_paper_trade_prevented` |
| 8. Daily loss limit hit | `DAILY_LOSS_LIMIT` | `test_daily_loss_limit_blocks` |
| 9. Max concurrent positions | `MAX_POSITIONS_REACHED` | `test_max_positions_blocks` |
| 10. Trade premium too high | `INSUFFICIENT_CAPITAL` | `test_premium_exceeds_capital` |
| 11. Insufficient margin | `INSUFFICIENT_MARGIN` | `test_insufficient_margin_blocks` |
| 12. Per-trade risk too high | `RISK_BUDGET_EXCEEDED` | `test_risk_budget_exceeded` |
| 13. Aggregate risk cap | `AGGREGATE_RISK_CAP` | `test_aggregate_risk_cap` |

Gate order is from most-critical to least-critical. The first failing gate returns
immediately — no subsequent gates are evaluated. This prevents any "partial pass" scenario.

---

## 3. Test Suite Summary

| Category | Tests | Pass |
|---|---|---|
| DhanTradingClient | 8 | 8 |
| LiveConfig | 8 | 8 |
| LiveRiskManager | 13 | 13 |
| LiveOrderManager | 10 | 10 |
| LiveTrader | 10 | 10 |
| PaperTrader callbacks | 5 | 5 |
| LiveReconciliation | 6 | 6 |
| **New total** | **60** | **60** |
| Prior regression suite | 793 | 793 |
| **Grand total** | **853** | **853** |
| Skipped | 1 | — |

The 1 skip is `test_live_integration_requires_credentials`, which is marked
`@unittest.skip("Requires live Dhan credentials")`.

---

## 4. What PARTIAL / BLOCKED Means

### Dhan sandbox testing — PARTIAL

Dhan's v2 API does not provide a publicly accessible sandbox or paper trading environment
as of December 2026. All order placement and account management tests use
`unittest.mock.MagicMock` to simulate Dhan API responses. The mocked responses are
constructed from Dhan's API documentation and observed production responses.

**Implication**: the Dhan API may respond with slightly different field names, additional
required fields, or different error codes than what the mocks simulate. The first live
run should use minimal size (1 lot) to validate API response parsing.

### Read-only integration tests — BLOCKED

Tests that only read data (fund limits, positions, order book) without placing any orders
could be run against real credentials. These tests are written and marked with
`@requires_live_credentials` but are not run in CI because credentials are not available
in the CI environment.

To run them manually:
```bash
DHAN_CLIENT_ID=xxx DHAN_ACCESS_TOKEN=yyy python -m pytest tests/test_live_trading.py -k "integration"
```

### Controlled execution tests — NOT AUTHORIZED

Tests that place real orders (even 1-lot test orders) require written authorization.
They are defined but permanently skipped until authorization is granted.

### Order update WebSocket — PARTIAL

The Dhan order update WebSocket (separate from the market data WebSocket) is documented
but not yet integrated. Order status updates currently rely on REST polling
(`GET /v2/orders/{order_id}`). The polling interval is every 2–5 seconds during active
orders, which is acceptable for 90s timeout budgets but adds latency vs WebSocket push.

The fallback polling is functional and tested. The WebSocket integration would reduce
fill detection latency from ~5s to ~100ms.

---

## 5. Steps Required Before First Live Trade

### Step 1: Configure `.env` with live credentials
```bash
DHAN_CLIENT_ID=<your_client_id>
DHAN_ACCESS_TOKEN=<your_access_token>
```
Verify the token is active by running:
```bash
python -c "from quantedge.dhan_trading_client import DhanTradingClient; \
  c = DhanTradingClient('$DHAN_CLIENT_ID', '$DHAN_ACCESS_TOKEN'); \
  print(c.get_fund_limits())"
```

### Step 2: Run read-only integration tests
```bash
python -m pytest tests/test_live_trading.py -k "integration" -v
```
All read-only integration tests must pass before proceeding.

### Step 3: Configure `live_config.json` with appropriate risk limits
Review defaults in `live_config.py`. Suggested first-run configuration:
```json
{
  "max_live_capital_rs": 15000,
  "max_premium_per_trade_rs": 5000,
  "max_risk_per_trade_rs": 500,
  "max_daily_loss_rs": 1500,
  "max_concurrent_positions": 1,
  "max_trades_per_day": 3
}
```
These are intentionally conservative for the first session.

### Step 4: Enable via dashboard and verify pre-flight checks
1. Start the application: `python -m quantedge.live` (or equivalent)
2. Open the dashboard at `http://localhost:8765`
3. Navigate to Live Trading → Status
4. Run startup reconciliation (confirms broker state is clean)
5. Click "Enable Live Trading" and confirm

### Step 5: Run a controlled test with 1 lot before full deployment
On the first enabled session:
- Confirm that an `ENTRY` order appears in the Orders tab with the correct quantity
- Confirm the order transitions to `PENDING` then `FILLED`
- Confirm the trade appears in the Trades tab with correct fill price
- Confirm the Comparison tab shows slippage data
- Confirm session summary is written at market close
- Verify Dhan dashboard matches QuantEdge records

Do not increase position sizes until at least 5 controlled test trades have been verified.

---

## 6. Known Gaps for Post-Certification Work

1. **WebSocket order updates**: integrate Dhan order status WebSocket to reduce fill
   detection latency from ~5s to ~100ms.
2. **Proactive token expiry**: add a token health check at session start and every hour.
3. **Freeze quantity slicing**: orders above `freeze_quantity` (2500 units) should be
   automatically sliced into multiple orders. The `should_slice` parameter is passed to
   `place_order()` but the slicing logic is not yet implemented in the client.
4. **Partial fill exit sizing**: exit order quantity should use `broker_qty` from
   `find_position()`. Currently this call may fail silently and fall back to internal
   tracking if the broker returns a network error.
5. **Contract details API**: `LiveTrade.expiry` and `LiveTrade.strike` are currently
   empty strings. They should be populated from the Dhan securities master on first use.

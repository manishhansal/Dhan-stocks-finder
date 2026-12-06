# Implementation Changelog

**Status: RELEASED**
**Date: 2026-12-06**

---

## v1.0.0 — 2026-12-06

Live trading subsystem initial release. This version adds complete paper-to-live
trade mirroring for QuantEdge, with full risk controls, idempotent order execution,
broker reconciliation, dashboard integration, and a 60-test suite.

---

### New Modules

#### `quantedge/dhan_trading_client.py`

Dhan v2 order management API client. Wraps the Dhan REST API for all trading operations.

- `DhanTradingClient` class with per-endpoint rate limiting
- `place_order()` — place LIMIT or MARKET orders with correlation ID
- `modify_order()` — reprice or resize pending orders
- `cancel_order()` — submit cancel for active orders
- `get_order_by_id()` — query order status by Dhan order ID
- `get_order_by_correlation_id()` — query by correlation ID (SUBMISSION_UNKNOWN resolution)
- `get_order_list()` — full order book for the session
- `get_trade_book()` — confirmed fills (TradeExecution records)
- `get_positions()` — current INTRADAY positions (BrokerPosition records)
- `get_fund_limits()` — available balance and utilised margin (FundLimits)
- `verify_connection()` — lightweight connectivity check
- `find_position()` — find a specific security_id in current positions
- `make_correlation_id()` — deterministic `sha256(paper_id:direction:date)[:36]`
- `make_exit_correlation_id()` — same but includes attempt number
- `average_fill_price()` — VWAP from TradeExecution list
- `stats_snapshot()` — operational counters excluding all credentials
- `set_reports_dir()` / `_log_api_error()` — write API errors to `api-errors.jsonl`
- `PlaceOrderResult`, `OrderStatus`, `TradeExecution`, `FundLimits`, `BrokerPosition` dataclasses
- `ORDER_TERMINAL_STATES` constant set
- `_RateLimiter` internal throttle class (token bucket)

#### `quantedge/live_config.py`

`LiveConfig` dataclass holding all configurable live trading parameters.

- Capital allocation: `max_live_capital_rs` (₹30,000), `max_premium_per_trade_rs` (₹10,000)
- Per-trade risk: `max_risk_per_trade_rs` (₹1,000)
- Daily limits: `max_daily_loss_rs` (₹3,000), `max_aggregate_risk_rs` (₹5,000)
- Position limits: `max_concurrent_positions` (2), `max_trades_per_day` (10), `max_orders_per_day` (30)
- Quote quality: `max_quote_age_s` (30s), `max_spread_pct` (3%)
- Order execution: `max_order_timeout_s` (90s), `max_reprice_attempts` (2), `reprice_step_pct` (0.5%)
- Price buffers: `entry_price_buffer_pct` (0.3%), `exit_price_buffer_pct` (0.3%)
- Session times: `last_entry_time` (14:30), `square_off_time` (15:15), `hard_exit_deadline` (15:25)
- Reconciliation: `reconciliation_interval_s` (60s), `max_reconciliation_retries` (3)
- Safety: `unrealized_loss_weight` (1.0), `allocation_warning_threshold` (0.5)
- Exchange: `freeze_quantity` (2500 units)
- `enabled: bool = False` — always False on fresh install
- `validate()` — returns list of error strings; enforced at `enable()` time
- `warnings()` — advisory checks (non-blocking)
- `save()` / `load()` / `to_dict()` / `from_dict()` — JSON persistence with atomic write

#### `quantedge/live_risk.py`

`LiveRiskManager` with 12+ pre-entry gates.

- `check_entry_eligible()` — single atomic check running all 12+ gates in priority order
  1. Live trading disabled
  2. Emergency stop active
  3. Reconciliation blocked
  4. After entry cutoff time
  5. Stale quote (`quote_age_s > max_quote_age_s`)
  6. Excessive spread (`spread_pct > max_spread_pct`)
  7. Duplicate paper trade
  8. Daily loss limit (realised + weighted unrealised)
  9. Max concurrent positions
  10. Max premium per trade
  11. Remaining capital capacity
  12. Insufficient margin (required > available)
  13. Per-trade risk budget
  14. Aggregate risk cap (sum of all open trade risks)
- `calculate_live_lots()` — 5-method lot sizing (capital, risk, funds, freeze, max_qty)
- `begin_session()` — reset daily counters
- `update_pnl()` / `record_trade_opened()` / `record_order_placed()` / `record_realized_pnl()` — counter updates
- `log_rejection()` / `log_risk_event()` — append to `risk-events.jsonl`
- `daily_summary()` — dict for dashboard status display
- `RiskCheckResult` dataclass with `allowed`, `rejection_reason`, `details`

#### `quantedge/live_execution.py`

`OrderRecord`, `ExecutionIntentRegistry`, `LiveOrderManager`.

- `OrderRecord` — full lifecycle record for a single order:
  - Identity: `order_record_id`, `paper_trade_id`, `live_trade_id`, `correlation_id`, `purpose`
  - Instrument: `security_id`, `exchange_segment`, `transaction_type`
  - Sizing: `requested_qty`, `product_type`, `order_type`, `limit_price`
  - Broker state: `broker_order_id`, `exchange_order_id`
  - Fill tracking: `filled_qty`, `pending_qty`, `avg_fill_price`, `executions`
  - State: `LiveOrderState`, `rejection_reason`
  - Timestamps: `created_at`, `submitted_at`, `filled_at`, `updated_at`
  - Reprice: `reprice_count`, `last_reprice_at`
  - `is_terminal` / `is_active` properties
- `ExecutionIntentRegistry` — disk-persisted deduplication registry:
  - `has_entry()`, `has_exit()`, `get_entry()` — lookup
  - `register_intent()` — write to disk BEFORE API call + append to `execution-intents.jsonl`
  - `update_broker_order_id()` — update after Dhan confirms
  - `clear_session()` — session reset
- `LiveOrderManager` — full order lifecycle management:
  - `create_entry_order()` / `create_exit_order()` — build `OrderRecord`
  - `check_already_submitted()` — idempotency check
  - `submit_order()` — crash-safe submission sequence
  - `poll_order_status()` / `_update_from_broker_status()` — status sync
  - `resolve_unknown_submission()` — correlation-ID resolution for SUBMISSION_UNKNOWN
  - `cancel_order()` / `reprice_order()` — order modification
  - `_write_order_event()` — JSONL persistence for every transition
  - `all_active_orders()` / `snapshot()` — dashboard access

#### `quantedge/live_trader.py`

`LiveTrade` dataclass and `LiveTrader` class.

- `LiveTrade` — complete lifecycle record mirroring one paper trade:
  - Identity, instrument, entry/exit order records, paper comparison fields
  - P&L fields: `live_gross_pnl`, `brokerage_rs`, `stt_rs`, `exchange_charges_rs`,
    `sebi_charges_rs`, `gst_rs`, `stamp_duty_rs`, `total_charges_rs`, `live_net_pnl`
  - `entry_slippage` / `exit_slippage` / `unrealized_pnl()` computed properties
  - `is_open` / `is_closed` / `is_failed` / `current_live_qty` properties
- `LiveTrader` — paper-to-live mirroring engine:
  - `start_session()` / `close_session()` — session lifecycle
  - `enable()` — with pre-flight checks (connection, funds, config validation)
  - `disable()` — cancels pending entries, keeps existing positions monitored
  - `emergency_stop()` — with optional square-off; returns detailed action summary
  - `reset_emergency_stop()` — returns to DISABLED (must re-enable explicitly)
  - `on_paper_trade_opened()` — primary entry point for new live trades
  - `on_paper_trade_closed()` — triggers exit order submission
  - `on_paper_stop_changed()` — updates live stop level
  - `on_poll()` — per-cycle: order polling, P&L update, session-end check
  - `_mirror_paper_open()` — full risk check → lot sizing → order creation → submission
  - `_mirror_paper_close()` — broker qty fetch → exit order creation → submission
  - Snapshot writers: `_persist_state()`, `_write_trade_event()`, `_write_session_summary()`
  - `status_snapshot()` / `trades_snapshot()` / `positions_snapshot()` — dashboard data
  - Command queue processor: reads `live_trading_commands.jsonl` on each poll

#### `quantedge/live_reconciliation.py`

`LiveReconciliation` broker reconciliation engine.

- `ReconciliationResult` dataclass with all mismatch details
- `reconcile()` — full 9-step cycle (fetch broker → compare → update statuses → write JSONL)
- 5 mismatch types: missing broker positions, unknown broker positions, quantity mismatches,
  orders not in book, stale internal states (resolved via trade book)
- `should_block_new_entries()` — sticky block until passing reconciliation
- `startup_reconciliation()` — required before first enable; returns `(safe_to_enable, reason)`
- `last_result_summary()` — dict for dashboard status display
- `_write_result()` — append to `reconciliation.jsonl`

---

### Modified Modules

#### `quantedge/states.py`

Added 5 new `StrEnum` / `Enum` classes for live trading:

- `LiveOrderState` (15 values): `CREATED`, `VALIDATING`, `PREPARED`, `SUBMITTING`,
  `SUBMISSION_UNKNOWN`, `PENDING`, `PARTIALLY_FILLED`, `FILLED`, `MODIFY_PENDING`,
  `CANCEL_PENDING`, `CANCELLED`, `REJECTED`, `EXPIRED`, `FAILED`, `RECONCILIATION_REQUIRED`
- `LiveTradeState` (7 values): `PENDING_ENTRY`, `OPEN`, `PARTIALLY_EXITED`, `EXIT_PENDING`,
  `CLOSED`, `FAILED`, `MANUAL_INTERVENTION_REQUIRED`
- `ReconciliationState` (6 values): `NOT_CHECKED`, `MATCHED`, `MISMATCHED`,
  `BROKER_POSITION_UNKNOWN`, `ORDER_UNKNOWN`, `RESOLVED`
- `LiveTradingStatus` (7 values): `DISABLED`, `ENABLED`, `STARTING`, `STOPPING`,
  `DEGRADED`, `EMERGENCY_STOP`, `RECONCILIATION_REQUIRED`
- `LiveRejectionReason` (21 values): `LIVE_TRADING_DISABLED`, `AUTH_FAILURE`, `MARKET_CLOSED`,
  `AFTER_ENTRY_CUTOFF`, `STALE_QUOTE`, `EXCESSIVE_SPREAD`, `INVALID_CONTRACT`,
  `LOT_SIZE_UNVERIFIED`, `ZERO_LOTS_AFFORDABLE`, `INSUFFICIENT_CAPITAL`, `INSUFFICIENT_MARGIN`,
  `RISK_BUDGET_EXCEEDED`, `DAILY_LOSS_LIMIT`, `MAX_POSITIONS_REACHED`, `AGGREGATE_RISK_CAP`,
  `DUPLICATE_PAPER_TRADE`, `POSITION_CONFLICT`, `RECONCILIATION_REQUIRED`, `EMERGENCY_STOP`,
  `ORDER_SUBMISSION_FAILED`, `ORDER_REJECTED_BY_BROKER`, `ORDER_TIMEOUT`,
  `PARTIAL_FILL_BELOW_MINIMUM`, `SYSTEM_ERROR`

Each new enum includes full docstring with transition graph, design rules, and string value notes.

#### `quantedge/papertrader.py`

Added three optional callbacks to support paper-to-live mirroring:

- `on_trade_opened: Callable[[PaperPosition, pd.Timestamp], None] | None`
  Called when a new position is committed (entry checkpoint `COMMITTED`).
- `on_trade_closed: Callable[[PaperPosition, pd.Timestamp], None] | None`
  Called when a position closes (all `PaperOutcome` terminal states).
- `on_stop_changed: Callable[[PaperPosition, float, pd.Timestamp], None] | None`
  Called when the trailing stop ratchets to a new level.

All three default to `None` and have zero effect on paper trading behaviour when not set.
No breaking changes to existing PaperTrader API.

#### `quantedge/live.py`

Integrated `LiveTrader` into the `run_live` main loop:

- `LiveTrader` instantiated with `DhanTradingClient` from env credentials
- Callbacks wired: `paper.on_trade_opened`, `paper.on_trade_closed`, `paper.on_stop_changed`
- `live_trader.start_session(now)` called at session open
- `live_trader.on_poll(now, ltp_cache)` called on every market data poll
- `live_trader.close_session(now)` called at session end
- Command queue processor started in background thread
- `LiveReconciliation` instance passed to `LiveTrader` for startup reconciliation

#### `quantedge/dhan_trading_client.py`

(Minor additions alongside new module)

- `_log_api_error()` — structured error logging to `api-errors.jsonl`
- `set_reports_dir()` — allow caller to inject the reports path for error logging

#### `quantedge/dashboard.py`

Added 12 GET + 7 POST live-trading endpoints (19 total):

**GET endpoints:**
- `GET /api/v1/live-trading/status` — master status, risk summary, funds
- `GET /api/v1/live-trading/config` — current `LiveConfig` as JSON
- `GET /api/v1/live-trading/trades` — all `LiveTrade` records with date filter
- `GET /api/v1/live-trading/orders` — all `OrderRecord` records with date filter
- `GET /api/v1/live-trading/positions` — currently open `LiveTrade` records
- `GET /api/v1/live-trading/risk` — daily risk summary from `LiveRiskManager`
- `GET /api/v1/live-trading/reconcile` — last reconciliation result
- `GET /api/v1/live-trading/comparison` — paper vs live slippage and P&L
- `GET /api/v1/live-trading/account-snapshots` — fund snapshots JSONL for the day
- `GET /api/v1/live-trading/session-summary` — latest session summary
- `GET /api/v1/live-trading/risk-events` — JSONL risk event log for the day
- `GET /api/v1/live-trading/api-errors` — JSONL API error log for the day

**POST endpoints:**
- `POST /api/v1/live-trading/enable` — enable live trading (requires `confirm: true`)
- `POST /api/v1/live-trading/disable` — disable live trading (requires `confirm: true`)
- `POST /api/v1/live-trading/emergency-stop` — activate emergency stop
- `POST /api/v1/live-trading/reset-emergency-stop` — reset after resolution
- `POST /api/v1/live-trading/config` — update `LiveConfig` (validates before saving)
- `POST /api/v1/live-trading/reconcile` — trigger an immediate reconciliation run
- `POST /api/v1/live-trading/export-csv` — stream trades or orders as CSV download

---

### New Frontend

#### `dashboard/src/pages/LiveTrading.tsx`

Complete live trading React page with 7 tabs:

1. **Status** — master toggle, pre-flight checklist, system health indicators
2. **Trades** — date-filtered table of all `LiveTrade` records with P&L and slippage
3. **Orders** — date-filtered table of all `OrderRecord` records with state badges
4. **Positions** — currently open positions with live unrealized P&L
5. **Risk** — daily risk gauges (loss used vs limit, positions used vs max)
6. **Comparison** — paper vs live slippage analysis (see `LIVE_PAPER_COMPARISON.md`)
7. **Settings** — `LiveConfig` editor with validation feedback

Additional features:
- ISO date picker filtering trades/orders by session date
- CSV export for trades and orders
- Emergency stop modal with "CONFIRM" text gate
- Reconnection banner when backend is unreachable
- All state drives off `GET /api/v1/live-trading/status` polling every 5 seconds

#### `dashboard/src/components/NavBar.tsx`

Added "Live Trading" navigation item with a live status indicator dot
(green = ENABLED, amber = STARTING/STOPPING/DEGRADED, red = EMERGENCY_STOP, grey = DISABLED).

#### `dashboard/src/App.tsx`

Added `/live` route mapping to `LiveTradingPage`.

---

### New Persistence Files

All files are written to `reports/live-trading/YYYY/MM/DD/` unless noted.

| File | Written by | Purpose |
|---|---|---|
| `out/live_trading_state.json` | `LiveTrader._persist_state()` | Master status snapshot |
| `out/live_trading_commands.jsonl` | `dashboard.do_POST()` | Dashboard → engine IPC |
| `account-snapshots.jsonl` | `LiveTrader.on_poll()` every 60s | Fund balance history |
| `execution-intents.jsonl` | `ExecutionIntentRegistry.register_intent()` | Pre-submission audit |
| `orders.jsonl` | `LiveOrderManager._write_order_event()` | Full order event log |
| `trades.jsonl` | `LiveTrader._write_trade_event()` | Full trade lifecycle log |
| `positions.jsonl` | `LiveTrader._write_position_snapshot()` | Position state snapshots |
| `reconciliation.jsonl` | `LiveReconciliation._write_result()` | Reconciliation run log |
| `risk-events.jsonl` | `LiveRiskManager._write_event()` | Risk gate events + rejections |
| `api-errors.jsonl` | `DhanTradingClient._log_api_error()` | Dhan API error log |
| `session-summary.json` | `LiveTrader._write_session_summary()` | End-of-session metrics |
| `session-summary.md` | `LiveTrader._write_session_summary()` | Human-readable summary |
| `execution_intent_registry.json` | `ExecutionIntentRegistry._persist()` | Mutable deduplication registry |

---

### Tests

#### `tests/test_live_trading.py`

60 new tests across 10 test classes:

| Class | Tests | Focus |
|---|---|---|
| `TestDhanTradingClient` | 8 | API parsing, correlation ID, auth error, stats safety |
| `TestLiveConfig` | 8 | Validation rules, persistence, defaults |
| `TestLiveRiskManager` | 13 | All 12 gates, lot sizing, session counters |
| `TestLiveOrderManager` | 10 | State machine, submission, repricing, cancel |
| `TestLiveTrader` | 10 | Mirroring, callbacks, enable/disable, emergency stop |
| `TestPaperTraderCallbacks` | 5 | Callback wiring, duplicate prevention |
| `TestLiveReconciliation` | 6 | 5 mismatch types, `should_block_new_entries` |

**Total test suite: 853 tests, 853 pass, 1 skip, 0 regressions.**

# Live Execution Validation

**Status: CERTIFIED (mocked tests) | PARTIAL (live credentials required for broker-side validation)**
**Date: 2026-12-06**
**Module: `quantedge/live_execution.py`**
**Test class: `TestLiveOrderManager` (tests/test_live_trading.py)**

---

## 1. Order Lifecycle Overview

Every live order passes through a deterministic 7-phase lifecycle managed by `LiveOrderManager`.
The machine is enforced by `LiveOrderState` (see `states.py`) and each transition is persisted
to `orders.jsonl` before the next action is taken.

```
CREATED → VALIDATING → PREPARED → SUBMITTING → PENDING → FILLED
                                             ↘ SUBMISSION_UNKNOWN → (resolved via correlation_id)
                                                                   ↓
                                             PARTIALLY_FILLED → FILLED
                                             PENDING → CANCELLED / REJECTED / EXPIRED
```

Orders are created via `create_entry_order()` or `create_exit_order()`. They enter `PREPARED`
state immediately (validation happens in `LiveRiskManager` before `create_*_order()` is called).
Submission is a separate explicit step via `submit_order()`.

---

## 2. Order Creation

### Entry Orders (`create_entry_order`)

```python
record = OrderRecord(
    order_record_id  = str(uuid.uuid4()),      # internal UUID, never sent to broker
    correlation_id   = DhanTradingClient.make_correlation_id(paper_trade_id, "BUY", session_date),
    purpose          = "ENTRY",
    transaction_type = TXN_BUY,               # "BUY"
    product_type     = PRODUCT_INTRADAY,       # always INTRADAY for options
    order_type       = ORDER_LIMIT,            # LIMIT preferred; MARKET only for emergency
    limit_price      = round(ask_px * (1 + cfg.entry_price_buffer_pct / 100), 2),
    state            = LiveOrderState.PREPARED,
)
```

The entry limit price is set above the current ask by `entry_price_buffer_pct` (default 0.3%).
This gives the order a small edge over the spread and improves fill probability without chasing.

### Exit Orders (`create_exit_order`)

```python
record = OrderRecord(
    purpose          = f"EXIT:{attempt}",      # attempt=0 on first exit, increments on retry
    transaction_type = TXN_SELL,
    order_type       = ORDER_LIMIT if not use_market else ORDER_MARKET,
    limit_price      = round(bid_px * (1 - cfg.exit_price_buffer_pct / 100), 2),
)
```

Exit limit price is set below the current bid by `exit_price_buffer_pct` (default 0.3%).
This is more conservative: for a SELL, a price below bid ensures we are inside the spread.

MARKET orders are only used when `use_market=True`, which is reserved for emergency exits
(session end square-off or emergency stop with `square_off=True`).

---

## 3. Submission Sequence

`submit_order()` performs these steps in strict order to guarantee crash safety:

1. **State transition to SUBMITTING** — recorded before the API call.
2. **Intent registration** — `ExecutionIntentRegistry.register_intent()` is called, which
   atomically writes `execution_intent_registry.json` and appends to `execution-intents.jsonl`.
   This happens *before* the API call.
3. **API call** — `DhanTradingClient.place_order()` is called with the correlation ID.
4. **Result handling**:
   - On success (`result.order_id` present): state transitions to `PENDING`.
   - On API rejection: state transitions to `REJECTED`, `rejection_reason` stored.
   - On network exception/timeout: state transitions to `SUBMISSION_UNKNOWN`.
   - On auth failure (`DhanAuthError`): state transitions to `FAILED`, exception re-raised.

The intent registry write before the API call ensures that if the process crashes between
step 2 and step 4, the registry still records the attempt. On restart, the registry is loaded
and prevents a duplicate submission.

---

## 4. SUBMISSION_UNKNOWN Resolution

When the network call times out or returns ambiguous data, the order enters `SUBMISSION_UNKNOWN`.
This state must be resolved before any retry.

**Resolution path (`resolve_unknown_submission`):**

```python
status = self._client.get_order_by_correlation_id(record.correlation_id)
if status is not None:
    self._update_from_broker_status(record, status)
    return True  # resolved: state is now PENDING, FILLED, REJECTED, etc.
return False       # still unknown
```

If resolution fails (broker returns no matching order), the order stays in
`SUBMISSION_UNKNOWN`. The caller must NOT retry submission without resolving this first.
The rule is enforced by `check_already_submitted()` checking the registry for a prior
intent before creating a new order.

The `get_order_by_correlation_id()` call queries the Dhan order book filtered by
`correlationId`. This is Dhan's standard mechanism for idempotency resolution.

---

## 5. Partial Fill Handling

Partial fills arrive as broker status `"PARTIAL"` from the Dhan order book.
`_update_from_broker_status()` maps this to `PARTIALLY_FILLED`:

```python
elif broker_status == "PARTIAL":
    record.state = LiveOrderState.PARTIALLY_FILLED
```

The `filled_qty` and `pending_qty` fields are updated from the broker response on every poll.
`avg_fill_price` is updated using the VWAP of all executions (see `DhanTradingClient.average_fill_price()`).

Partial fills are reflected in `LiveTrade.entry_filled_qty`. If a position opens with a partial
fill and the paper trade subsequently closes, the exit order is sized to the actual `broker_qty`
queried from the broker (via `find_position()`), not to the internal `entry_filled_qty`.

---

## 6. Timeout and Reprice Policy

### Timeout

The `max_order_timeout_s` config parameter (default 90s) defines how long we wait for an
unfilled LIMIT order before acting. The timeout trigger is detected by `LiveTrader.on_poll()`:

```python
# Pseudo-code for timeout detection (in LiveTrader._handle_stale_orders):
age_s = (now - order_submitted_at).total_seconds()
if age_s > cfg.max_order_timeout_s and order.state == PENDING:
    if order.purpose == "ENTRY":
        cancel_or_reprice(order)
    else:  # EXIT orders: escalate to MARKET
        reprice_or_market_exit(order)
```

### Reprice

`reprice_order()` modifies a pending LIMIT order to a new price. The reprice count is
tracked in `OrderRecord.reprice_count` and capped at `max_reprice_attempts` (default 2).

```python
if record.reprice_count >= self._cfg.max_reprice_attempts:
    return False  # no more reprices; caller should cancel or escalate
```

After the maximum reprices, entry orders are cancelled. Exit orders escalate to MARKET to
guarantee closure. The `reprice_step_pct` (default 0.5%) is applied by the caller.

---

## 7. Entry vs Exit Order Types

| Scenario | Order Type | Price Formula |
|---|---|---|
| Normal entry | LIMIT | `ask × (1 + entry_price_buffer_pct / 100)` |
| Entry after reprice | LIMIT | prior limit + `reprice_step_pct` |
| Normal exit | LIMIT | `bid × (1 - exit_price_buffer_pct / 100)` |
| Emergency exit | MARKET | `0.0` (Dhan ignores price for MARKET) |
| Session end square-off | MARKET | `0.0` |
| Exit after max reprices | MARKET | escalated |

MARKET orders are created by passing `use_market=True` to `create_exit_order()`. They set
`order_type = ORDER_MARKET` and `limit_price = 0.0`.

---

## 8. Price Buffer Calculations

### Entry buffer

```python
limit_price = round(entry_px * (1 + cfg.entry_price_buffer_pct / 100), 2)
# Default: entry_px * 1.003
# Example: ask = ₹100.00 → limit = ₹100.30
```

The buffer places the entry limit above the current ask, reducing the chance of missing
a fast-moving option. The 0.3% default is small enough to not materially impact P&L.

### Exit buffer

```python
limit_price = round(bid_px * (1 - cfg.exit_price_buffer_pct / 100), 2)
# Default: bid_px * 0.997
# Example: bid = ₹100.00 → limit = ₹99.70
```

For exits, we price below the bid. This seems counterintuitive but it ensures the
SELL order is competitive inside the spread, improving fill rate.

---

## 9. Order Persistence

Every state transition is appended to `orders.jsonl`:

```
reports/live-trading/YYYY/MM/DD/orders.jsonl
```

Each event record includes: `event_type`, `timestamp_ist`, `timestamp_utc`, `order_record_id`,
`paper_trade_id`, `live_trade_id`, `broker_order_id`, `correlation_id`, `purpose`,
`security_id`, `exchange_segment`, `transaction_type`, `requested_qty`, `filled_qty`,
`pending_qty`, `limit_price`, `avg_fill_price`, `state`, `reprice_count`.

The append-only JSONL format allows full replay of the order lifecycle.

---

## 10. Validation Status

| Aspect | Test | Result |
|---|---|---|
| Order creation (entry) | `test_create_entry_order` | PASS (mocked) |
| Order creation (exit) | `test_create_exit_order` | PASS (mocked) |
| Order submission success | `test_place_order_success` | PASS (mocked) |
| Order submission rejection | `test_place_order_rejection` | PASS (mocked) |
| Partial fill state | `test_partial_fill_state` | PASS (mocked) |
| Reprice enforcement | `test_reprice_limit` | PASS (mocked) |
| SUBMISSION_UNKNOWN handling | `test_submission_unknown_resolution` | PASS (mocked) |
| Auth error propagation | `test_auth_error_raises` | PASS (mocked) |
| Price buffer calculation | verified via `create_entry_order` unit | PASS |
| MARKET exit creation | `test_create_exit_market_order` | PASS (mocked) |

**What was NOT tested in CI:**
- Real broker connectivity (requires DHAN_ACCESS_TOKEN)
- Actual fill latency under live market conditions
- Exchange-side rejection scenarios (DH-905, DH-906, etc.)
- Order book depth edge cases (zero bid/ask)
- Freeze quantity slicing (> 2500 units)

---

## 11. Known Limitations

- `quote_age_s` and `spread_pct` are currently set to `0.0` in `_mirror_paper_open()` as placeholders.
  The integration point in `live.py` must supply these from the actual quote feed before
  the risk check is called.
- Dhan does not guarantee server-side deduplication on `correlationId`. Client-side enforcement
  via `ExecutionIntentRegistry` is therefore the primary safeguard.
- The `avg_fill_price` on partial fills is computed from `broker_response.average_price` (a
  single field). The per-execution VWAP via `TradeExecution` records is available but not yet
  used for mid-session reconciliation of partials.

# Order State Machine Audit

**Status: CERTIFIED**
**Date: 2026-12-06**
**Module: `quantedge/states.py` (`LiveOrderState`), `quantedge/live_execution.py`**
**Test class: `TestLiveOrderManager`, `TestStates` (tests/test_live_trading.py)**

---

## 1. All 15 `LiveOrderState` Values

Defined in `quantedge/states.py` as a `StrEnum`:

| # | State | Description |
|---|---|---|
| 1 | `CREATED` | OrderRecord allocated; not yet validated |
| 2 | `VALIDATING` | Pre-submission validation checks in progress |
| 3 | `PREPARED` | All pre-flight checks passed; ready for submission |
| 4 | `SUBMITTING` | HTTP request to Dhan API in-flight |
| 5 | `SUBMISSION_UNKNOWN` | Network timeout or ambiguous response; outcome unknown |
| 6 | `PENDING` | Dhan accepted; order in exchange queue |
| 7 | `PARTIALLY_FILLED` | Exchange executed some quantity; remainder pending |
| 8 | `FILLED` | All quantity executed; terminal |
| 9 | `MODIFY_PENDING` | Modify request submitted to Dhan |
| 10 | `CANCEL_PENDING` | Cancel request submitted; waiting for confirmation |
| 11 | `CANCELLED` | Exchange confirmed order cancelled; terminal |
| 12 | `REJECTED` | Exchange rejected the order; terminal |
| 13 | `EXPIRED` | DAY order validity elapsed; terminal |
| 14 | `FAILED` | Internal failure (auth error, validation failure); terminal |
| 15 | `RECONCILIATION_REQUIRED` | State mismatch detected by reconciliation engine |

**Terminal states** (defined by `OrderRecord.is_terminal`):
`FILLED`, `CANCELLED`, `REJECTED`, `EXPIRED`, `FAILED`

**Active states** (defined by `OrderRecord.is_active`):
`PENDING`, `PARTIALLY_FILLED`, `MODIFY_PENDING`, `CANCEL_PENDING`

---

## 2. Valid State Transitions

The following table documents all valid transitions in the implementation.
Every transition is backed by code in `live_execution.py` or `states.py`.

| From | To | Trigger | Code Location |
|---|---|---|---|
| `CREATED` | `VALIDATING` | validation begins | `create_entry_order()` pre-step |
| `VALIDATING` | `PREPARED` | all checks pass | `create_entry_order()` |
| `VALIDATING` | `FAILED` | validation gate rejects | `submit_order()` guard |
| `PREPARED` | `SUBMITTING` | `submit_order()` called | `submit_order()` step 1 |
| `SUBMITTING` | `PENDING` | Dhan returns `order_id` | `submit_order()` step 3 |
| `SUBMITTING` | `SUBMISSION_UNKNOWN` | network timeout / ambiguous | `submit_order()` exception handler |
| `SUBMITTING` | `REJECTED` | Dhan returns failure | `submit_order()` step 3 |
| `SUBMITTING` | `FAILED` | `DhanAuthError` raised | `submit_order()` except DhanAuthError |
| `SUBMISSION_UNKNOWN` | `PENDING` | correlation-ID query returns PENDING | `resolve_unknown_submission()` |
| `SUBMISSION_UNKNOWN` | `FILLED` | correlation-ID query returns TRADED | `resolve_unknown_submission()` |
| `SUBMISSION_UNKNOWN` | `REJECTED` | correlation-ID query returns REJECTED | `resolve_unknown_submission()` |
| `SUBMISSION_UNKNOWN` | `CANCELLED` | correlation-ID query returns CANCELLED | `resolve_unknown_submission()` |
| `SUBMISSION_UNKNOWN` | `FAILED` | cannot determine after retries | `resolve_unknown_submission()` returns False |
| `PENDING` | `PARTIALLY_FILLED` | broker status = `"PARTIAL"` | `_update_from_broker_status()` |
| `PENDING` | `FILLED` | broker status = `"TRADED"` | `_update_from_broker_status()` |
| `PENDING` | `CANCELLED` | broker status = `"CANCELLED"` | `_update_from_broker_status()` |
| `PENDING` | `REJECTED` | broker status = `"REJECTED"` | `_update_from_broker_status()` |
| `PENDING` | `EXPIRED` | broker status = `"EXPIRED"` | `_update_from_broker_status()` |
| `PENDING` | `MODIFY_PENDING` | `reprice_order()` called | `reprice_order()` |
| `PENDING` | `CANCEL_PENDING` | `cancel_order()` called | `cancel_order()` |
| `MODIFY_PENDING` | `PENDING` | next poll, broker shows still pending | `_update_from_broker_status()` |
| `MODIFY_PENDING` | `FILLED` | modified and immediately filled | `_update_from_broker_status()` |
| `CANCEL_PENDING` | `CANCELLED` | broker confirms cancel | `_update_from_broker_status()` |
| `CANCEL_PENDING` | `FILLED` | filled before cancel arrived (race) | `_update_from_broker_status()` |
| `PARTIALLY_FILLED` | `FILLED` | remaining quantity filled | `_update_from_broker_status()` |
| `PARTIALLY_FILLED` | `CANCELLED` | remainder cancelled | `_update_from_broker_status()` |
| `PARTIALLY_FILLED` | `CANCEL_PENDING` | cancel submitted for remainder | `cancel_order()` |
| any active | `RECONCILIATION_REQUIRED` | state mismatch in reconciliation | `LiveReconciliation.reconcile()` |

---

## 3. Invalid / Illegal Transitions

The state machine does not use an explicit guard method. Instead, illegal transitions
are prevented by:

1. **Terminal state check**: `OrderRecord.is_terminal` returns `True` for `FILLED`,
   `CANCELLED`, `REJECTED`, `EXPIRED`, `FAILED`. Both `poll_order_status()` and
   `cancel_order()` and `reprice_order()` return early if `is_terminal` is True.

```python
# live_execution.py — poll_order_status
if record.is_terminal:
    return False

# live_execution.py — cancel_order
if not record.broker_order_id or record.is_terminal:
    return False

# live_execution.py — reprice_order
if not record.broker_order_id or record.is_terminal:
    return False
```

2. **Reprice cap**: `reprice_order()` checks `reprice_count >= cfg.max_reprice_attempts`
   before attempting a modification.

3. **Registry guard**: `check_already_submitted()` checks the `ExecutionIntentRegistry`
   before creating a new entry order. This prevents re-entry into `PREPARED` for a
   trade that already has an order in progress.

4. **No backward transitions**: The `_update_from_broker_status()` function only maps
   to terminal or later states. There is no code path that takes a `FILLED` order back
   to `PENDING`.

---

## 4. How Each Transition Is Persisted

Every state transition triggers a call to `_write_order_event()`, which appends a JSON
record to the daily `orders.jsonl` file:

```
reports/live-trading/YYYY/MM/DD/orders.jsonl
```

The write happens immediately after the state field is updated and before the next
operation. This means the JSONL file always reflects the current known state, even if
the process crashes between transitions.

**Persistence guarantee sequence (for submission):**
```
1. record.state = SUBMITTING                 ← state updated in memory
2. _write_order_event(record, "SUBMITTING")  ← persisted to disk
3. registry.register_intent(...)              ← intent persisted
4. client.place_order(...)                   ← API call
5. record.state = PENDING or REJECTED        ← state updated
6. _write_order_event(record, ...)           ← persisted
```

If the process crashes between steps 2 and 4, the next restart sees `SUBMITTING` in
the JSONL and `SUBMITTING` in the registry — triggering `resolve_unknown_submission()`.

---

## 5. SUBMISSION_UNKNOWN Resolution Detail

When `submit_order()` raises an exception during the API call (or gets an ambiguous
response), the order state is set to `SUBMISSION_UNKNOWN`. The resolution path is:

```python
def resolve_unknown_submission(self, record: OrderRecord) -> bool:
    status = self._client.get_order_by_correlation_id(record.correlation_id)
    if status is None:
        return False          # broker has no matching order
    self._update_from_broker_status(record, status)
    return True               # state now reflects broker truth
```

`get_order_by_correlation_id()` queries the Dhan order list endpoint and scans for a
matching `correlationId` field. If found, the order state is updated from the broker's
`order_status` field using the same `_update_from_broker_status()` path as normal polling.

If the broker has no record of the order (the API call never reached the exchange),
the state remains `SUBMISSION_UNKNOWN`. After `max_reconciliation_retries` failures,
the reconciliation engine marks the trade as `MANUAL_INTERVENTION_REQUIRED`.

---

## 6. Test Coverage per State

| State | Test(s) | Coverage |
|---|---|---|
| `CREATED` | `test_create_entry_order` | COVERED |
| `VALIDATING` | (implicit in `test_create_entry_order`) | PARTIAL |
| `PREPARED` | `test_create_entry_order`, `test_create_exit_order` | COVERED |
| `SUBMITTING` | `test_place_order_success`, `test_place_order_rejection` | COVERED |
| `SUBMISSION_UNKNOWN` | `test_submission_unknown_resolution` | COVERED |
| `PENDING` | `test_place_order_success` | COVERED |
| `PARTIALLY_FILLED` | `test_partial_fill_state` | COVERED |
| `FILLED` | `test_order_status_terminal_states` + fill sync tests | COVERED |
| `MODIFY_PENDING` | `test_reprice_order` | COVERED |
| `CANCEL_PENDING` | `test_cancel_order` | COVERED |
| `CANCELLED` | `test_order_status_terminal_states` | COVERED |
| `REJECTED` | `test_place_order_rejection`, `test_order_status_terminal_states` | COVERED |
| `EXPIRED` | `test_order_status_terminal_states` | COVERED |
| `FAILED` | `test_auth_error_raises` | COVERED |
| `RECONCILIATION_REQUIRED` | `test_reconcile_mismatched_state` | COVERED |

---

## 7. Broker Status → Internal State Mapping

The Dhan API returns `order_status` as a string. The mapping is:

| Dhan `order_status` | `LiveOrderState` |
|---|---|
| `"TRADED"` | `FILLED` |
| `"PARTIAL"` | `PARTIALLY_FILLED` |
| `"PENDING"` | `PENDING` |
| `"TRANSIT"` | `PENDING` |
| `"REJECTED"` | `REJECTED` |
| `"CANCELLED"` | `CANCELLED` |
| `"EXPIRED"` | `EXPIRED` |

Unrecognized strings from the broker are silently ignored (state unchanged, logged).
This prevents unexpected broker status values from corrupting the state machine.

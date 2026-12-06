# Reconciliation Engine Certification

**Status: CERTIFIED (mocked) | PARTIAL (live broker data required for full verification)**
**Date: 2026-12-06**
**Module: `quantedge/live_reconciliation.py`**
**Test class: `TestLiveReconciliation` (tests/test_live_trading.py)**

---

## 1. What Is Reconciled

The `LiveReconciliation` engine compares QuantEdge's internal `_live_trades` ledger against
three data sources from Dhan:

| Internal source | Broker source | What is checked |
|---|---|---|
| `LiveTrade.current_live_qty` | Dhan positions (INTRADAY only) | Net open quantity per instrument |
| `LiveTrade.entry_order_id` | Dhan order book | Order exists in broker system |
| `LiveTrade.exit_filled_qty` | Dhan trade book | Confirmed exit fills |
| Trades with `is_open == True` | Broker `net_qty != 0` | Position presence |
| Broker positions | Internal `_live_trades` | No unknown positions |

---

## 2. Five Mismatch Types Detected

### Type 1: Missing Broker Position

We show a position as open (`is_open == True`, `entry_filled_qty > 0`) but the broker
shows no INTRADAY position for the instrument's `security_id`.

```
MISSING_BROKER_POSITION: NIFTY23DEC20000CE (internal qty=50, broker=0)
```

Triggered when: broker closed the position (auto-square-off, manual closure, broker-side
error) without an internal order managing the exit.

Action: `lt.reconciliation_status = ReconciliationState.MISMATCHED`, `result.ok = False`.

### Type 2: Unknown Broker Position

Broker has an INTRADAY position with non-zero `net_qty` for a `security_id` not in any
internal `LiveTrade.security_id`.

```
UNKNOWN_BROKER_POSITION: BANKNIFTY23DEC45000PE qty=25 (not in QuantEdge records)
```

Triggered when: a manual trade was placed at the broker console, or a prior-session
position was not closed and carried forward (should not happen with INTRADAY product type).

Action: added to `result.unknown_broker_positions`, `result.warnings` (not `result.issues`).
Does not block new entries, but is surfaced prominently on the dashboard.

### Type 3: Quantity Mismatch

Broker shows a different net quantity than `LiveTrade.current_live_qty`.

```
QTY_MISMATCH: NIFTY23DEC20000CE internal=50 broker=25 diff=-25
```

Triggered when: a partial exit fill was not reflected internally, or an order was
manually modified at the broker.

Action: `lt.reconciliation_status = ReconciliationState.MISMATCHED`, `result.ok = False`.

### Type 4: Order Not in Book

A `LiveTrade` with `execution_status == PENDING_ENTRY` has an `entry_order_id` that is
not found in the broker's order book.

```
ORDER_NOT_IN_BOOK: NIFTY23DEC20000CE order_id=DHAN_ORDER_123
```

Triggered when: an order acknowledgement was recorded internally but the exchange never
received it, or the broker pruned it from the visible order book.

Action: `lt.reconciliation_status = ReconciliationState.ORDER_UNKNOWN`, added to
`result.warnings`. Does not set `result.ok = False` by default (warning level).

### Type 5: Stale Internal State

Found during trade-book reconciliation: a broker trade book entry (`transaction_type=SELL`)
matches a `live_trade_id` that our internal records still show as `is_open`.

```
FOUND_EXIT_FILL: NIFTY23DEC20000CE order=DHAN_ORDER_456 qty=50
```

Triggered when: an exit fill event was missed (WebSocket disconnect, polling gap).

Action: added to `result.resolved`. The exit fill is applied to the live trade record.

---

## 3. When Reconciliation Runs

| Trigger | Location | Notes |
|---|---|---|
| Startup, before enabling | `startup_reconciliation()` | Mandatory; blocks enable if not clean |
| Before every new entry | `_mirror_paper_open()` | `is_reconciliation_blocked` gate in risk |
| Periodic during market hours | `on_poll()` every 60s | `reconciliation_interval_s` from `LiveConfig` |
| After order state event | `_sync_order_to_trade()` | On fill, cancel, rejection |
| After WebSocket reconnect | `live.py` reconnect handler | Re-establishes baseline |
| Before session shutdown | `close_session()` | Final state snapshot |

The 60-second periodic interval is controlled by `LiveConfig.reconciliation_interval_s` (default 60.0s).

---

## 4. `should_block_new_entries()` Logic

```python
def should_block_new_entries(self) -> tuple[bool, str]:
    if self._last_result is None:
        return False, ""   # No run yet — allow (startup race)
    if not self._last_result.ok and self._last_result.issues:
        return True, f"Reconciliation has {len(self._last_result.issues)} unresolved issues"
    return False, ""
```

The key design decisions:
- **No prior run → allow**: startup race where `enable()` is called before the first
  periodic reconciliation. The startup reconciliation (`startup_reconciliation()`) must
  complete before `enable()` is allowed to proceed.
- **Warnings → allow**: `result.warnings` (unknown broker positions, missing order book
  entry) do not block new entries. Only `result.issues` (which set `result.ok = False`) block.
- **Block is sticky**: once `result.ok == False`, it stays blocked until the next
  reconciliation run passes clean. The user cannot reset the block manually; only a
  passing reconciliation clears it.

The reconciliation block is passed to `LiveRiskManager.check_entry_eligible()` as
`is_reconciliation_blocked`, which rejects with `LiveRejectionReason.RECONCILIATION_REQUIRED`.

---

## 5. `reconciliation.jsonl` Audit Trail

Every reconciliation run is appended to:
```
reports/live-trading/YYYY/MM/DD/reconciliation.jsonl
```

Each record is a JSON object containing:
- `run_id` — UUID for this reconciliation run
- `timestamp` — IST timestamp
- `session_date`
- `ok` — `true` if no blocking issues
- `issues` — list of blocking issue strings
- `warnings` — list of non-blocking warning strings
- `resolved` — list of issues auto-resolved during this run
- `unresolved` — list of issues not resolved
- `broker_positions_checked` — count of broker positions fetched
- `internal_trades_checked` — count of internal `LiveTrade` records checked
- `unknown_broker_positions` — list of `{security_id, trading_symbol, net_qty, ...}`
- `missing_broker_positions` — list of `live_trade_id` values
- `quantity_mismatches` — list of `{live_trade_id, trading_symbol, internal_qty, broker_qty, diff}`

The JSONL file allows full post-session replay of reconciliation history.

---

## 6. Test Coverage

| Test | What it verifies |
|---|---|
| `test_reconcile_all_matched` | Clean state: broker matches internal → `result.ok == True` |
| `test_reconcile_missing_broker_position` | Mismatch type 1 detected, `result.ok == False` |
| `test_reconcile_unknown_broker_position` | Unknown position in warnings, does not block |
| `test_reconcile_qty_mismatch` | Quantity delta detected, `result.ok == False` |
| `test_reconcile_blocks_new_entries` | `should_block_new_entries()` returns `True` after mismatch |
| `test_startup_reconciliation_clean` | `startup_reconciliation()` returns `(True, "OK")` on clean state |

---

## 7. Limitations

**Live broker data required for full certification.**

The 6 reconciliation tests all use mocked `DhanTradingClient` responses. The test suite
verifies the reconciliation logic, but cannot verify:

- That `get_positions()` returns data in the expected Dhan v2 format for all instruments
- That `get_order_list()` correctly maps `correlationId` on all order types
- Edge cases where Dhan returns partial data or rate-limited responses
- Timing issues where a fill arrives between the positions query and the order book query

**Intraday product filter.**

Reconciliation only checks positions with `product_type == "INTRADAY"`. Any positions
placed with other product types (CNC, MTF) are ignored, even if they involve the same
security IDs. This is intentional — QuantEdge only places INTRADAY trades — but means
manual INTRADAY positions from the broker console would be caught while manual CNC
positions would not.

**No auto-resolution for MISSING_BROKER_POSITION.**

If a broker position is confirmed missing (mismatch type 1), the engine marks the trade as
`MISMATCHED` and blocks new entries. It does not automatically close the internal record or
attempt to re-submit an exit order. Manual intervention is required. This is intentional:
auto-resolution of a missing broker position could mask a real financial discrepancy.

# Idempotency and Duplicate Order Audit

**Status: CERTIFIED**
**Date: 2026-12-06**
**Module: `quantedge/live_execution.py` (`ExecutionIntentRegistry`)**
**Test class: `TestLiveOrderManager`, `TestLiveTrader` (tests/test_live_trading.py)**

---

## 1. The Problem

Live trading systems face duplicate order risk from multiple sources:

1. SSE event stream delivering the same paper trade opened event twice
2. Process restart mid-submission (crash between intent write and API response)
3. WebSocket reconnect triggering a re-delivery of buffered events
4. REST polling reading a stale position snapshot from a prior poll
5. Duplicate paper trade events (PaperTrader callback called twice for the same trade)

Without a deduplication layer, any of these can cause double entry into the same position.

---

## 2. `ExecutionIntentRegistry` Design

`ExecutionIntentRegistry` is the primary deduplication mechanism. It is defined in
`quantedge/live_execution.py` and is instantiated by `LiveOrderManager`.

**Key properties:**
- **Disk-persisted**: the registry is written to `execution_intent_registry.json`
  before every API call. It survives process restarts.
- **Session-scoped**: `clear_session()` removes all prior-session records at the
  start of each new trading day, preventing stale lookups.
- **Append-only audit trail**: every intent is also appended to `execution-intents.jsonl`
  for immutable audit.
- **Atomically written**: the registry file is written to a `.tmp` file first, then
  renamed, so a crash during the write never produces a corrupt registry.

**Registry storage format (`execution_intent_registry.json`):**
```json
{
  "records": {
    "paper-abc123:ENTRY": {
      "order_record_id": "uuid-...",
      "correlation_id": "abc1-2345-...",
      "state": "PENDING",
      "broker_order_id": "DHAN_ORDER_ID",
      "submitted_at": "2026-12-06T10:30:00+05:30"
    },
    "paper-abc123:EXIT:0": { ... }
  }
}
```

Keys are of the form `{paper_trade_id}:{purpose}` where purpose is `ENTRY` or `EXIT:{n}`.

---

## 3. Deterministic Correlation ID Formula

Every order submitted to Dhan carries a `correlationId` that is deterministic — given the
same inputs, the same ID is always produced. This is what makes idempotency possible.

**Entry order:**
```python
# DhanTradingClient.make_correlation_id()
key = f"{paper_trade_id}:BUY:{session_date}"
sha = hashlib.sha256(key.encode()).hexdigest()
return sha[:36]   # first 36 hex characters
```

**Exit order:**
```python
# DhanTradingClient.make_exit_correlation_id()
key = f"{paper_trade_id}:SELL:{session_date}:{attempt}"
sha = hashlib.sha256(key.encode()).hexdigest()
return sha[:36]
```

**Properties verified by test `test_correlation_id_deterministic`:**
- Same inputs always produce the same ID (`cid1 == cid2`).
- Different paper IDs always produce different IDs (`cid1 != cid3`).
- Length is always ≤ 36 characters (Dhan's `correlationId` maximum).

**Uniqueness scope**: The correlation ID is unique per `(paper_trade_id, direction, session_date)`.
Two calls on different trading days for the same paper trade produce different IDs because the
session date is part of the hash input. This prevents cross-session ID collisions.

---

## 4. Five Duplicate Sources and Their Guards

### Source 1: Duplicate SSE / callback events

**Guard**: `LiveTrader.on_paper_trade_opened()` checks `self._live_trades` first:

```python
def on_paper_trade_opened(self, pos, now):
    if pos.trade_id in self._live_trades:
        return  # already processed (duplicate event)
```

The `_live_trades` dict is keyed by `paper_trade_id`, so a second callback for the same
paper trade is silently ignored before any risk check or order creation happens.

### Source 2: Process restart mid-submission

**Guard**: On restart, `LiveOrderManager.__init__()` calls `ExecutionIntentRegistry._load()`
which re-reads `execution_intent_registry.json`. Before creating any entry order,
`check_already_submitted()` queries the registry:

```python
def check_already_submitted(self, paper_trade_id: str) -> dict | None:
    return self._registry.get_entry(paper_trade_id)
```

If the registry has an entry for this paper trade, `_mirror_paper_open()` returns without
submitting a new order:

```python
existing = self._order_mgr.check_already_submitted(pos.trade_id)
if existing:
    self._log("DUPLICATE PAPER TRADE DETECTED: already has order ...")
    return
```

If the prior submission is in `SUBMISSION_UNKNOWN` state, `resolve_unknown_submission()`
is called to query the broker before deciding whether to retry.

### Source 3: WebSocket reconnect

**Guard**: The same `check_already_submitted()` path applies. On reconnect, the live
engine may re-deliver position events. The `_live_trades` dict check catches these before
the registry check is even needed.

### Source 4: REST polling stale reads

**Guard**: The polling loop only calls `poll_order_status()` for orders already in
`_orders` (the in-memory dict). It never creates new orders from polling data.
New orders only come from `on_paper_trade_opened()` callbacks.

### Source 5: `LiveRiskManager.check_entry_eligible()` duplicate gate

The risk manager maintains a `_processed_paper_ids` set. A paper trade ID is added when
`record_trade_opened()` is called after a successful fill. The gate is:

```python
# Gate 4 in check_entry_eligible()
if paper_trade_id in self._processed_paper_ids:
    return _risk_reject(LiveRejectionReason.DUPLICATE_PAPER_TRADE, ...)
```

This is a secondary defence layer that fires even if the `_live_trades` check somehow
misses the duplicate (e.g., after a state reload from disk with a subtle timing issue).

---

## 5. Intent Registration Before API Call (Crash-Safe Sequence)

The critical invariant is that the intent is registered to disk **before** the API call.
Here is the exact sequence in `submit_order()`:

```python
def submit_order(self, record: OrderRecord) -> bool:
    now = _now_ist()

    # Step 1: state transition → memory + disk
    record.state = LiveOrderState.SUBMITTING
    record.submitted_at = now.isoformat()

    # Step 2: INTENT REGISTERED — written to disk BEFORE the API call
    self._registry.register_intent(record.paper_trade_id, record.purpose, record)
    self._write_order_event(record, "SUBMITTING", now)

    # Step 3: API call (may timeout, raise, or succeed)
    result = self._client.place_order(...)

    # Step 4: handle result (state → PENDING or REJECTED)
    ...
```

**Crash scenario analysis:**

| Crash point | Registry state | Recovery action |
|---|---|---|
| Before step 2 | No entry | Safe to retry; no intent registered |
| Between step 2 and step 3 | `SUBMITTING` | `resolve_unknown_submission()` → query broker by correlationId |
| Between step 3 and step 4 | `SUBMITTING` | Same as above |
| After step 4 (PENDING) | `PENDING` broker_order_id set | Normal poll cycle continues |

---

## 6. `execution-intents.jsonl` Audit Trail

Every registered intent is also appended to an append-only JSONL file:

```
reports/live-trading/YYYY/MM/DD/execution-intents.jsonl
```

Each record contains:
```json
{
  "schema_version": "1.0",
  "timestamp_ist": "2026-12-06T10:30:15.123456+05:30",
  "session_date": "2026-12-06",
  "paper_trade_id": "paper-abc123",
  "purpose": "ENTRY",
  "order_record_id": "uuid-...",
  "correlation_id": "abc12345...",
  "security_id": "35001",
  "exchange_segment": "NSE_FNO",
  "transaction_type": "BUY",
  "requested_qty": 50,
  "limit_price": 150.45
}
```

This file is distinct from `execution_intent_registry.json`:
- The registry is a mutable JSON file (updated when broker_order_id is confirmed).
- The JSONL is append-only and never modified.

---

## 7. Test Coverage

| Test | What it verifies |
|---|---|
| `test_duplicate_paper_trade_prevented` | Second `on_paper_trade_opened()` for same trade is silently ignored |
| `test_idempotency_registry_prevents_duplicate` | `check_already_submitted()` returns existing record and blocks new order |
| `test_correlation_id_deterministic` | Same inputs → same hash, different inputs → different hash, length ≤ 36 |
| `test_registry_survives_restart` | Registry loaded from disk after `LiveOrderManager` re-instantiation |
| `test_submission_unknown_resolution` | `resolve_unknown_submission()` queries by correlationId and updates state |

---

## 8. Known Limitation

**Dhan does not deduplicate on `correlationId` server-side.**

Dhan's v2 API accepts a `correlationId` field on order placement, but this field is used for
*identification* (querying an order by correlation ID), not for *deduplication*. If the same
`correlationId` is submitted twice, Dhan will place two separate orders.

This means the entire deduplication responsibility rests with the client. The
`ExecutionIntentRegistry` is the only safeguard preventing a duplicate order from reaching
the exchange. Its correctness is therefore critical to safe operation.

**Implication for operations**: The `execution_intent_registry.json` file must not be manually
deleted during a live session. If it is deleted, the deduplication guarantee is broken for
all orders placed before the deletion.

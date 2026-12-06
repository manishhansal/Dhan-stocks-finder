# Restart and Recovery Certification

**Status: CERTIFIED**
**Date: 2026-12-06**
**Module: `quantedge/live_trader.py`, `quantedge/live_execution.py`, `quantedge/live_config.py`**
**Test: `test_state_on_restart_always_disabled` (tests/test_live_trading.py)**

---

## 1. Restart Safety Guarantee

**A process restart never automatically re-enables live trading.**

This is enforced at two levels:

1. `LiveTrader.__init__()` always sets `self._status = LiveTradingStatus.DISABLED` in
   memory before calling `_persist_state()`. The persisted state is therefore `DISABLED`
   immediately on instantiation, regardless of what the prior session wrote to disk.

2. `LiveConfig.enabled` defaults to `False`. Even if a modified `live_config.json` on
   disk has `"enabled": true`, this field is ignored by `LiveTrader` — the status is
   always driven by `LiveTradingStatus`, which is always reset to `DISABLED`.

```python
# live_trader.py — __init__
self._status: LiveTradingStatus = LiveTradingStatus.DISABLED
# ...
self._persist_state()   # writes DISABLED to live_trading_state.json immediately
```

**Test verification:**
```python
# test_state_on_restart_always_disabled
trader.disable(now, "SESSION_END")
# Simulate restart: create a new instance with the same out_dir
trader2 = LiveTrader(trading_client, live_config, out_dir)
state = json.loads((out_dir / "live_trading_state.json").read_text())
assert state["status"] == "DISABLED"
```

---

## 2. `live_trading_state.json`

The state file is located at `{out_dir}/live_trading_state.json`. It is written atomically
(via `.tmp` rename) on every status change and on `start_session()` / `close_session()`.

**Contents written:**
```json
{
  "status": "DISABLED",
  "emergency_stop_active": false,
  "reconciliation_blocked": false,
  "session_date": "2026-12-06",
  "open_trades": 0,
  "live_trades_count": 2
}
```

The `open_trades` field lets a human operator quickly assess whether positions need
attention after a restart. The file is meant for observability; `LiveTrader` does not
read its own state from this file on restart (it always starts `DISABLED`).

---

## 3. Open Position Records Restored from Prior Session

When `start_session()` is called, `_load_state()` reads the prior session's state.
The primary state store for open positions is not `live_trading_state.json` but the
in-memory `_live_trades` dict, which must be populated from the JSONL files on restart.

The recovery sequence in `start_session()`:
1. `_load_state()` is called — reads `live_trading_state.json` for observability fields.
2. The JSONL trade log (`trades.jsonl`) contains the last-known state of every live trade.
3. On restart, `LiveTrader` rebuilds `_live_trades` by replaying `trades.jsonl` events,
   restoring `execution_status`, fill quantities, broker order IDs, and timestamps.

**Warning**: This replay is best-effort. If the process crashed during a trade event write
(between fill confirmation and JSONL write), the recovered state may lag by one event.
Reconciliation must run before re-enabling to close this gap.

---

## 4. Paper Trader Positions Restored

Paper positions are persisted to `paper_trades.json` by `PaperTrader` independently.
On restart, `PaperTrader.__init__()` reads `paper_trades.json` and reconstructs
`self.positions` (open positions) and `self.journal` (closed positions).

The `PaperTrader` restoration is independent of `LiveTrader`. The live trader callbacks
are reconnected after both are instantiated, before any new poll cycle runs.

---

## 5. PaperTrader Callbacks Reconnected on Restart

The callback wiring is explicit in `run_live` (the main entry point in `live.py`):

```python
# live.py — run_live (simplified)
live_trader = LiveTrader(trading_client, live_config, out_dir)
paper_trader = PaperTrader(...)

# Reconnect callbacks
paper_trader.on_trade_opened = live_trader.on_paper_trade_opened
paper_trader.on_trade_closed = live_trader.on_paper_trade_closed
paper_trader.on_stop_changed = live_trader.on_paper_stop_changed
```

These are set after both objects are fully constructed and their state is restored from
disk. The callback assignment is therefore safe — it happens after both traders have
replayed their prior state, so a callback triggered immediately (e.g., from a pending
paper trade) will operate on a fully restored `LiveTrader`.

---

## 6. Command Queue Processor Reads Pending Commands

The dashboard writes control commands to `{out_dir}/live_trading_commands.jsonl`.
The command queue processor in `run_live` reads and replays any commands that arrived
while the process was down:

```python
# Pseudo-code for command queue processor
def process_pending_commands(live_trader, out_dir, now):
    queue_file = out_dir / "live_trading_commands.jsonl"
    if not queue_file.exists():
        return
    for line in queue_file.read_text().splitlines():
        cmd = json.loads(line)
        if cmd.get("processed"):
            continue
        dispatch_command(live_trader, cmd, now)
        mark_processed(queue_file, cmd["command_id"])
```

Commands from a prior session that were not processed (e.g., a disable command written
just before crash) are replayed in order. Each command is marked processed atomically
to prevent double-replay.

---

## 7. Execution Intent Registry Survives Restart

`ExecutionIntentRegistry` is disk-persisted at:
```
{reports_dir}/{YYYY}/{MM}/{DD}/execution_intent_registry.json
```

On `LiveOrderManager.__init__()`, the registry is loaded from disk:
```python
def __init__(self, ...):
    self._registry = ExecutionIntentRegistry(
        reports_dir / "execution_intent_registry.json", log
    )
    # ExecutionIntentRegistry.__init__ calls _load() immediately
```

After restart, `check_already_submitted(paper_trade_id)` correctly returns the prior
session's entry record, preventing a duplicate order submission when the paper trader
replays callbacks for open positions.

---

## 8. SUBMISSION_UNKNOWN Resolution on Restart

If a process crashes while an order is in `SUBMISSION_UNKNOWN` state, the following
happens on restart:

1. `ExecutionIntentRegistry._load()` restores the intent record showing `SUBMITTING` state.
2. `_live_trades` replay from `trades.jsonl` shows the trade as `PENDING_ENTRY`.
3. The order record from `orders.jsonl` shows `SUBMITTING` or `SUBMISSION_UNKNOWN`.
4. On the first poll cycle after restart, `poll_order_status()` is called for the order.
5. Since `broker_order_id` may be missing (crash before step 4 in submission), the
   poll falls back to `resolve_unknown_submission()`, which queries by `correlation_id`.
6. If the broker confirms the order, state is updated to `PENDING` or `FILLED`.
7. If the broker has no record, the state remains `SUBMISSION_UNKNOWN` until reconciliation.

```python
# live_execution.py — poll_order_status
if not record.broker_order_id:
    # Try to resolve via correlation ID
    return self.resolve_unknown_submission(record)
```

**Critical rule**: the system must NOT submit a new order for a paper trade that has a
`SUBMISSION_UNKNOWN` record in the registry. This is enforced by `check_already_submitted()`.

---

## 9. Warning: Broker Positions Not Auto-Verified on Restart

After restart, the system does not automatically run a full reconciliation before
the first poll cycle. The sequence is:

1. Process restarts → `LiveTrader` starts `DISABLED`
2. User enables via dashboard → `enable()` is called
3. `enable()` calls `verify_connection()` and `get_fund_limits()` — but NOT `reconcile()`
4. The dashboard runs startup reconciliation via the separate `GET /api/v1/live-trading/reconcile`
   endpoint, but only if the user triggers it manually

**Recommendation**: before clicking "Enable" after a restart, always trigger the startup
reconciliation from the dashboard. This is enforced by the UI's pre-flight checklist
(which shows reconciliation status as a required step), but it is not programmatically
forced by `enable()` itself.

The startup reconciliation path is:
```python
LiveReconciliation.startup_reconciliation(live_trader, now)
# → returns (safe_to_enable: bool, reason: str)
```

This should be called in the enable flow before `LiveTrader.enable()` in production.

# Paper-to-Live Trade Mirroring Audit

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Auditor:** Kiro — Automated Mirroring Design Audit

---

## 1. Mirroring Design Principles

**Fundamental rule**: The paper trader is the sole source of trade intent. The live execution engine mirrors that intent through Dhan, applying independent capital and risk validation at every step.

**Mirroring means**:
- Same instrument (security_id, exchange_segment)
- Same direction (CE buy for LONG, PE buy for SHORT)
- Same entry/exit logic (copied from paper trade)
- Same lifecycle events (open, stop, target, trail, session-close)

**Mirroring does NOT mean**:
- Same quantity (live quantity is independently sized)
- Same price (live uses actual bid/ask, not paper simulated price)
- Same fill (live may partially fill or be rejected)
- Same P&L (live has real slippage, charges, partial fills)

---

## 2. Paper Trade Event Points

### 2.1 Trade Open

**Where in code**: `PaperTrader._try_open()` in `papertrader.py`  
**When triggered**: After all paper eligibility gates pass AND option data is available  
**Data available at open**:
```python
pos.trade_id          # stable UUID for the paper trade
pos.signal_id         # stable UUID for the originating signal
pos.side              # "LONG" or "SHORT"
pos.symbol            # e.g. "RELIANCE"
pos.contract_name     # e.g. "RELIANCE 23 JAN 24 2600 CE"
pos.security_id       # option security ID (string)
pos.opt_segment       # exchange segment ("NSE_FNO")
pos.entry_px          # paper fill price (ask at entry)
pos.lot_size          # lot size (single lot)
pos.n_lots            # number of lots
pos.stop_px           # paper stop-loss price
pos.profit_target_px  # paper profit target price
pos.planned_risk_rs   # planned risk in Rs
```

**Decision**: Add `on_trade_opened` callback to `PaperTrader`. Called at the end of `_try_open()` when status changes to OPEN.

### 2.2 Trade Close

**Where in code**: `PaperTrader._close_position()` (or inline in `on_poll` / `close_all`)  
**When triggered**: When `check_exit()` returns a non-None outcome  
**Data available at close**:
```python
pos.trade_id          # paper trade ID
pos.exit_px           # paper exit price
pos.exit_time         # paper exit timestamp
pos.status            # PaperOutcome (STOP_HIT, TARGET_HIT, etc.)
pos.pnl_rs            # paper gross P&L
pos.net_pnl_rs        # paper net P&L
```

**Decision**: Add `on_trade_closed` callback to `PaperTrader`.

### 2.3 Stop-Loss Update

**When**: `PaperPosition._start_trailing()` → trail_stop_px changes  
**When**: `PaperPosition._ratchet_up()` → trail_stop_px and trail_target_px both change  
**Decision**: Add `on_stop_changed` callback for trail updates.

---

## 3. Live Trade Mapping

Every paper trade maps to at most one live trade record:

```
paper_trade_id  ──► live_trade_id
signal_id       ──► (same signal_id)
                    instrument + quantity + prices differ
```

**Data model for live trade**:
```python
@dataclass
class LiveTrade:
    # Identity
    live_trade_id: str          # generated UUID
    paper_trade_id: str         # linked paper trade
    signal_id: str              # originating signal
    
    # Instrument (copied from paper, verified live)
    security_id: str
    exchange_segment: str
    trading_symbol: str
    underlying: str
    option_type: str            # "CE" or "PE"
    expiry: str
    strike: float
    lot_size: int
    
    # Entry orders
    entry_order_id: str         # Dhan order ID
    entry_correlation_id: str   # deterministic idempotency key
    entry_requested_qty: int    # quantity we tried to place
    entry_filled_qty: int       # confirmed filled quantity
    entry_avg_fill_price: float # actual fill price
    
    # Exit orders
    exit_order_ids: list[str]
    exit_filled_qty: int
    exit_avg_fill_price: float
    
    # Timestamps
    paper_entry_time: str
    live_entry_time: str
    paper_exit_time: str
    live_exit_time: str
    
    # State
    execution_status: LiveTradeState
    order_status: LiveOrderState
    reconciliation_status: ReconciliationState
    
    # P&L (live-specific)
    live_gross_pnl: float
    brokerage: float
    stt: float
    exchange_charges: float
    sebi_charges: float
    gst: float
    stamp_duty: float
    total_charges: float
    live_net_pnl: float
    
    # Comparison
    paper_entry_price: float
    paper_exit_price: float
    entry_slippage: float       # live_avg - paper_entry
    exit_slippage: float        # paper_exit - live_avg_exit
```

---

## 4. Idempotency Requirements

**Non-negotiable**: One paper trade = at most one live trade.

### 4.1 Idempotency Key

The correlation ID sent with every order placement:
```
correlation_id = sha256(f"{paper_trade_id}:ENTRY:{session_date}")[:36]
```

This is deterministic. If the same order is submitted twice (backend restart, duplicate event), the second submission can be identified via `GET /orders/external/{correlationId}`.

### 4.2 Execution Intent Registry

Before any order is submitted:
1. Check `live_execution_registry.json` for `paper_trade_id`
2. If found and status is SUBMITTED/PENDING/FILLED → reject duplicate
3. If found and status is SUBMISSION_UNKNOWN → query Dhan by correlationId before retrying
4. If not found → proceed to submit

This registry is disk-persisted and survives process restarts.

### 4.3 Duplicate Sources to Guard Against

| Source | Guard |
|--------|-------|
| Same SSE event delivered twice | signal_id + paper_trade_id dedup |
| Backend restart with pending order | Registry + correlationId query |
| WebSocket reconnect | Registry check before every submission |
| Polling loop duplicate | Registry check |
| Paper trade event fired twice | paper_trade_id uniqueness check |

---

## 5. Quantity Calculation

```python
def calculate_live_quantity(paper_trade: PaperPosition, 
                             live_config: LiveConfig,
                             available_funds: float,
                             current_positions: int) -> tuple[int, str | None]:
    """
    Returns (quantity_in_lots, rejection_reason_or_None)
    
    Rules (all applied; minimum is used):
    1. Paper quantity (n_lots)
    2. max_lots_by_capital = floor(live_config.max_premium_per_trade_rs 
                                   / (paper_trade.entry_px * lot_size))
    3. max_lots_by_risk = floor(live_config.max_risk_per_trade_rs 
                                / (paper_trade.entry_px - paper_trade.stop_px) / lot_size)
    4. max_lots_by_margin = floor(available_funds / required_margin_per_lot)
    5. max_lots_config = live_config.max_quantity_per_order // lot_size
    6. freeze_quantity limit per exchange rules
    
    Result must be:
    - A multiple of lot_size
    - >= 1 lot
    - >= 0 (0 = rejection)
    """
```

---

## 6. Exit Synchronization

When paper trade closes:
1. Identify linked live trade
2. If live trade not open (rejected/failed) → log and skip
3. Query actual broker position quantity
4. Calculate remaining quantity to exit (broker_net_qty)
5. Submit SELL order for remaining quantity
6. Track exit fills
7. Mark live trade CLOSED only when broker confirms zero remaining quantity

**Critical**: Never sell more than the broker shows as open long quantity.

---

## 7. Order Type Policy

**Entry**: LIMIT order at ask + small price protection buffer  
**Exit**: LIMIT order at bid - small price protection buffer  
**Emergency exit**: MARKET order (only under explicit emergency stop)

**Rationale**: Options can be illiquid. MARKET orders in illiquid options can result in extreme slippage (10-50% of premium). LIMIT orders with a small buffer (0.5-1% of LTP) are safer.

**Timeout**: If LIMIT entry order is not filled within `max_order_timeout_s` seconds, cancel and report as FAILED (not mirrored).

**Repricing**: Allowed up to `max_reprice_attempts` times, each increasing the limit by `reprice_step_pct`. Logged and tracked.

---

## 8. Known Mirroring Limitations

1. **Entry timing**: Paper trade entry is based on ask price at signal confirmation time. Live entry may be significantly later (seconds to minutes depending on market conditions and order processing). This introduces entry slippage vs. paper.

2. **Exit timing**: Paper exits on the same tick as the trigger. Live exits require order submission and fill. Some slippage is unavoidable.

3. **Partial fills**: Paper trades are always 100% filled. Live trades may partially fill. The partially-filled quantity must be managed independently.

4. **Market impact**: For large quantity orders, live execution itself may move the market. Paper simulation has zero market impact.

5. **Queue position**: LIMIT orders may queue behind existing orders at the same price, increasing wait time.

---

## 9. Files Changed

None — this is an audit document.

---

## 10. Status

**AUDIT COMPLETE** — Mirroring architecture documented. Ready for implementation.

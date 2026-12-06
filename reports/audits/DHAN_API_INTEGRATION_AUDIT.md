# Dhan API Integration Audit

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Auditor:** Kiro — Automated API Audit  
**Sources inspected:** DhanHQ SDK v2.3.0 (GitHub), existing dhan_client.py, ws_feed.py

---

## 1. API Base

| Item | Value |
|------|-------|
| Base URL | `https://api.dhan.co/v2` |
| Auth headers | `access-token`, `client-id` |
| SDK Python class | `dhanhq.dhanhq` |
| SDK PyPI package | `dhanhq` |
| Market feed WS | `wss://api-feed.dhan.co?version=2&token=…&clientId=…&authType=2` |

---

## 2. Already Implemented in dhan_client.py

| API | Endpoint | Status |
|-----|---------|--------|
| Intraday candles | POST /charts/intraday | ✅ IMPLEMENTED |
| Live quote | POST /marketfeed/quote | ✅ IMPLEMENTED |
| Expiry list | POST /optionchain/expirylist | ✅ IMPLEMENTED |
| Option chain | POST /optionchain | ✅ IMPLEMENTED |
| WebSocket full feed | wss://api-feed.dhan.co (ws_feed.py) | ✅ IMPLEMENTED |

---

## 3. Required for Live Trading — Not Yet Implemented

### A. Funds & Margin

| API | Endpoint | Method | Purpose |
|-----|---------|--------|---------|
| Fund limits | `/fundlimit` | GET | Available balance, margin used, collateral |
| Margin calculator | `/margincalculator` | POST | Required margin for a proposed order |
| Multi-margin calculator | `/margincalculator/multi` | POST | Margin with hedge benefit calculation |

**Fund Limit Response Fields (documented):**
```json
{
  "availabelBalance": float,
  "sodLimit": float,
  "collateralAmount": float,
  "receiveableAmount": float,
  "utilizedAmount": float,
  "blockedPayoutAmount": float,
  "withdrawableBalance": float
}
```

### B. Order Management

| API | Endpoint | Method | Purpose |
|-----|---------|--------|---------|
| Place order | `/orders` | POST | Submit a new order |
| Place slice order | `/orders/slicing` | POST | Slice large orders |
| Modify order | `/orders/{order-id}` | PUT | Modify pending order |
| Cancel order | `/orders/{order-id}` | DELETE | Cancel pending order |
| Get order book | `/orders` | GET | Full today's order list |
| Get order by ID | `/orders/{order-id}` | GET | Single order status |
| Get by correlation ID | `/orders/external/{correlationId}` | GET | Idempotency check |

**Place Order Payload:**
```json
{
  "dhanClientId": "CLIENT_ID",
  "correlationId": "DETERMINISTIC_ID",
  "transactionType": "BUY",
  "exchangeSegment": "NSE_FNO",
  "productType": "INTRADAY",
  "orderType": "LIMIT",
  "validity": "DAY",
  "securityId": "35001",
  "quantity": 50,
  "disclosedQuantity": 0,
  "price": 150.00,
  "afterMarketOrder": false,
  "triggerPrice": 0
}
```

**Order Status Values (documented in SDK):**
- TRANSIT, PENDING, PARTIAL, TRADED, REJECTED, CANCELLED, EXPIRED

### C. Trade Book

| API | Endpoint | Method | Purpose |
|-----|---------|--------|---------|
| Today's trade book | `/trades` | GET | All executed trades today |
| Trades for order | `/trades/{order-id}` | GET | Fills for specific order |

### D. Positions

| API | Endpoint | Method | Purpose |
|-----|---------|--------|---------|
| Get positions | `/positions` | GET | All open intraday positions |
| Exit all positions | `/positions` | DELETE | Broker-side square-off all |
| Convert position | `/positions/convert` | POST | Intraday↔Delivery conversion |

**Position Response Fields:**
```json
{
  "dhanClientId": "...",
  "tradingSymbol": "...",
  "securityId": "...",
  "positionType": "LONG",
  "exchangeSegment": "NSE_FNO",
  "productType": "INTRADAY",
  "buyAvg": float,
  "sellAvg": float,
  "buyQty": int,
  "sellQty": int,
  "netQty": int,
  "realizedProfit": float,
  "unrealizedProfit": float,
  "rbiReferenceRate": float,
  "multiplier": int,
  "carryForwardBuyQty": int,
  "carryForwardSellQty": int,
  "carryForwardBuyValue": float,
  "carryForwardSellValue": float,
  "dayBuyQty": int,
  "daySellQty": int,
  "dayBuyValue": float,
  "daySellValue": float,
  "drvExpiryDate": "...",
  "drvOptionType": "CALL|PUT",
  "drvStrikePrice": float
}
```

### E. Trader Control

| API | Endpoint | Method | Purpose |
|-----|---------|--------|---------|
| Kill switch status | `/killswitch` | GET | Current kill switch state |
| Set kill switch | `/killswitch?killSwitchStatus=ACTIVATE` | POST | Activate/deactivate |
| Set P&L exit | `/pnlExit` | POST | Configure auto P&L exit |
| Get P&L exit | `/pnlExit` | GET | Current P&L exit config |
| Delete P&L exit | `/pnlExit` | DELETE | Disable P&L exit |

**Kill Switch**: When ACTIVATED, disables all trading for the current trading day. This is a **broker-level** control — distinct from QuantEdge's software emergency stop. Activating it prevents ALL orders from that account, including manual ones.

---

## 4. Order Update WebSocket

Dhan provides an order update stream separate from the market data feed:

```
wss://api-order-update.dhan.co?version=2&token={access_token}&clientId={client_id}&authType=2
```

This stream pushes real-time order status updates. The SDK has an `OrderUpdate` class for it. It provides low-latency order fill notifications without requiring polling.

**Integration strategy**: 
- Use order update WebSocket for fast fill notifications
- Periodically reconcile with REST order book (every 30s during market hours)
- REST is the source of truth for reconciliation; WebSocket is for speed

**Limitation**: If the WebSocket disconnects, some order events may be missed. Periodic REST reconciliation compensates.

---

## 5. Rate Limits

| API Category | Documented Limit |
|-------------|-----------------|
| Market quote | 1 request/second |
| Option chain | 1 unique request / 3 seconds |
| Historical data | ~5 requests/second |
| Order APIs | Not explicitly documented; conservative: 10/s |
| Funds/positions | Not explicitly documented; conservative: 2/s |

**Implementation**: Each API category gets its own rate limiter with configurable gap. Exponential backoff on 429 responses. Circuit breaker pattern for sustained failures.

---

## 6. Error Response Format

```json
{
  "status": "failure",
  "remarks": {
    "error_code": "...",
    "error_type": "...",
    "error_message": "..."
  },
  "data": ""
}
```

**Success format:**
```json
{
  "status": "success",
  "remarks": "",
  "data": {...}
}
```

**Error codes that require specific handling:**
- `DH-905`: Order rejected — insufficient funds
- `DH-906`: Order rejected — invalid quantity
- `DH-907`: Order rejected — market closed
- `DH-908`: Order rejected — invalid price
- `401 / 403`: Auth failure → `DhanAuthError`

---

## 7. Missing Sandbox

Dhan does **not** currently provide a paper trading sandbox API for order placement. All order-related API tests that submit actual orders require a live account with real funds.

**Mitigation**:
- Read-only APIs (funds, positions, order book) can be tested without orders
- Order placement code will be unit-tested with mocked responses
- Controlled live execution testing requires explicit user authorization

---

## 8. Integration Status

| API | Status |
|-----|--------|
| Fund limits | NOT_IMPLEMENTED |
| Margin calculator | NOT_IMPLEMENTED |
| Place order | NOT_IMPLEMENTED |
| Modify order | NOT_IMPLEMENTED |
| Cancel order | NOT_IMPLEMENTED |
| Order book | NOT_IMPLEMENTED |
| Order by ID | NOT_IMPLEMENTED |
| Order by correlation ID | NOT_IMPLEMENTED |
| Trade book | NOT_IMPLEMENTED |
| Trades for order | NOT_IMPLEMENTED |
| Positions | NOT_IMPLEMENTED |
| Kill switch | NOT_IMPLEMENTED |
| Order update WebSocket | NOT_IMPLEMENTED |

---

## 9. Files Changed

None — this is an audit document.

---

## 10. Outstanding Risks

1. Token expiry during open positions: No auto-renewal mechanism. Must document and monitor.
2. Order update WebSocket: Missed events possible on reconnect. REST reconciliation required.
3. No sandbox: Order placement can only be tested with mock or live credentials. Document this clearly.
4. Kill switch semantics: Activating the Dhan kill switch affects the entire account for the trading day — must be a last resort, not an automatic action.

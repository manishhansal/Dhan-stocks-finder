# Dhan API Test Matrix

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Base URL:** `https://api.dhan.co/v2`

## Existing (Pre-Live-Trading) APIs

| API | Method | Endpoint | Status | Test Coverage |
|-----|--------|----------|--------|--------------|
| Intraday candles | POST | /charts/intraday | VERIFIED | Unit tested in test_api_contract.py |
| Live market quote | POST | /marketfeed/quote | VERIFIED | Integration tested in test_live.py |
| Expiry list | POST | /optionchain/expirylist | VERIFIED | Integration tested |
| Option chain | POST | /optionchain | VERIFIED | Integration tested |
| WebSocket Full feed | WS | wss://api-feed.dhan.co | VERIFIED | test_ws_live.py |

## New Trading APIs — Implemented in dhan_trading_client.py

| API | Method | Endpoint | Auth | Status | Unit Test | Mock Test | Live Test |
|-----|--------|----------|------|--------|-----------|-----------|-----------|
| Fund limits | GET | /fundlimit | token+id | IMPLEMENTED | ✅ UNIT_TESTED | ✅ MOCK_TESTED | NOT_AUTHORIZED |
| Margin calculator | POST | /margincalculator | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Place order | POST | /orders | token+id | IMPLEMENTED | ✅ UNIT_TESTED | ✅ MOCK_TESTED | NOT_AUTHORIZED |
| Place slice order | POST | /orders/slicing | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Modify order | PUT | /orders/{id} | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Cancel order | DELETE | /orders/{id} | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get order book | GET | /orders | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get order by ID | GET | /orders/{id} | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get by correlation ID | GET | /orders/external/{id} | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get trade book | GET | /trades | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get trades for order | GET | /trades/{id} | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Get positions | GET | /positions | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Kill switch status | GET | /killswitch | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |
| Set kill switch | POST | /killswitch | token+id | IMPLEMENTED | NOT_TESTED | NOT_TESTED | NOT_AUTHORIZED |

## Status Definitions

| Status | Meaning |
|--------|---------|
| NOT_IMPLEMENTED | Code not written |
| IMPLEMENTED | Code written, not tested |
| UNIT_TESTED | Tests pass with mocked responses |
| MOCK_TESTED | Full request/response cycle tested with mocks |
| READ_ONLY_INTEGRATION_TESTED | Tested against live Dhan API (read-only) |
| CONTROLLED_EXECUTION_TESTED | Tested with real order submission (explicit authorization required) |
| VERIFIED | Confirmed correct behavior in production conditions |
| BLOCKED | Cannot test due to missing credentials, sandbox, or authorization |
| NOT_AUTHORIZED | Requires explicit user authorization for live order submission |

## Notes

1. **No Dhan sandbox**: Dhan does not provide a testing sandbox for order placement. All order submission tests require live credentials and real funds.

2. **Read-only tests**: Fund limits, positions, order book, and trade book can be tested with read-only Dhan credentials. Mark as READ_ONLY_INTEGRATION_TESTED after running against live API.

3. **Order placement**: Must be CONTROLLED_EXECUTION_TESTED only with explicit user authorization via confirmed small-quantity test orders. Never test automatically.

4. **Kill switch**: The Dhan kill switch affects the entire account for the trading day. Never activate in testing.

5. **Correlation ID**: The idempotency mechanism using GET /orders/external/{correlationId} is IMPLEMENTED and UNIT_TESTED but requires CONTROLLED_EXECUTION_TESTED to verify actual Dhan behavior.

## Test Execution Instructions

To run mock-tested unit tests (safe, no credentials needed):
```bash
python3 -m pytest tests/test_live_trading.py -v -k "DhanTradingClient"
```

To run read-only integration tests (requires .env with valid credentials):
```bash
# Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env first
# Then run only the read-only tests:
python3 -m pytest tests/ -v -k "read_only or fund_limits or positions" --live-integration
```

To run controlled execution tests (requires explicit authorization):
```bash
# NEVER run this without explicit authorization
# python3 -m pytest tests/ -v -k "controlled_execution" --live-execution-authorized
```

## Charge Calculation Validation

Transaction costs are estimated in-system using NSE F&O schedule (2025):

| Charge | Rate | Side | Note |
|--------|------|------|------|
| Brokerage | ₹20/lot flat | Both | Zero-brokerage model upper bound |
| STT | 0.0625% | Sell | Of sell-side turnover |
| Exchange charge | 0.0503% | Both | Of combined turnover |
| SEBI charge | 0.0001% | Both | Of combined turnover |
| GST | 18% | Both | On brokerage + exchange charge |
| Stamp duty | 0.003% | Buy | Of buy-side turnover only |

Confirmed charges available from Dhan /trades response after execution. UI shows `~` for estimates.

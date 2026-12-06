# Live Trading Architecture Audit

**Date:** 2026-12-06  
**Repository:** dhan-stocks-finder (QuantEdge)  
**Auditor:** Kiro — Automated Architecture Review  
**Purpose:** Pre-implementation gap analysis before introducing live broker execution

---

## 1. What Was Inspected

| File | Purpose |
|------|---------|
| `quantedge/live.py` | Live signal engine — market-quote polling, signal evaluation |
| `quantedge/papertrader.py` | Paper trading engine — virtual book, positions, entry/exit |
| `quantedge/config.py` | All tuneable parameters and risk thresholds |
| `quantedge/dhan_client.py` | Dhan HTTP client — read-only market data only |
| `quantedge/ws_feed.py` | WebSocket market feed for real-time quote streaming |
| `quantedge/states.py` | Complete state machine definitions (20+ enums) |
| `quantedge/reporter.py` | Centralized reporting service |
| `quantedge/dashboard.py` | HTTP server + REST API for React frontend |
| `quantedge/scorer.py` | TradeOpportunityScorer for signal quality |
| `quantedge/option_plan.py` | Option contract selection and trade planning |
| `quantedge/universe.py` | FnoStock universe definitions |
| `dashboard/src/App.tsx` | React app routing |
| `dashboard/src/types.ts` | TypeScript type definitions |
| `dashboard/src/components/NavBar.tsx` | Navigation component |
| `dashboard/src/pages/*.tsx` | All existing page components |
| `.env.example` | Environment variable template |
| `requirements.txt` | Python dependencies |
| `dashboard/package.json` | Frontend dependencies |
| `tests/*.py` | 793 existing tests (all pass) |
| `reports/schemas/*.json` | JSON schema definitions |
| `reports/paper-trades/**` | Existing paper trade JSONL files |

---

## 2. Current Architecture Summary

```
┌─────────────────────────────────────────────────────────┐
│                   QuantEdge Runtime                      │
│                                                         │
│  DhanFeed (WS) ──► LiveEngine ──► PaperTrader           │
│       │                │              │                  │
│  DhanClient (REST)     │              │                  │
│  (read-only)           │              │                  │
│                        ▼              ▼                  │
│                   live_state.json  paper_trades.json     │
│                                                         │
└─────────────────────────────────────────────────────────┘
              │                    │
              ▼                    ▼
         dashboard.py ◄──────── reports/
              │
              ▼
         React Frontend
```

### Key Observations

1. **DhanClient is strictly read-only**. The docstring explicitly states "no order endpoints are used". Only market data APIs are implemented: `/charts/intraday`, `/marketfeed/quote`, `/optionchain/expirylist`, `/optionchain`.

2. **LiveEngine generates signals**. It polls market quotes every 5 seconds (configurable), evaluates momentum/OI/volume gates on two consecutive polls, and maintains a dictionary of active `LiveSignal` objects.

3. **PaperTrader consumes signals** via `on_poll()`. When a qualifying signal appears with a valid option contract, PaperTrader opens a virtual position. When exit conditions are met, it closes the position and writes to `paper_journal.csv`.

4. **ConsumedSignalRegistry** deduplicates paper trades by `signal_id` — a stable UUID assigned at first signal confirmation. This registry is disk-persisted and restart-safe.

5. **WebSocket feed** (`ws_feed.py`) provides low-latency market data via `wss://api-feed.dhan.co`. It follows the Dhan v2 binary protocol. Fallback to REST polling is automatic.

6. **Reporting** is centralised in `reporter.py`. All events are written as append-only JSONL with atomic tmp→rename. Schema versioned.

7. **Dashboard** (`dashboard.py`) is a pure read-only HTTP server. No Dhan credentials are stored or used there. All API data comes from files (JSON, CSV, JSONL) written by the backend engine.

---

## 3. Missing Components for Live Broker Execution

### Critical Gaps

| Gap | Required Module | Risk Level |
|-----|----------------|------------|
| No order placement API | `dhan_trading_client.py` | CRITICAL |
| No live execution engine | `live_trader.py`, `live_execution.py` | CRITICAL |
| No live risk manager | `live_risk.py` | CRITICAL |
| No reconciliation | `live_reconciliation.py` | CRITICAL |
| No live state persistence | Live JSONL schema | HIGH |
| No paper→live event bridge | PaperTrader callback mechanism | HIGH |
| No live trading API endpoints | Dashboard extensions | HIGH |
| No live trading UI | LiveTrading React page | MEDIUM |
| No live order state machine | Live states enum | MEDIUM |
| No duplicate order guard | Idempotency registry | CRITICAL |

### PaperTrader Event Model

The PaperTrader does **not** currently emit events. All logic is pull-based (the caller polls `on_poll()` every few seconds). To detect paper trade openings and closings for mirroring, two approaches are viable:

1. **Event callbacks**: Add `on_trade_opened` and `on_trade_closed` callbacks to PaperTrader. Called when positions change state.
2. **Position snapshot diffing**: Compare position snapshots before/after each `on_poll()` call. No PaperTrader modification required.

**Decision**: Approach 1 (callbacks) is chosen. It is explicit, testable, and avoids any timing race between snapshot comparison and actual position state.

---

## 4. Existing Dhan Authentication

- Client ID and access token loaded from `DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN` env vars
- Stored in `DhanClient.s.headers` (requests.Session)
- 401/403 responses raise `DhanAuthError` — propagates up to scanner and causes trading halt
- Token refresh: **not implemented** — documented as a known limitation
- Token expiry: **not detected** — `DhanAuthError` is raised on 401 but no expiry timestamp check

**For live trading**: Token expiry during active positions must trigger DEGRADED state, not silent failure.

---

## 5. Existing Paper Trade Lifecycle

```
Signal CONFIRMED (streak >= 2 consecutive polls)
    ↓
PaperTrader._try_open() 
    - signal_id deduplication check
    - capital and risk gate
    - option quality gate (ABOVE_VWAP or SHORT_COVERING_BLAST)
    ↓
PaperPosition created (ACTIVE phase)
    ↓
per-poll: PaperPosition.check_exit()
    - STOP_HIT: ltp <= stop_px
    - TARGET_HIT: ltp >= profit_target_px AND signal weak
    - → TRAILING: ltp >= profit_target_px AND signal strong
    - TRAIL_STOP: ltp <= trail_stop_px (during trailing)
    - TRAIL_WEAK_EXIT: signal weakens during trailing
    - MARKET_CLOSE: now >= cfg.opt_hard_exit (15:15)
    ↓
PaperPosition.close() — writes paper_journal.csv row
```

**Key for mirroring**: Paper trade OPEN is detected in `_try_open()`. Paper trade CLOSE is detected in `on_poll()` / `close_all()`. Both are good insertion points for live mirroring callbacks.

---

## 6. Risk Management — Current State

Paper risk controls (all in `Config`):
- `paper_max_daily_loss_rs = 5000` — session daily loss limit
- `paper_max_loss_per_trade_rs = 1000` — per-trade risk budget
- `paper_max_positions = 3` — max concurrent positions
- `paper_max_aggregate_risk_rs = 0` — aggregate risk cap (disabled by default)
- `paper_pending_timeout_s = 90` — abandon pending entry after 90s

These are **paper-only** controls. Live trading needs a completely independent risk layer. Paper risk must not be loosened to accommodate live execution.

---

## 7. Persistence and Restart Recovery

Current paper trading:
- `paper_trades.json` — open positions snapshot (atomic write, restart-safe)
- `paper_journal.csv` — append-only trade history
- `consumed_signals.json` — signal dedup registry
- `paper_journal.csv` — closed trade records

For live trading, equivalent persistent stores are needed:
- `live_trades.json` — current live trade state snapshot
- `reports/live-trading/YYYY/MM/DD/orders.jsonl` — order event log
- `reports/live-trading/YYYY/MM/DD/trades.jsonl` — trade lifecycle log
- `reports/live-trading/YYYY/MM/DD/positions.jsonl` — position snapshots
- `reports/live-trading/YYYY/MM/DD/reconciliation.jsonl` — reconciliation events
- `reports/live-trading/YYYY/MM/DD/risk-events.jsonl` — risk gate events

---

## 8. Dashboard API Conventions

Current endpoints return JSON. The pattern is:
- Read state from files (JSON, CSV, JSONL) on each request
- No connection to Dhan API from the dashboard server
- SSE endpoint at `/events` for real-time push

For live trading API endpoints, the same pattern should be followed:
- Backend engine writes state to files
- Dashboard reads and serves those files
- **Exception**: Live trading control endpoints (enable, disable, emergency-stop) must trigger actual backend actions, not just file writes

The simplest implementation: a persistent live trading state file (`live_trading_state.json`) that the engine watches and updates. The dashboard reads this file for status and writes control commands to a command queue file that the engine processes.

**Better**: A proper command channel using an in-process shared state when the engine and dashboard run in the same process, or a simple file-based IPC when they run separately.

---

## 9. Test Coverage Assessment

| Module | Test File | Tests |
|--------|-----------|-------|
| live.py | test_live.py | Yes |
| papertrader.py | test_paper_trading.py | Yes |
| config.py | test_quantedge.py | Yes |
| dhan_client.py | test_api_contract.py | Yes |
| ws_feed.py | test_ws_live.py | Yes |
| reporter.py | test_phase5_reporting.py | Yes |
| scorer.py | test_phase3_opportunity_selection.py | Yes |
| **dhan_trading_client.py** | **NOT EXISTS** | **Missing** |
| **live_trader.py** | **NOT EXISTS** | **Missing** |
| **live_execution.py** | **NOT EXISTS** | **Missing** |
| **live_reconciliation.py** | **NOT EXISTS** | **Missing** |
| **live_risk.py** | **NOT EXISTS** | **Missing** |

---

## 10. Verdict

The existing codebase is a solid foundation. It has:
- ✅ Correct signal generation and confirmation logic
- ✅ Idempotent paper trade deduplication
- ✅ Atomic file writes for crash safety
- ✅ Full state machine definitions
- ✅ Restart recovery for paper positions
- ✅ Centralized reporting

What must be built from scratch:
- ❌ Dhan order management client
- ❌ Live execution engine and state machine
- ❌ Paper-to-live mirroring bridge
- ❌ Live risk manager
- ❌ Reconciliation engine
- ❌ Live trading dashboard and API

**Status: PHASE 1 COMPLETE — Implementation may proceed**

---

## 11. Files Changed

None — this is an audit document.

---

## 12. Known Limitations

- Dhan does not provide a sandbox/testnet environment for order placement testing
- Access token renewal must be managed externally (Dhan token TTL not documented in SDK)
- Live order update WebSocket (order status push) requires the Dhan Order Update stream, which is a separate product from the market data feed

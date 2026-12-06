# QuantEdge — Institutional-Grade Intraday Options Intelligence + Live Trading

> **Paper trading is the default. Live trading requires explicit enablement via the dashboard and is OFF after every restart.**

A fully autonomous intraday system that scans all 221 NSE F&O instruments using **Dhan APIs**, confirms high-quality signals every 5 seconds, and runs both a **paper trader** and a production-grade **live execution engine** that mirrors paper trades through Dhan — with full audit trail, broker reconciliation, and risk controls.

---

## ⚡ Quick Start

```bash
git clone https://github.com/manishhansal/Dhan-stocks-finder
cd Dhan-stocks-finder
pip install -r requirements.txt
pip install websockets>=12.0   # required for WS feeds

cp .env.example .env
# Edit .env:
#   DHAN_CLIENT_ID=your_client_id
#   DHAN_ACCESS_TOKEN=your_access_token

# Start the dashboard (auto-loads .env, localhost only)
python3 -m quantedge.dashboard
open http://127.0.0.1:8080

# Run the live engine (paper + live trading)
python3 -m quantedge --auto
```

> To rebuild the React UI after source changes: `cd dashboard && npm install && npm run build`

---

## 📋 System at a Glance

| Feature | Detail |
|---|---|
| **Instruments** | NIFTY, BANKNIFTY, SENSEX + 218 NSE F&O stocks (221 total) |
| **Strategy** | Intraday CE/PE buying only — LONG → buy CE, SHORT → buy PE |
| **Market data** | Dhan WebSocket v2 (binary) + Order Update WS → REST fallback |
| **Signal engine** | 7 engines, regime-adaptive, confirmed on 2 consecutive polls |
| **Regime classifier** | 4-state (backtest) + 10-state DetailedRegimeState (live) |
| **State machines** | 39 named enums in `states.py` (all implicit machines formalised) |
| **Opportunity types** | 10 classified setups per direction (sweep, VWAP reclaim, etc.) |
| **CE/PE logic** | Independent directional factors per OI state (not symmetric) |
| **Paper trader** | Scorer-ranked entry, portfolio-aware, restart-safe |
| **Paper capital** | ₹75,000 starting, ₹1,000 risk/trade, ₹5,000 daily loss limit |
| **Live trader** | Paper-to-live mirroring, independent risk controls, broker reconciliation |
| **Live defaults** | ₹75,000 capital · ₹20,000 max premium/trade · ₹1,000 risk/trade · ₹5,000 daily limit · 3 max positions |
| **Dashboard** | React/TypeScript trading terminal at `127.0.0.1:8080` |
| **Tests** | **854 backend + 58 frontend** pass (zero regressions) |
| **Mode** | Paper trading ON by default · Live trading requires explicit enable |

---

## 🏗 Architecture

```
Market Data (Dhan WS/REST)        Order Updates (Dhan Order Update WS)
        ↓                                          ↓
  LiveEngine (live.py)                    OrderUpdateFeed
  ← 5m candle context (signals.py)       (live_order_update.py)
  ← 7 engines, regime-adaptive                     ↓
  ← DetailedRegimeState (10 states)       LiveTrader ← (order fill events)
  ← OpportunityType (10 types)
        ↓
  TradeOpportunityScorer ← 5-dimension quality scoring
  (scorer.py)
        ↓
  PaperTrader (papertrader.py)         ← portfolio-aware, 15+ entry gates
  │  on_trade_opened callback ─────────────────────────────┐
  │  on_trade_closed callback ─────────────────────────────┐
  ↓                                                        ↓
  Reporter (reporter.py)              LiveTrader (live_trader.py)
  → reports/ (JSONL+CSV+Markdown)       ↓ eligibility check (12+ gates)
                                     LiveRiskManager (live_risk.py)
                                        ↓ quantity sizing
                                     LiveOrderManager (live_execution.py)
                                        ↓ idempotent order placement
                                     DhanTradingClient (dhan_trading_client.py)
                                        ↓ Dhan v2 REST API
                                     Dhan Broker
                                        ↓
                                     LiveReconciliation (live_reconciliation.py)
                                        ↓ broker ↔ internal state sync

  Dashboard (dashboard.py)
  ← loads .env automatically (DHAN_* credentials available without engine)
  ← 21 live-trading API endpoints (GET + POST)
  ← SSE pushes live/paper/overview events on file change
        ↓
  React UI (dashboard/dist/)
  ← Paper Trading page
  ← LIVE TRADING page (7 tabs, real-time, CSV export, settings)
  ← Live toggle: ENABLED immediately on broker connect (Dhan balance shown)
```

---

## 📁 Directory Layout

```
├── quantedge/
│   ├── config.py               Paper trading thresholds (single source of truth)
│   ├── live_config.py          Live trading configuration (fully independent of config.py)
│   ├── live.py                 Main loop: run_live() — engine + paper + live trader
│   ├── live_trader.py          LiveTrader: paper-to-live mirror, command queue processor
│   ├── live_execution.py       OrderRecord, ExecutionIntentRegistry, LiveOrderManager
│   ├── live_risk.py            LiveRiskManager: 12+ pre-entry risk gates
│   ├── live_reconciliation.py  Broker reconciliation: positions, orders, trade book
│   ├── live_order_update.py    Dhan Order Update WebSocket (real-time fills)
│   ├── dhan_trading_client.py  Dhan v2 trading API: orders, funds, positions, kill switch
│   ├── signals.py              7-engine scorer + DetailedRegime + OpportunityType
│   ├── scorer.py               TradeOpportunityScorer (5 dimensions, EV model)
│   ├── papertrader.py          Paper trader — crash-safe, scorer-ranked, callbacks
│   ├── reporter.py             Central reporting (atomic JSONL, idempotent)
│   ├── dashboard.py            HTTP server: 21+ live-trading endpoints + SSE
│   ├── backtest.py             Walk-forward backtester + rolling windows
│   ├── option_plan.py          Option contract selection + quality filters
│   ├── states.py               All state machines (39 enums, all transitions documented)
│   └── ws_feed.py              Dhan market data WebSocket (binary, v2)
│
├── reports/
│   ├── signals/YYYY/MM/DD/signals.jsonl
│   ├── paper-trades/YYYY/MM/DD/{trades,entry-decisions,risk-events}.jsonl
│   ├── live-trading/YYYY/MM/DD/
│   │   ├── account-snapshots.jsonl   broker balance every ~60s
│   │   ├── execution-intents.jsonl   every order intent before submission
│   │   ├── orders.jsonl              order state machine events
│   │   ├── trades.jsonl              live trade lifecycle events
│   │   ├── positions.jsonl           open position snapshots
│   │   ├── reconciliation.jsonl      reconciliation runs
│   │   ├── risk-events.jsonl         risk gate rejections
│   │   ├── api-errors.jsonl          Dhan API errors
│   │   ├── session-summary.json      end-of-session summary
│   │   └── session-summary.md        human-readable session report
│   ├── daily/YYYY/MM/DD/{daily-report.json,daily-report.md}
│   ├── audits/                       architecture + risk + API + mirroring audits
│   └── schemas/                      JSON schema v3.0 definitions
│
├── dashboard/
│   ├── src/
│   │   ├── pages/LiveTrading.tsx     Live Trading page (7 tabs, all real data)
│   │   ├── pages/PaperTrading.tsx    Paper Trading page
│   │   ├── components/StatusBar.tsx  Status bar (⚙ Engine offline when stale)
│   │   ├── components/NavBar.tsx     Navigation (8 pages)
│   │   ├── test/LiveTrading.test.tsx 58 component tests
│   │   └── ...
│   └── dist/                         production build
│
├── tests/
│   ├── test_live_trading.py  61 live trading tests (10 test classes)
│   └── ...                   26 other test files (793 existing tests)
└── .env                      credentials (never committed — auto-loaded by dashboard)
```

---

## ⚡ Live Trading System

### Overview

The live trading subsystem mirrors paper trades through the Dhan v2 broker API. It is a **completely separate execution layer** — it never generates its own signals, never independently selects instruments, and never bypasses paper trader approval.

**Core principle:** The paper trader is the sole source of trade intent. The live execution engine mirrors that intent through Dhan, applying independent capital and risk validation at every step.

### How the Toggle Works

```
User clicks Enable
    ↓
Dashboard POST /enable
    ├─ loads DHAN_CLIENT_ID + DHAN_ACCESS_TOKEN from .env
    ├─ calls DhanTradingClient.verify_connection()
    ├─ calls get_fund_limits() → real broker balance fetched immediately
    ├─ if broker OK: writes status:'ENABLED' + funds data to live_trading_state.json
    └─ returns {status:'ENABLED', funds:{available_balance:...}, broker_connected:true}

React toggle → GREEN ('● LIVE') immediately after broker connects
Broker balance card → shows real balance (e.g. ₹6,972.90) within ~1 second
Header → shows '⚙ Engine Offline' chip (amber, non-intrusive)
           when engine is not running

User starts engine:  python3 -m quantedge --auto
    ↓
engine reads live_trading_commands.jsonl → processes ENABLE command
    ├─ runs full startup reconciliation (broker positions vs internal records)
    ├─ registers paper trader callbacks (on_trade_opened, on_trade_closed)
    └─ starts Order Update WebSocket for real-time fill notifications
Header → '⚙ Engine Running' (green)
```

### Status Display Logic

| Status | Toggle | Color | Clickable | Meaning |
|--------|--------|-------|-----------|---------|
| `DISABLED` | OFF | Grey | Yes (→ enable) | Not connected |
| `STARTING` | ON | Amber spinner | Yes (→ cancel) | Broker connecting |
| `ENABLED` | ON | Green | Yes (→ disable) | Broker connected |
| `DEGRADED` | ON | Amber | Yes (→ disable) | Non-critical failure |
| `STOPPING` | OFF | Amber spinner | No | Shutting down |
| `EMERGENCY_STOP` | OFF | Red | No | All entries blocked |
| `RECONCILIATION_REQUIRED` | OFF | Amber | No | Mismatch detected |

### Enabling Live Trading (Step by Step)

1. Add credentials to `.env`:
   ```
   DHAN_CLIENT_ID=your_client_id
   DHAN_ACCESS_TOKEN=your_access_token
   ```

2. Start the dashboard (`.env` is loaded automatically):
   ```bash
   python3 -m quantedge.dashboard
   ```

3. Open `http://127.0.0.1:8080` → navigate to **⚡ Live Trading**

4. Configure risk limits in the **Settings** tab (or leave defaults which match paper trading):

   | Setting | Default | Matches Paper |
   |---------|---------|---------------|
   | Max live capital | ₹75,000 | paper starting capital |
   | Max premium / trade | ₹20,000 | index_position_budget_rs |
   | Max risk / trade | ₹1,000 | paper_max_loss_per_trade_rs |
   | Max daily loss | ₹5,000 | paper_max_daily_loss_rs |
   | Max concurrent positions | 3 | paper_max_positions |

5. Click the toggle → confirm dialog → acknowledge real money → toggle turns **green**, broker balance appears

6. Optionally start the full live engine for actual order placement:
   ```bash
   python3 -m quantedge --auto
   ```

> **Note:** The toggle and balance display work without the engine. The engine is required for actual live order placement (paper-to-live mirroring).

### Safety Rules

| Rule | Enforcement |
|---|---|
| Live trading OFF by default | `enabled=False` in LiveConfig; always DISABLED after restart |
| Explicit confirmation required | POST `/enable` requires `confirmed:true` + `acknowledged_real_money:true` |
| One paper trade → one live trade | `ExecutionIntentRegistry` persisted to disk |
| No blind order retry | SUBMISSION_UNKNOWN → query by `correlationId` before retry |
| Never mark OPEN without broker fill | State only advances on `TRADED` broker status |
| Existing positions managed after OFF | Disable only blocks new entries; exits continue |
| Emergency stop ≠ square-off | Warning: "does NOT guarantee order execution or position closure" |
| No token exposure | access-token in HTTP headers only; never in logs, state, or JSONL |

### Live Risk Controls (LiveConfig defaults match paper trading)

| Parameter | Default | Description |
|---|---|---|
| `max_live_capital_rs` | ₹75,000 | Maximum capital allocated to live trading |
| `max_premium_per_trade_rs` | ₹20,000 | Max option premium per single trade |
| `max_risk_per_trade_rs` | ₹1,000 | Max planned loss per trade (stop × qty) |
| `max_daily_loss_rs` | ₹5,000 | Daily loss limit — blocks new entries when reached |
| `max_aggregate_risk_rs` | ₹5,000 | Total open-position risk cap |
| `max_concurrent_positions` | 3 | Max simultaneous open live positions |
| `max_trades_per_day` | 10 | Max new live entries per session |
| `max_spread_pct` | 3.0% | Reject entry if bid/ask spread exceeds this |
| `max_quote_age_s` | 30s | Reject entry if option quote is stale |
| `max_order_timeout_s` | 90s | Cancel unfilled entry order after this many seconds |
| `last_entry_time` | 14:30 | No new live entries after this IST time |
| `square_off_time` | 15:15 | Begin session-end exit submissions |

---

## 🖥 Dashboard

### Starting

```bash
python3 -m quantedge.dashboard          # port 8080 (auto-loads .env)
python3 -m quantedge.dashboard --port 9090
```

> The dashboard loads `.env` automatically at startup so Dhan credentials are available for the live trading toggle without needing the engine to be running.

### Pages

| Page | Description |
|---|---|
| **Overview** | P&L, open positions, daily limit gauge, signal dedup stats |
| **Signals** | Live LONG / SHORT / INDEX signals with regime, opportunity type, scorer verdict |
| **Paper Trade** | Open positions (phase, trailing info), closed trades |
| **⚡ Live Trading** | Master toggle, account summary, 7 tabs, settings, reconciliation |
| **Risk** | Daily loss gauge, risk config, reconciliation alerts |
| **Feed Health** | WS/REST mode, universe coverage (only when engine is running today) |
| **Reports** | Daily reports, rejection analytics |
| **Backtesting** | Run catalog with INDICATIVE_ONLY warnings |
| **Settings** | Active configuration (read-only) |

### Status Bar

The status bar at the top shows real-time engine health:

| Indicator | Meaning |
|---|---|
| `● MARKET OPEN` / `CLOSED` | Current market session state (IST) |
| `⚡ WS Xs` / `🔄 REST` | Market data feed mode and age |
| `📡 SSE` / `⏱ poll` | Dashboard update mode |
| `221/221 instruments` | Universe coverage (only shown when engine is running today) |
| `⚙ Engine offline` | Engine is not running or data is from a previous session |

> Coverage counters (usable/universe_size) are suppressed when the state file is from a previous session date, preventing stale numbers like `3/?` from persisting across restarts.

### Live Trading Page (7 Tabs)

| Tab | Content |
|---|---|
| **Open Positions** | Real-time open live positions, entry price, LTP, SL, target, unrealized P&L, entry slippage vs paper, CSV export |
| **Closed** | Closed trades, actual fills, STT/brokerage/GST/exchange charges (~estimated), net P&L, CSV export |
| **Orders** | Full order event history from `orders.jsonl`, CSV export |
| **vs Paper** | Paper vs live price comparison, slippage analytics, profit factor |
| **Risk** | Daily loss limit progress bar, position/capital limits, active alerts |
| **Settings** | Configure all live risk limits from the dashboard (server-side validated) |
| **Reconciliation** | Last reconciliation result, issues, unknown broker positions, "Reconcile Now" button |

### Live Trading API Endpoints

```
GET  /api/v1/live-trading/status          → status, emergency_stop, session date
GET  /api/v1/live-trading/account         → broker balance, refreshed_at
GET  /api/v1/live-trading/funds           → balance, utilized, deployed capital
GET  /api/v1/live-trading/summary         → full state snapshot
GET  /api/v1/live-trading/open-positions  → open positions (?date= filter)
GET  /api/v1/live-trading/closed-positions→ closed trades (?date= filter)
GET  /api/v1/live-trading/orders          → order event log (?date= filter)
GET  /api/v1/live-trading/trades          → trade lifecycle events
GET  /api/v1/live-trading/history         → all trades across sessions
GET  /api/v1/live-trading/reconciliation  → reconciliation history
GET  /api/v1/live-trading/risk            → risk summary and alerts
GET  /api/v1/live-trading/analytics       → Section 15 performance metrics
GET  /api/v1/live-trading/comparison      → paper vs live with analytics
GET  /api/v1/live-trading/config          → current live config (with defaults)
GET  /api/v1/live-trading/engine-status   → engine running detection

POST /api/v1/live-trading/enable          → requires confirmed:true + acknowledged_real_money:true
                                             fetches real Dhan balance immediately
POST /api/v1/live-trading/disable         → blocks new entries; keeps positions monitored
POST /api/v1/live-trading/emergency-stop  → requires confirmed:true (typing CONFIRM in UI)
POST /api/v1/live-trading/square-off      → submit exits for all open positions
POST /api/v1/live-trading/reconcile       → trigger manual reconciliation
POST /api/v1/live-trading/refresh-account → fetch real Dhan balance immediately
POST /api/v1/live-trading/config          → update live risk configuration (server-side validated)
```

### Real-Time Updates

Server-Sent Events at `/api/events` with three event types:
- `overview` — signal/feed state changes
- `paper` — paper trading state changes
- `live` — live trading state changes (status, P&L, open positions count, funds)

---

## 🔭 Signal Engines

| # | Engine | What it measures |
|---|---|---|
| 1 | **Trend** | ZLEMA(34) slope + price position (Zero-Lag EMA) |
| 2 | **Momentum** | ROC6 + ROC3 + RSI(7) + acceleration |
| 3 | **Liquidity** | Stop-hunt sweeps (±85) + 20-bar structure breaks (±25) |
| 4 | **Structure** | Opening range, day high/low, prior-day close |
| 5 | **Volume** | RVOL × candle pressure |
| 6 | **OI** | Price × OI z-scored (buildup/covering/unwinding) |
| 7 | **VWAP** | Session VWAP distance + slope |

**Regime detection** (COMPRESSION / EXPANSION / TREND / RANGE) adjusts weights. COMPRESSION gates all signals. For live display, the **DetailedRegimeState** (10-state) provides finer classification.

Hard gates per signal (stock thresholds):

| Gate | Threshold |
|---|---|
| Composite score | ≥ 55.0 (index: ≥ 45.0) |
| VWAP side | Price on correct side |
| ROC 6-bar | ≥ 0.80 ATR (index: 0.55) |
| RVOL cumulative | ≥ 1.2 |
| Efficiency ratio | ≥ 0.35 (index: 0.22) |
| OI score | ≥ 10.0 (index: 5.0) |
| Engine alignment | ≥ 4/7 (index: 3/7) |
| UT Bot ATR stop | Correct side (bull/bear) |
| 15m trend | Aligned (or not yet available) |
| Confirmation | 2 consecutive polls |

---

## 🎯 TradeOpportunityScorer

Every ranked candidate is scored before paper-trade entry:

```
opportunity_score = 0.25 × directional_confidence
                  + 0.20 × market_confirmation
                  + 0.25 × option_quality
                  + 0.15 × execution_quality_score
                  + 0.15 × entry_timing
```

Weights are **initial research values** — not validated. All EV estimates are **UNCALIBRATED**.

Verdicts: `EXECUTABLE` (≥60, fresh quote) · `PROVISIONAL` · `DATA_DEGRADED` (stale quote, excluded) · `UNCALIBRATED`

---

## ⚙️ Risk Configuration

### Paper Trading (quantedge/config.py)

| Parameter | Default | Description |
|---|---|---|
| `paper_max_loss_per_trade_rs` | **₹1,000** | Maximum gross planned risk per trade |
| `paper_max_daily_loss_rs` | **₹5,000** | Daily net loss limit — kills all new entries |
| `index_position_budget_rs` | **₹20,000** | Premium budget per index trade |
| `paper_max_positions` | **3** | Maximum concurrent open positions |
| `paper_max_per_underlying` | **1** | Prevent double-stacking same stock/index |
| `paper_max_quote_age_s` | **30s** | Stale quote threshold — older quotes reject entry |
| `paper_require_opt_quality` | **True** | Require `ABOVE_VWAP` or `SC_BLAST` |
| `paper_use_signal_t1_target` | **True** | Use opt["t1"] as profit target |

### Live Trading (quantedge/live_config.py)

All live risk parameters are **completely independent** of paper risk parameters. See the Live Risk Controls table above. Configure via the Settings tab in the dashboard or by editing `out/live_config.json`.

---

## 📈 Paper Trader States

| Phase | Description |
|---|---|
| `ACTIVE` | Normal trade: stop (≤₹1,000 gross risk) + target |
| `TRAILING` | Target hit with strong signal: stop locked, ₹300/step ratchet trail |

Exit reasons: `STOP_HIT`, `TARGET_HIT`, `TRAIL_STOP`, `TRAIL_WEAK_EXIT`, `MARKET_CLOSE`

---

## 🛡 Trading Integrity

### Signal Deduplication (Paper)
One signal lifecycle → at most one paper trade. Persisted atomically to `out/consumed_signals.json`.

### Order Idempotency (Live)
One paper trade → at most one live trade. `ExecutionIntentRegistry` persisted to disk. Key = `sha256(paper_trade_id:ENTRY:session_date)[:36]`. Checked before every order submission. SUBMISSION_UNKNOWN state triggers correlationId query before any retry.

### Restart Recovery
- **Paper**: open positions restored from `paper_trades.json`
- **Live**: live trade states restored from `live_trading_state.json`; live trading always DISABLED regardless of persisted status; reconciliation runs before re-enabling

### Broker Reconciliation
`LiveReconciliation.reconcile()` compares internal ledger against Dhan order book, trade book, and positions. Runs on startup, before each entry, and every 60 seconds. Detects unknown positions, quantity mismatches, missing orders.

---

## 🔬 Backtesting

> ⚠️ **Data limitation**: Futures-based simulation with estimated option costs. All results labelled **`INDICATIVE_ONLY`**.

**Latest run (42 sessions, Oct–Dec 2026):**

| Segment | OOS Trades | Win Rate | Net R/trade | Total R |
|---|---|---|---|---|
| All (stocks + index) | 1,050 | 43% | −0.030R | −31.9R |
| **Index only ★** | **32** | **66%** | **+0.207R** | **+6.6R** |
| Stocks only | 1,018 | 42% | −0.038R | −38.5R |

**Recommendation**: run with `stock_signals = False` until stock signals show positive OOS expectancy over ≥ 100 sessions.

---

## 📅 Daily Routine

```bash
# Automated (starts 09:00, runs until 15:15)
python3 -m quantedge --auto

# Manual (two terminals)
python3 -m quantedge --live       # scanner + paper trader + live trader
python3 -m quantedge.dashboard    # dashboard (auto-loads .env)
```

---

## 🧪 Tests

```bash
# Full backend suite
python3 -m pytest tests/ -q

# Live trading tests only
python3 -m pytest tests/test_live_trading.py -v

# Frontend component tests
cd dashboard && npm test

# API contract tests (requires dashboard on :8080)
python3 -m pytest tests/test_api_contract.py -v
```

**854 backend pass, 1 skipped** · **58 frontend pass** · zero regressions

### Backend Test Files

| File | What it covers |
|---|---|
| `test_live_trading.py` | 61 tests: DhanTradingClient, LiveConfig, LiveRiskManager, LiveOrderManager, LiveTrader, PaperTrader callbacks, state enums, reconciliation, persistence |
| `test_phase1_fixes.py` | Stale quote rejection, max_positions wiring, cache fingerprint, cooldowns |
| `test_phase2_signal_intelligence.py` | 10-state regime, 10 opportunity types, CE/PE directional factors |
| `test_phase3_opportunity_selection.py` | Scorer dimensions, EV model, portfolio gates, mood score |
| `test_phase4_backtesting.py` | Sharpe, Sortino, drawdown, rolling walk-forward |
| `test_phase5_reporting.py` | Signal events, trade events, rejection analytics, idempotency |
| `test_phase6_production_hardening.py` | Restart recovery, feed failure, kill-switch |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Dedup registry, session guard, crash recovery |
| `test_api_contract.py` | 131 live API contract tests (25+ endpoints) |
| `test_ws_live.py` | WebSocket feed: binary protocol, reconnect, fallback |
| *(12 more files)* | Indices, gates, blockers, schema validation, ... |

### Frontend Tests (dashboard/src/test/LiveTrading.test.tsx)

58 component tests across 14 suites covering: ON/OFF switch, enable/disable dialogs, emergency stop (requires typing CONFIRM), account summary cards, open/closed position tables, date filters, API failure states, disconnected states, empty states, navigation, comparison analytics, risk tab, settings tab.

---

## 🔑 Key Files

| File | Purpose |
|---|---|
| `quantedge/config.py` | Paper trading thresholds — single source of truth |
| `quantedge/live_config.py` | Live trading configuration — independent, `enabled=False` by default |
| `quantedge/live.py` | Main loop: engine + paper trader + live trader + command queue |
| `quantedge/live_trader.py` | Paper-to-live mirror, command queue processor, JSONL audit |
| `quantedge/live_execution.py` | Order state machine, idempotency registry, partial fill tracking |
| `quantedge/live_risk.py` | 12+ pre-entry risk gates, quantity sizing, risk event logging |
| `quantedge/live_reconciliation.py` | Broker reconciliation: positions, orders, trade book |
| `quantedge/live_order_update.py` | Dhan Order Update WebSocket (real-time fills, REST fallback) |
| `quantedge/dhan_trading_client.py` | Dhan v2 API: orders, funds, margin, positions, kill switch |
| `quantedge/signals.py` | 7-engine scorer + DetailedRegime + OpportunityType + CE/PE factors |
| `quantedge/scorer.py` | TradeOpportunityScorer — 5 dimensions, EV model, verdicts |
| `quantedge/papertrader.py` | Paper trader — crash-safe, scorer-ranked, live trade callbacks |
| `quantedge/reporter.py` | Central reporting (atomic JSONL, idempotent, file-locked) |
| `quantedge/dashboard.py` | HTTP server: 21+ live-trading endpoints + SSE, auto-loads .env |
| `quantedge/states.py` | All state machines (39 enums, all transitions documented) |
| `dashboard/src/pages/LiveTrading.tsx` | Live Trading React page (7 tabs, real-time, CSV export) |
| `dashboard/src/components/StatusBar.tsx` | Status bar with staleness-aware instrument count |
| `reports/audits/` | Architecture + risk + API + mirroring + implementation audits |
| `reports/live-trading/` | Execution validation, reconciliation, security, test results, changelog |

---

## 📊 State Machines (39 enums in states.py)

**Live trading additions:**

| Enum | States | Purpose |
|---|---|---|
| `LiveOrderState` | 15 | Full order lifecycle including SUBMISSION_UNKNOWN |
| `LiveTradeState` | 7 | Live trade lifecycle: PENDING_ENTRY → OPEN → CLOSED |
| `ReconciliationState` | 6 | NOT_CHECKED → MATCHED / MISMATCHED / RESOLVED |
| `LiveTradingStatus` | 7 | DISABLED → ENABLED / DEGRADED / EMERGENCY_STOP |
| `LiveRejectionReason` | 20+ | Specific reason for every live trade rejection |

**Existing enums (unchanged):**
`OIState`, `MoodLabel`, `SessionPhase`, `TradeOutcome`, `TradePhase`, `ScannerPhase`, `LivePositionStatus`, `RegimeState`, `SignalConfirmationState`, `OptionOIState`, `OptionQuality`, `PaperPhase`, `PaperOutcome`, `T1Latch`, `FeedState`, `PollMode`, `UTBotState`, `AuthRetryState`, `PlanState`, `ExecutionQuality`, `CooldownState`, `EntryState`, `EntryRejectionReason`, `BarAlignmentState`, `DetailedRegimeState`, `OpportunityType`, `SignalSourceType`, `BackoffState`, `QuoteFreshnessState`, `EmptyScanState`, `PendingSignalState`, `SseConnectionState`, `RunDetailState`

---

## ⚠️ Disclaimer

**Paper trading** runs automatically and is always safe — no real orders are placed.

**Live trading** places real orders through your Dhan account. Before enabling:

- Paper trade for a statistically meaningful period (≥ 100 sessions, ≥ 2,000 filled trades, positive net expectancy after all costs).
- Over 42 OOS backtest sessions, only index signals showed positive expectancy (+0.207R/trade). Stock signals are negative (−0.038R/trade). The live system will mirror whatever paper trades are opened — if paper results are negative, live results will be worse (due to slippage, charges, partial fills).
- The `TradeOpportunityScorer` EV model is **UNCALIBRATED** — no historical validation has been performed.
- Charges in closed positions are **estimated** until confirmed by the Dhan trade book. Marked with `~` in the UI.
- Emergency stop does not guarantee position closure. Always verify open positions at your Dhan dashboard.
- Access tokens expire. When a token expires during active positions, the engine transitions to DEGRADED and requires manual re-authentication.
- No sandbox environment is available from Dhan for order placement testing. All order-related code is mock-tested only until a controlled live execution test is explicitly authorized.

---

*QuantEdge · strategy v2.1 · Live Trading v1.0 · **854 backend + 58 frontend tests** · 39 named state enums*

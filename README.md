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

# Start the dashboard (read-only, localhost only)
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
| **Live capital** | Configurable allocation (default: ₹30,000), always separate from paper |
| **Live risk/trade** | Configurable (default: ₹1,000), independent quantity sizing |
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

  Dashboard (dashboard.py) ←── all state files ←── SSE push on change
        ↓
  React UI (dashboard/dist/)
  ← Paper Trading page
  ← LIVE TRADING page (7 tabs, real-time, CSV export, settings)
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
│   ├── dashboard.py            HTTP server: 34+ endpoints + SSE (paper + live)
│   ├── backtest.py             Walk-forward backtester + rolling windows
│   ├── option_plan.py          Option contract selection + quality filters
│   ├── states.py               All state machines (39 enums, all transitions documented)
│   ├── ws_feed.py              Dhan market data WebSocket (binary, v2)
│   └── ...
│
├── reports/
│   ├── signals/YYYY/MM/DD/signals.jsonl           confirmed signal events
│   ├── paper-trades/YYYY/MM/DD/
│   │   ├── trades.jsonl                           paper trade events (OPENED/CLOSED)
│   │   ├── entry-decisions.jsonl                  every attempt + rejection reason
│   │   ├── rejection-summary.json                 session rejection analytics
│   │   └── risk-events.jsonl                      daily limit breaches
│   ├── daily/YYYY/MM/DD/
│   │   ├── daily-report.json                      machine-readable summary
│   │   └── daily-report.md                        human-readable Markdown
│   ├── live-trading/YYYY/MM/DD/
│   │   ├── account-snapshots.jsonl                broker balance snapshots (every ~60s)
│   │   ├── execution-intents.jsonl                every order intent before submission
│   │   ├── orders.jsonl                           order state machine events
│   │   ├── trades.jsonl                           live trade lifecycle events
│   │   ├── positions.jsonl                        open position snapshots
│   │   ├── reconciliation.jsonl                   reconciliation runs
│   │   ├── risk-events.jsonl                      risk gate rejections
│   │   ├── api-errors.jsonl                       Dhan API errors
│   │   ├── session-summary.json                   end-of-session summary
│   │   └── session-summary.md                     human-readable session report
│   ├── audits/                                    architecture + risk + API + mirroring audits
│   └── schemas/                                   JSON schema v3.0 definitions
│
├── dashboard/
│   ├── src/
│   │   ├── pages/LiveTrading.tsx                  Live Trading page (7 tabs)
│   │   ├── pages/PaperTrading.tsx                 Paper Trading page
│   │   ├── components/NavBar.tsx                  Navigation (8 pages)
│   │   ├── test/LiveTrading.test.tsx              58 component tests
│   │   └── ...
│   └── dist/                                      production build
│
├── tests/
│   ├── test_live_trading.py      61 live trading tests (10 test classes)
│   └── ...                       26 other test files (793 existing tests)
│
├── scripts/                      analysis scripts
└── .env                          credentials (never committed)
```

---

## ⚡ Live Trading System

### Overview

The live trading subsystem mirrors paper trades through the Dhan v2 broker API. It is a **completely separate execution layer** — it never generates its own signals, never independently selects instruments, and never bypasses paper trader approval.

**Core principle:** The paper trader is the sole source of trade intent. The live execution engine mirrors that intent through Dhan, applying independent capital and risk validation at every step.

### How Mirroring Works

```
Paper Trade OPENED
    └─► LiveTrader.on_paper_trade_opened()
            ├─ 12+ eligibility gates (risk, capital, spread, quote age, dedup...)
            ├─ Independent quantity sizing (lot_size, risk budget, available margin)
            ├─ Create OrderRecord with deterministic correlation_id
            ├─ Register intent before API call (crash-safe)
            └─ POST /orders to Dhan → track fills via REST poll + WS events

Paper Trade CLOSED
    └─► LiveTrader.on_paper_trade_closed()
            ├─ Query actual broker net quantity (GET /positions)
            ├─ Submit SELL order only for confirmed remaining quantity
            └─ Track exit fills → mark CLOSED only after broker confirms zero qty

Dashboard POST /enable
    └─► Command queued to live_trading_commands.jsonl
            └─► process_commands() on next poll cycle
                    ├─ verify_connection() → Dhan auth check
                    ├─ get_fund_limits() → available balance check
                    ├─ validate LiveConfig → risk limits check
                    └─ LiveTradingStatus → ENABLED
```

### Safety Rules (Non-Negotiable)

| Rule | Enforcement |
|---|---|
| Live trading OFF by default | `enabled=False` in LiveConfig; always DISABLED after restart |
| Explicit confirmation required | POST `/enable` requires `confirmed=true` + `acknowledged_real_money=true` |
| One paper trade → one live trade | `ExecutionIntentRegistry` persisted to disk; checked before every order |
| No blind order retry | SUBMISSION_UNKNOWN state → query by `correlationId` before retry |
| No duplicate from SSE/poll/WS events | Intent registry key = `paper_trade_id:ENTRY:session_date` |
| Never mark OPEN without broker fill | State only advances to OPEN on `TRADED` broker status |
| Never mark CLOSED without broker check | `find_position()` queried on every exit |
| Existing positions managed after OFF | Disable only blocks new entries; exits continue |
| Emergency stop ≠ square-off | Explicit warning: "does NOT guarantee order execution" |
| No token exposure | access-token only in HTTP headers; never in logs, state, or JSONL |

### Enabling Live Trading

1. Configure `out/live_config.json` (or use the Settings tab in the dashboard):

```python
from quantedge.live_config import LiveConfig
from pathlib import Path

cfg = LiveConfig()
cfg.max_live_capital_rs      = 30_000.0   # your maximum live allocation
cfg.max_premium_per_trade_rs = 10_000.0   # max option premium per trade
cfg.max_risk_per_trade_rs    = 1_000.0    # max planned loss per trade
cfg.max_daily_loss_rs        = 3_000.0    # daily loss limit
cfg.max_concurrent_positions = 2          # max open live positions
cfg.last_entry_time          = time(14, 30)
cfg.square_off_time          = time(15, 15)
cfg.save(Path("out/live_config.json"))
```

2. Start the engine:

```bash
python3 -m quantedge --auto
```

3. Open `http://127.0.0.1:8080` → navigate to **⚡ Live Trading**

4. Click the toggle → confirm the dialog → acknowledge real money is used

5. The engine processes the enable command on the next poll cycle, runs pre-flight checks (broker connectivity, funds, reconciliation), and transitions to ENABLED.

> **Live trading automatically disables after every restart.** Re-enable manually after verifying broker positions.

### Live Risk Controls

All live risk parameters are in `quantedge/live_config.py` — completely independent of paper trading `Config`.

| Parameter | Default | Description |
|---|---|---|
| `max_live_capital_rs` | ₹30,000 | Maximum capital allocated to live trading |
| `max_premium_per_trade_rs` | ₹10,000 | Max option premium per single trade |
| `max_risk_per_trade_rs` | ₹1,000 | Max planned loss per trade (stop × qty) |
| `max_daily_loss_rs` | ₹3,000 | Daily loss limit — blocks new entries when reached |
| `max_aggregate_risk_rs` | ₹5,000 | Total open-position risk cap |
| `max_concurrent_positions` | 2 | Max simultaneous open live positions |
| `max_trades_per_day` | 10 | Max new live entries per session |
| `max_orders_per_day` | 30 | Max orders placed (entries + exits + modifications) |
| `max_spread_pct` | 3.0% | Reject entry if bid/ask spread exceeds this |
| `max_quote_age_s` | 30s | Reject entry if option quote is stale |
| `max_order_timeout_s` | 90s | Cancel unfilled entry order after this many seconds |
| `max_reprice_attempts` | 2 | Maximum LIMIT order reprice attempts |
| `last_entry_time` | 14:30 | No new live entries after this IST time |
| `square_off_time` | 15:15 | Begin session-end exit submissions |

### Pre-Entry Risk Gates (12+)

All gates evaluated atomically before every live order:

1. Live trading ENABLED
2. No emergency stop active
3. No unresolved reconciliation
4. Market open AND before `last_entry_time`
5. Option quote age ≤ `max_quote_age_s`
6. Bid/ask spread ≤ `max_spread_pct`
7. paper_trade_id not already processed this session
8. Daily net P&L > -`max_daily_loss_rs` (includes unrealized)
9. Open positions < `max_concurrent_positions`
10. Trade premium ≤ `max_premium_per_trade_rs` AND ≤ remaining live capacity
11. Required margin ≤ available broker funds
12. Planned risk (stop × qty) ≤ `max_risk_per_trade_rs`
13. Total open risk + new risk ≤ `max_aggregate_risk_rs`

### Order State Machine (15 states)

```
CREATED → VALIDATING → PREPARED → SUBMITTING ─────────────► PENDING
                                       └─► SUBMISSION_UNKNOWN    │
                                             (query by correlId)  │
PENDING ─► PARTIALLY_FILLED ─► FILLED          ◄──────────────────┘
        ─► MODIFY_PENDING / CANCEL_PENDING
        ─► REJECTED / CANCELLED / EXPIRED
        ─► RECONCILIATION_REQUIRED
```

### Live Trade State Machine (7 states)

```
PENDING_ENTRY ─► OPEN ─► EXIT_PENDING ─► CLOSED
                   └─► PARTIALLY_EXITED ─┘
PENDING_ENTRY ─► FAILED
any ─► MANUAL_INTERVENTION_REQUIRED
```

### Reconciliation

Runs automatically:
- On engine startup (before enabling live trading)
- Before every new entry (when `should_block_new_entries()` is called)
- Every 60 seconds during market hours
- After every important order event
- Before session shutdown

Detects:
- Missing broker positions (we show OPEN, Dhan shows nothing)
- Unknown broker positions (Dhan shows open, we have no record)
- Quantity mismatches (internal qty ≠ broker net qty)
- Orders not found in broker book
- Partial fill discrepancies

If unresolved mismatches exist → new entries blocked → prominent dashboard warning.

### Performance Analytics (Section 15 metrics)

Available at `GET /api/v1/live-trading/analytics` and in the **vs Paper** tab:

| Metric | Description |
|---|---|
| `fill_ratio` | Filled qty / requested qty (averaged across trades) |
| `partial_fill_rate` | % of trades with partial fills |
| `rejection_rate` | % of paper trades rejected before order placed |
| `missed_trade_rate` | % of paper trades that produced no live trade |
| `win_rate` | % of closed live trades with positive net P&L |
| `profit_factor` | Sum(wins) / Sum(losses) |
| `net_expectancy_rs` | Average net P&L per closed trade |
| `max_drawdown_rs` | Maximum peak-to-trough net P&L drawdown |
| `avg_entry_latency_s` | Paper entry time → live fill time (seconds) |
| `avg_entry_slippage_rs` | Live avg fill − paper entry price |
| `avg_exit_slippage_rs` | Paper exit price − live avg exit price |

---

## 🖥 Dashboard

### Starting

```bash
python3 -m quantedge.dashboard          # port 8080
python3 -m quantedge.dashboard --port 9090
```

### Pages

| Page | Description |
|---|---|
| **Overview** | P&L, open positions, daily limit gauge, signal dedup stats |
| **Signals** | Live LONG / SHORT / INDEX signals with regime, opportunity type, scorer verdict |
| **Paper Trade** | Open positions (phase, trailing info), closed trades |
| **⚡ Live Trading** | Master toggle, account summary, 7 tabs, settings, reconciliation |
| **Risk** | Daily loss gauge, risk config, reconciliation alerts |
| **Feed Health** | WS/REST mode, universe coverage, candle queue |
| **Reports** | Daily reports, rejection analytics |
| **Backtesting** | Run catalog with INDICATIVE_ONLY warnings |
| **Settings** | Active configuration (read-only) |

### Live Trading Page (7 Tabs)

| Tab | Content |
|---|---|
| **Open Positions** | Real-time open live positions, entry price, LTP, SL, target, unrealized P&L, entry slippage vs paper, CSV export |
| **Closed** | Closed trades, actual entry/exit fills, STT/brokerage/GST/exchange charges (~estimated), net P&L, CSV export |
| **Orders** | Full order event history from `orders.jsonl`, CSV export |
| **vs Paper** | Side-by-side paper vs live price comparison, slippage analytics |
| **Risk** | Daily loss limit progress bar, position/capital limits, active alerts |
| **Settings** | Configure all live risk limits from the dashboard (server-side validated) |
| **Reconciliation** | Last reconciliation result, issues, unknown broker positions, "Reconcile Now" button |

All tabs support **date filters** (Today / Yesterday / Last 7d / custom date picker) and **CSV export**.

### Live Trading API Endpoints

```
GET  /api/v1/live-trading/status          → current status, emergency stop, session date
GET  /api/v1/live-trading/account         → broker balance, refreshed_at
GET  /api/v1/live-trading/funds           → balance, utilized, deployed capital
GET  /api/v1/live-trading/summary         → full state snapshot
GET  /api/v1/live-trading/open-positions  → open live positions (supports ?date=)
GET  /api/v1/live-trading/closed-positions→ closed trades (supports ?date=)
GET  /api/v1/live-trading/orders          → order event log (supports ?date=)
GET  /api/v1/live-trading/trades          → trade lifecycle events
GET  /api/v1/live-trading/history         → all trades across sessions
GET  /api/v1/live-trading/reconciliation  → reconciliation history (supports ?date=)
GET  /api/v1/live-trading/risk            → risk summary and alerts
GET  /api/v1/live-trading/analytics       → Section 15 performance metrics
GET  /api/v1/live-trading/comparison      → paper vs live comparison with analytics
GET  /api/v1/live-trading/config          → current live config

POST /api/v1/live-trading/enable          → requires confirmed:true + acknowledged_real_money:true
POST /api/v1/live-trading/disable         → blocks new entries; keeps positions monitored
POST /api/v1/live-trading/emergency-stop  → requires confirmed:true (typing CONFIRM in UI)
POST /api/v1/live-trading/square-off      → submit exits for all open positions (requires confirmed)
POST /api/v1/live-trading/reconcile       → trigger manual reconciliation
POST /api/v1/live-trading/refresh-account → refresh broker fund limits
POST /api/v1/live-trading/config          → update live risk configuration (server-side validated)
```

### Real-Time Updates

Server-Sent Events at `/api/events` with three event types:
- `overview` — signal/feed state changes
- `paper` — paper trading state changes
- `live` — live trading state changes (status, P&L, open positions count, funds)

Falls back to 5-second REST polling if SSE is unavailable.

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

Verdicts: `EXECUTABLE` (≥60, fresh quote) · `PROVISIONAL` · `DATA_DEGRADED` (stale quote, excluded from ranked list) · `UNCALIBRATED`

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

See the Live Trading → Settings tab, or the **Live Risk Controls** section above.

> Live risk parameters are **completely independent** of paper risk parameters.
> Changing one never affects the other.

---

## 📈 Paper Trader States

| Phase | Description |
|---|---|
| `ACTIVE` | Normal trade: stop (≤₹1,000 gross risk) + target |
| `TRAILING` | Target hit with strong signal: stop locked, ₹300/step ratchet trail |

Exit reasons: `STOP_HIT`, `TARGET_HIT`, `TRAIL_STOP`, `TRAIL_WEAK_EXIT`, `MARKET_CLOSE`

Paper entry rejection reasons (all audited):
`SIGNAL_ALREADY_TRADED`, `STALE_QUOTE`, `NO_OPT_QUALITY`, `BUYER_TRAP`,
`RISK_BUDGET_EXCEEDED`, `NET_RISK_BUDGET_EXCEEDED`, `DAILY_LOSS_LIMIT`,
`INSUFFICIENT_CAPITAL`, `STOP_TOO_TIGHT`, `ZERO_LOTS_AFFORDABLE`,
`MAX_POSITIONS_REACHED`, `AFTER_LAST_ENTRY`, `AGGREGATE_RISK_CAP`.

Live trade rejection reasons (all audited):
`LIVE_TRADING_DISABLED`, `AUTH_FAILURE`, `AFTER_ENTRY_CUTOFF`, `STALE_QUOTE`,
`EXCESSIVE_SPREAD`, `INVALID_CONTRACT`, `ZERO_LOTS_AFFORDABLE`,
`INSUFFICIENT_CAPITAL`, `INSUFFICIENT_MARGIN`, `RISK_BUDGET_EXCEEDED`,
`DAILY_LOSS_LIMIT`, `MAX_POSITIONS_REACHED`, `AGGREGATE_RISK_CAP`,
`DUPLICATE_PAPER_TRADE`, `POSITION_CONFLICT`, `RECONCILIATION_REQUIRED`,
`EMERGENCY_STOP`, `ORDER_SUBMISSION_FAILED`, `ORDER_REJECTED_BY_BROKER`,
`ORDER_TIMEOUT`.

---

## 🛡 Trading Integrity

### Signal Deduplication (Paper)
One signal lifecycle → at most one paper trade. Persisted atomically to `out/consumed_signals.json`.

### Order Idempotency (Live)
One paper trade → at most one live trade. `ExecutionIntentRegistry` persisted to disk at `out/execution_intent_registry.json`. Key = `sha256(paper_trade_id:ENTRY:session_date)[:36]`. Checked before every order submission. SUBMISSION_UNKNOWN state triggers correlationId query before any retry.

### Crash-Safe Entry Protocol (Paper)
Three-phase atomic: create position → write entry checkpoint → consume signal_id → write paper_trades.json → clean up checkpoint.

### Crash-Safe Order Protocol (Live)
Intent registered to disk BEFORE API call. If process crashes after register but before order lands, registry key exists and blocks duplicate on restart.

### Restart Recovery
- **Paper**: open positions restored from `paper_trades.json`
- **Live**: live trade states restored from `live_trading_state.json`; live trading always DISABLED regardless of persisted status; reconciliation runs before re-enabling

### Broker Reconciliation
`LiveReconciliation.reconcile()` compares internal ledger against Dhan order book, trade book, and positions. Detects unknown positions, quantity mismatches, missing orders. Unresolved mismatches block new live entries.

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

```bash
python3 -m quantedge.backtest --download   # download 60-day history
python3 -m quantedge.backtest              # standard walk-forward
```

---

## 📅 Daily Routine

```bash
# Automated (starts 09:00, runs until 15:15)
python3 -m quantedge --auto

# Manual (two terminals)
python3 -m quantedge --live       # scanner + paper trader + live trader
python3 -m quantedge.dashboard    # dashboard
```

At **15:15**, the live engine:
1. Closes all open paper positions
2. Submits exit orders for any remaining live positions
3. Calls `close_session()` → writes `session-summary.json` and `session-summary.md`
4. Generates `reports/daily/YYYY/MM/DD/daily-report.json` and `.md`

---

## 🧪 Tests

```bash
# Full backend suite (no live server needed)
python3 -m pytest tests/ -q

# Live trading tests only
python3 -m pytest tests/test_live_trading.py -v

# Frontend component tests (requires npm install)
cd dashboard && npm test

# API contract tests (requires dashboard on :8080)
python3 -m pytest tests/test_api_contract.py -v
```

**854 backend pass, 1 skipped** · **58 frontend pass** · zero regressions

### Backend Test Files

| File | What it covers |
|---|---|
| `test_live_trading.py` | 61 tests: DhanTradingClient, LiveConfig, LiveRiskManager, LiveOrderManager, LiveTrader, PaperTrader callbacks, state enums, reconciliation, persistence |
| `test_blocker_fixes.py` | Signal T1 target, session_open from cfg, dead field removal |
| `test_phase1_fixes.py` | Stale quote rejection, max_positions wiring, cache fingerprint, cooldowns |
| `test_phase2_signal_intelligence.py` | 10-state regime, 10 opportunity types, CE/PE directional factors, OI multi-timeframe |
| `test_phase3_opportunity_selection.py` | Scorer dimensions, EV model, portfolio gates, mood score |
| `test_phase4_backtesting.py` | Sharpe, Sortino, drawdown, rolling walk-forward, cost scenarios |
| `test_phase5_reporting.py` | Signal events, trade events, rejection analytics, idempotency |
| `test_phase6_production_hardening.py` | Restart recovery, feed failure, kill-switch, no live trading |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Dedup registry, session guard, crash recovery |
| `test_ledger_integrity.py` | Restart recovery, reconciliation, capital invariant |
| `test_opt_quality_gate.py` | ABOVE_VWAP / SC_BLAST gate: 24 deterministic tests |
| `test_api_contract.py` | 131 live API contract tests (25+ endpoints) |
| `test_ws_live.py` | WebSocket feed: binary protocol, reconnect, fallback |
| *(12 more files)* | Indices, gates, blockers, schema validation, ... |

### Frontend Tests (dashboard/src/test/LiveTrading.test.tsx)

58 component tests across 14 suites:

| Suite | What it covers |
|---|---|
| A. ON/OFF Switch | Toggle states, enable/disable dialog trigger, emergency stop button visibility |
| B. Confirmation Dialog | Real-money warning, confirm label, cancel dismisses, POST payload verified |
| C. Emergency Stop | CONFIRM text required, button disabled until text matches, POST body |
| D. Account Summary | Disabled state, balance card, P&L cards, daily limit indicator |
| E. Open Positions | Empty state, table data, entry slippage display, CSV export button |
| F. Closed Positions | Empty state, table with P&L, estimated charges marker (~), totals row |
| G. Date Filter | Today/Yesterday/Last 7d presets, custom date input, hidden on Risk/Settings tabs |
| H. API Failure States | Error banner, dismiss button, error cleared on close |
| I. Disconnected States | Broker disconnected/connected indicator, reconciliation warning, EMERGENCY STOP badge |
| J. Empty States | Empty states for open, closed, orders, comparison tabs |
| K. Navigation | Live Trading nav item, onChange callback, all nav items render |
| L. Comparison Analytics | Summary cards, paper/live separation disclaimer, comparison table |
| M. Risk Tab | Daily loss progress bar, capital limits, emergency stop alert |
| N. Settings Tab | Form fields, Save disabled with no changes, enables on change, validation note |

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
| `quantedge/dashboard.py` | HTTP server: 34+ API endpoints + SSE (paper + live) |
| `quantedge/states.py` | All state machines (39 enums, all transitions documented) |
| `dashboard/src/pages/LiveTrading.tsx` | Live Trading React page (7 tabs, real-time, CSV export) |
| `reports/audits/` | Architecture + risk + API + mirroring + implementation audits |
| `reports/live-trading/` | Execution validation, reconciliation, security, test results, changelog |

---

## 📊 State Machines (39 enums in states.py)

**Live trading additions (Phase 7+):**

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

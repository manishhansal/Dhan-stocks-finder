# QuantEdge — Dhan Intraday F&O Scanner, Paper Trader & Dashboard

> **Paper trading only. No live orders are ever placed.**

A fully autonomous intraday system that scans all 221 NSE F&O instruments (218 stocks + NIFTY + BANKNIFTY + SENSEX) using **only Dhan APIs**, confirms high-quality signals every 5 seconds, and runs a **paper trader** that manages option premium positions with a full audit trail from signal detection to exit.

---

## ⚡ Quick Start

```bash
# 1. Clone and install
git clone https://github.com/manishhansal/Dhan-stocks-finder
cd Dhan-stocks-finder
pip install -r requirements.txt

# 2. Add credentials
cp .env.example .env
# Edit .env: DHAN_CLIENT_ID=... DHAN_ACCESS_TOKEN=...

# 3. Start the dashboard (read-only, localhost only)
python3 -m quantedge.dashboard

# 4. Open in your browser
open http://127.0.0.1:8080
```

The dashboard serves the **React trading terminal** automatically from `dashboard/dist/`.

> To rebuild the UI after any source changes: `cd dashboard && npm run build`

---

## 📋 System at a Glance

| Feature | Detail |
|---|---|
| **Instruments** | NIFTY, BANKNIFTY, SENSEX + 218 NSE F&O stocks (221 total) |
| **Strategy** | Intraday CE/PE buying only — LONG signal → buy CE, SHORT → buy PE |
| **Market data** | Dhan WebSocket v2 (binary) → REST fallback |
| **Signal engine** | 7 engines, regime-adaptive, confirmed on 2 consecutive polls |
| **Paper trader** | Auto-enters qualifying signals, trails profits, restart-safe |
| **Starting capital** | ₹75,000 |
| **Risk per trade** | ₹1,000 gross planned risk (stop × qty) |
| **Daily loss limit** | ₹5,000 net (realised + unrealised) |
| **Index budget** | ₹20,000 premium per index trade |
| **Max concurrent** | 3 positions |
| **Entry quality** | Requires `ABOVE_VWAP` or `SHORT_COVERING_BLAST` when option VWAP is known |
| **Dashboard** | React/TypeScript trading terminal at `127.0.0.1:8080` |
| **Updates** | SSE push + 5s REST polling fallback |
| **Mode** | 🔒 READ ONLY — no live orders, no broker API execution |

---

## 🏗 Architecture

```
Market Data (Dhan WS/REST)
        ↓
  LiveEngine (live.py)       ← 5m candle context (signals.py)
        ↓                         ↓ Mood (mood.py)
  PaperTrader (papertrader.py)   ← Option chain (option_plan.py)
        ↓
  Reporter (reporter.py)     → reports/   (JSONL + CSV + Markdown)
        ↓
  Dashboard API (dashboard.py)   → React UI (dashboard/dist/)
        ↓
  Backtesting (backtest.py)  → backtesting/  (run artifacts)
```

---

## 📁 Directory Layout

```
├── quantedge/              Core Python engine
│   ├── config.py           All tunable thresholds — single source of truth
│   ├── live.py             Live signal engine + run_live() main loop
│   ├── signals.py          7-engine candle-based signal scorer (regime-adaptive)
│   ├── papertrader.py      Paper trading engine with crash-safe entry protocol
│   ├── reporter.py         Central reporting service (atomic JSONL writes)
│   ├── dashboard.py        HTTP server + 20+ REST API endpoints + SSE
│   ├── backtest.py         Walk-forward backtester + run manifests
│   ├── option_plan.py      Option contract selection + quality filters
│   ├── states.py           All state machines (24 enums)
│   └── ...
│
├── reports/                ← One master reports directory
│   ├── signals/YYYY/MM/DD/ signal event logs (JSONL, 1,840 events migrated)
│   ├── paper-trades/       paper trade event logs + entry decisions (JSONL)
│   ├── daily/              daily JSON + Markdown reports (auto-generated at session end)
│   ├── audit/              deduplication audit events (JSONL)
│   └── schemas/            JSON schema v3.0 definitions
│
├── backtesting/            ← One master backtesting directory
│   ├── catalog.json        index of all completed runs
│   ├── runs/YYYY/MM/DD/    per-run artifacts (immutable once completed)
│   │   └── RUN_ID/         manifest.json, metrics.json, trades.csv,
│   │                       equity-curve.csv, data-quality.json, report.md
│   └── schemas/            run manifest schemas
│
├── dashboard/              React/TypeScript trading terminal
│   ├── src/                TypeScript source (React 18, Vite, 43 modules)
│   ├── dist/               compiled production build (served by dashboard.py)
│   └── package.json
│
├── scripts/                Analysis and reporting scripts
│   ├── backtest_analysis.py     3-session signal + paper trade analysis
│   ├── bt_compare.py            old-cache vs fresh-data comparison
│   ├── counterfactual.py        what-if scenario modelling
│   └── missed_signals.py        missed opportunity audit
│
├── out/                    Runtime state only (live_state.json, paper_trades.json, …)
├── tests/                  556 tests (426 offline + 131 API contract with live server)
└── .env                    Credentials (never committed)
```

---

## 🖥 Dashboard

### Starting

```bash
# Default port 8080
python3 -m quantedge.dashboard

# Custom port
python3 -m quantedge.dashboard --port 9090
```

Open **http://127.0.0.1:8080** in your browser. The server is **read-only** and **localhost-only**.

### Pages

| Page | Description |
|---|---|
| **Overview** | P&L summary, open positions, daily limit gauge, signal dedup stats |
| **Signals** | Live LONG / SHORT / INDEX signals with option chain data, quality tags |
| **Paper Trade** | Open positions, closed trades (numbers), dedup audit |
| **Risk** | Daily loss consumption gauge, risk configuration, reconciliation alerts |
| **Feed Health** | WS/REST mode indicator, universe coverage, candle queue, stale instruments |
| **Reports** | Browse and inspect daily reports (`reports/daily/`) |
| **Backtesting** | Browse completed run artifacts with data-quality warnings |
| **Settings** | Active configuration (read-only) |

### Real-Time Updates

The dashboard uses **Server-Sent Events (SSE)** at `/api/events`:
- `overview` event when `live_state.json` changes
- `paper` event when `paper_trades.json` changes
- `ping` keepalive every 15s
- Automatic fall-back to 5s REST polling if SSE is unavailable

The SSE mode indicator (`📡 SSE` / `⏱ poll`) is shown in the top status bar.

### API Endpoints

All under `http://127.0.0.1:8080/api/v1/`:

```
GET /api/v1/overview              Dashboard summary
GET /api/v1/market/status         NSE session status + IST time
GET /api/v1/feed/health           WebSocket/REST feed health, coverage
GET /api/v1/signals/live          Live confirmed signals (LONG/SHORT/INDEX)
GET /api/v1/signals/history?date= Historical signal snapshot timeline
GET /api/v1/paper/summary         Full paper trading state
GET /api/v1/paper/positions/open  Open positions with live P&L
GET /api/v1/paper/positions/closed?date=&page=  Closed trades (paginated, typed)
GET /api/v1/paper/trades/{id}     Single trade detail
GET /api/v1/paper/entry-decisions?date=  Entry attempt log with rejection reasons
GET /api/v1/risk/status           Risk metrics + daily limit status
GET /api/v1/risk/events?date=     Risk breach events
GET /api/v1/audit/deduplication?date=  Signal dedup audit
GET /api/v1/reports/list          Available daily reports
GET /api/v1/reports/daily?date=   Daily report JSON
GET /api/v1/reports/export?date=&format=csv  CSV export
GET /api/v1/backtest/catalog      Backtest run catalog
GET /api/v1/backtest/runs/{id}    Backtest run detail + data quality
GET /api/v1/config                Active configuration (read-only)
GET /api/v1/diagnostics           System diagnostics + reconciliation
GET /api/events                   SSE event stream
```

All 131 API contract tests verified: correct types, capital invariants, no credentials exposed, no live-order endpoints.

### Rebuilding the UI

```bash
cd dashboard
npm install       # only needed once
npm run build     # compiles to dashboard/dist/ in ~600ms
```

Requires Node.js ≥ 18.

---

## ⚙️ Setup

### Prerequisites

- Python 3.11+
- Dhan HQ account with **Market Feed API** access
- Node.js ≥ 18 (for rebuilding the dashboard only)

### Installation

```bash
pip install -r requirements.txt
```

### Credentials

```bash
cp .env.example .env
# Edit .env:
# DHAN_CLIENT_ID=your_client_id
# DHAN_ACCESS_TOKEN=your_access_token
```

Credentials are read at runtime. Never committed to git.

---

## 📅 Daily Routine

### Automated

```bash
# Start at 09:00, runs until 15:15, then exits cleanly
python3 -m quantedge --auto
```

### Manual

```bash
# Terminal 1: live scanner + paper trader (runs until 15:15)
python3 -m quantedge --live

# Terminal 2: dashboard (keep running all day)
python3 -m quantedge.dashboard
```

### Session-End Daily Report

Generated **automatically** when `run_live()` exits at 15:15:

```
reports/daily/YYYY/MM/YYYY-MM-DD/daily-report.json
reports/daily/YYYY/MM/YYYY-MM-DD/daily-report.md
```

Also available on demand: `GET /api/v1/reports/daily?date=YYYY-MM-DD`

### Backtesting

```bash
# Download fresh 60-day candle history from Dhan API (~2 min)
python3 -m quantedge.backtest --download

# Run walk-forward backtest + save run to backtesting/
python3 -m quantedge.backtest --save-run

# Compare old cache vs fresh download
python3 scripts/bt_compare.py
```

---

## ⚙️ Risk Configuration

All parameters live in `quantedge/config.py` — one authoritative source.

| Parameter | Default | Description |
|---|---|---|
| `paper_max_loss_per_trade_rs` | **₹1,000** | Maximum gross planned risk per trade (stop × qty) |
| `paper_max_net_risk_per_trade_rs` | 0 (disabled) | Net risk gate: gross + estimated costs (0 = use gross only) |
| `paper_max_daily_loss_rs` | **₹5,000** | Daily net loss limit — realised + unrealised; survives restart |
| `index_position_budget_rs` | **₹20,000** | Total premium budget per index trade |
| `paper_max_positions` | **3** | Maximum concurrent open positions |
| `paper_max_trades_per_signal` | **1** | One paper trade per signal lifecycle (enforced by dedup registry) |
| `paper_require_opt_quality` | **True** | Require `ABOVE_VWAP` or `SC_BLAST` when option VWAP is known |

> ₹1,000 is the **planned** stop risk. Actual losses may exceed this due to gaps, liquidity, and execution costs. The `risk_breach_rs` field in the journal records every breach honestly.

### Option Quality Gate

Evidence from Dec 04 live session (3 sessions of real data):

| Signal | Quality tag | Result |
|---|---|---|
| MARUTI LONG CE | *(blank)* | **−₹2,428** MARKET_CLOSE — held 2 slots for 3.5h |
| HINDUNILVR LONG CE | *(blank)* | **−₹3,870** MARKET_CLOSE — held 2 slots for 3.5h |
| GODREJCP LONG CE | `ABOVE_VWAP` | **+₹1,800** TRAIL_WEAK_EXIT ✓ |
| NATIONALUM SHORT PE | `SC_BLAST` | **+₹3,000** TRAIL_WEAK_EXIT ✓ |
| KAYNES SHORT PE | `SC_BLAST` | **+₹1,500** TARGET_HIT ✓ |

Blocking entries without positive quality confirmation saves ₹6,298 on that session and costs zero wins. Gate is **ON by default**.

**To disable:** `Config(paper_require_opt_quality=False)`

**To enable net-risk gate** (₹1,000 net including costs):
`Config(paper_max_net_risk_per_trade_rs=1_060.0)`

---

## 🛡 Trading Integrity

### Signal Deduplication

One confirmed signal lifecycle → at most one paper trade.

- Persisted atomically to `out/consumed_signals.json`
- Session-scoped: today's consumed IDs restored on restart
- Missing signal IDs audited (never silently bypass dedup)
- Duplicate attempts counted and exposed in dashboard

### Crash-Safe Entry Protocol

Three-phase atomic protocol (`PENDING → RESERVED → COMMITTED`):

1. Create position object in memory
2. Write entry checkpoint to `out/entry_checkpoint_{trade_id}.json` (atomic)
3. Mark signal consumed in `consumed_signals.json`
4. Add to memory + deduct capital
5. `paper.write()` persists full state → cleans up checkpoint

On restart: `load()` recovers any uncommitted checkpoints. No position silently lost.

### Session-Date P&L

Daily net P&L is session-scoped. `_session_start_total_pnl_rs` offsets prevent cross-session contamination when restarting with a stale `paper_trades.json` from the previous day.

### Exit LTP Integrity

`close_all()` never fabricates exit prices. When no live quote is available:
- Exit recorded at `entry_px` (net P&L = ₹0)
- `execution_quality = NO_EXECUTABLE_QUOTE` flagged in journal
- Warning logged for review

---

## 📊 Signal Engines

The scanner runs **7 weighted engines** per 5-minute bar, regime-adaptive:

| # | Engine | What it measures |
|---|---|---|
| 1 | **Trend** | ZLEMA(34) slope + price position |
| 2 | **Momentum** | ROC6 + ROC3 + RSI(7) + acceleration |
| 3 | **Liquidity** | Stop-hunt sweeps + 20-bar structure breaks |
| 4 | **Structure** | Opening range, day high/low, prior close |
| 5 | **Volume** | RVOL × candle pressure |
| 6 | **OI** | Price × OI z-scored (buildup/covering/unwinding) |
| 7 | **VWAP** | Session VWAP distance + slope |

**Regime detection** (COMPRESSION → EXPANSION → TREND → RANGE) adjusts weights. COMPRESSION gates all signals — this is where most time-stops occur.

A signal requires all hard gates to pass on 2 consecutive polls:
- Composite score ≥ 55 (stocks) / 45 (indices)
- VWAP side, ROC, RVOL, ER, OI score
- UT Bot ATR trailing stop (right side)
- Engine alignment count ≥ 4/7
- 15-minute trend alignment

After confirmation, the option plan adds a final quality gate: requires `ABOVE_VWAP` or `SHORT_COVERING_BLAST` when the option's exchange VWAP is published.

---

## 📂 Reports

All signals and paper trades written to `reports/` by the central `reporter.py`:

```
reports/
├── signals/YYYY/MM/YYYY-MM-DD/signals.jsonl      ← every confirmed signal
├── paper-trades/YYYY/MM/YYYY-MM-DD/
│   ├── trades.jsonl                               ← every paper trade event
│   ├── entry-decisions.jsonl                      ← every attempt + rejection reason
│   └── risk-events.jsonl                          ← daily limit breaches
├── daily/YYYY/MM/YYYY-MM-DD/
│   ├── daily-report.json                          ← machine-readable summary
│   └── daily-report.md                            ← human-readable Markdown
└── audit/YYYY/MM/YYYY-MM-DD/deduplication.jsonl  ← signal dedup events
```

JSONL files are **append-only** (never overwritten), **idempotent** (by `event_id`), and **file-locked** for concurrency safety.

**Migrated from legacy `out/`:** 1,840 signal events across Dec 02–04, 2026.

---

## 🔬 Backtesting

> ⚠️ **Data limitation**: The backtester uses underlying future candles with an **estimated option cost model**. Real option OHLC is not available from Dhan historical API. Results are in R-multiples on the underlying future.

**Latest run (Dec 05 download, 42 sessions, Oct–Dec 2026):**

| Segment | OOS Trades | Win Rate | Net R/trade | Total R | ₹ at ₹5k risk |
|---|---|---|---|---|---|
| All (stocks + index) | 1,050 | 43% | −0.030R | −31.9R | −₹1.6L |
| **Index only ★** | **32** | **66%** | **+0.207R** | **+6.6R** | **+₹33,189** |
| Stocks only | 1,018 | 42% | −0.038R | −38.5R | −₹1.9L |

**Exit-rule improvement** (old 1R/2R/30-min → current 2×scale/1.5R-3R/2h):
`+0.055R/trade` → saves ₹81.5R total on this OOS window (₹4.1L at ₹5k risk).

Recommendation: run with `stock_signals = False` until stock signals show positive OOS expectancy over ≥ 100 sessions.

---

## 🧪 Tests

```bash
# Full offline test suite
python3 -m pytest tests/ --ignore=tests/test_api_contract.py -q

# Full suite including live API contract tests (requires dashboard running)
python3 -m pytest tests/ -q

# Specific test modules
python3 -m pytest tests/test_opt_quality_gate.py -v
python3 -m pytest tests/test_phase3_integrity.py -v
python3 -m pytest tests/test_api_contract.py -v  # needs dashboard on :8080
```

**426 offline tests** (all pass without live server). **556 total** when dashboard is running.

| Test file | Coverage |
|---|---|
| `test_quantedge.py` | Signal engine, gates, regime detection, all 7 engines |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Deduplication registry, consumed signals |
| `test_ledger_integrity.py` | Restart recovery, reconciliation, capital invariant |
| `test_phase_c_to_h.py` | Slippage, execution quality, trailing lifecycle |
| `test_phase3_integrity.py` | Crash-safe entries, session P&L, SSE, net-risk gate, daily reports |
| `test_opt_quality_gate.py` | Option quality gate: 24 deterministic tests |
| `test_api_contract.py` | 131 live API contract tests (25 endpoints, type-verified) |
| *(9 more files)* | Indices, gates, blockers, schema validation, WS feed, … |

---

## 📋 Paper Trader States

| Phase | Description |
|---|---|
| `ACTIVE` | Normal trade: tracking stop (≤₹1,000 gross risk) and target (₹1,500) |
| `TRAILING` | Target hit: stop locked, ratcheting trail engaged (₹300/step) |

Exit reasons: `STOP_HIT`, `TARGET_HIT`, `TRAIL_STOP`, `TRAIL_WEAK_EXIT`, `MARKET_CLOSE`

Entry rejection reasons (all audited): `SIGNAL_ALREADY_TRADED`, `MISSING_SIGNAL_ID`, `NO_OPT_QUALITY`, `RISK_BUDGET_EXCEEDED`, `NET_RISK_BUDGET_EXCEEDED`, `DAILY_LOSS_LIMIT`, `INSUFFICIENT_CAPITAL`, `STOP_TOO_TIGHT`, `ZERO_LOTS_AFFORDABLE`, `MAX_POSITIONS_REACHED`, `AFTER_LAST_ENTRY`, and more.

---

## 🔑 Key Files

| File | Purpose |
|---|---|
| `quantedge/config.py` | All tunable thresholds — edit here, nowhere else |
| `quantedge/live.py` | Main loop: `run_live()` orchestrates engine + paper trader |
| `quantedge/papertrader.py` | Paper trading engine — crash-safe entries, quality gate |
| `quantedge/reporter.py` | Central reporting service (atomic JSONL writes) |
| `quantedge/dashboard.py` | HTTP server: 20+ API endpoints + SSE |
| `quantedge/signals.py` | 7-engine signal scorer, regime detection, gate logic |
| `quantedge/backtest.py` | Walk-forward backtester, `save_run()` → `backtesting/` |
| `quantedge/option_plan.py` | Option selection: VWAP trap filter, OI quality, delta targeting |
| `out/live_state.json` | Current live engine snapshot (overwritten every 5s) |
| `out/paper_trades.json` | Paper trading state (open positions, running P&L) |
| `out/paper_journal.csv` | Paper trade journal (all closed trades) |
| `reports/` | Central reports directory (all sessions, never deleted) |
| `backtesting/` | Backtesting run artifacts (all runs, immutable) |
| `scripts/` | Analysis scripts: missed signals, counterfactuals, bt comparisons |

---

## ⚠️ Disclaimer

This is a **research and paper trading system only**.

- No live orders are placed.
- Backtested results use an estimated option cost model (no real option OHLC). Over 42 sessions, only index signals showed positive out-of-sample expectancy (+0.207R/trade). Stock signals are negative.
- Do not trade with real money until the paper trader demonstrates consistent profitability over a statistically meaningful sample (≥ 100 sessions, ≥ 2,000 filled trades).
- Past paper trading performance does not guarantee future real-money performance. Options can expire worthless. Gaps, liquidity events, and execution costs will produce larger actual losses than the simulated ₹1,000/trade stop.

---

*QuantEdge v3.0 · Phase 3 + Quality Gate · strategy v2.1 · 556 tests · commit `2249eb9`*

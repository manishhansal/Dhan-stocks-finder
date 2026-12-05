# QuantEdge — Dhan Intraday F&O Live Scanner, Paper Trader & Dashboard

> **Paper trading only. No live orders are ever placed.**

A fully autonomous intraday system that scans all 221 NSE F&O instruments (218 stocks + NIFTY + BANKNIFTY + SENSEX) using **only Dhan APIs**, shows top-ranked long/short/index signals every 5 seconds, and runs a **paper trader** that automatically manages option premium positions with full audit trails.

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

# 3. Start the dashboard server (read-only, localhost only)
python3 -m quantedge.dashboard

# 4. Open in your browser
open http://127.0.0.1:8080
```

The dashboard now serves the **React trading terminal** automatically from `dashboard/dist/`.

> To rebuild the UI after any changes: `cd dashboard && npm run build`

---

## 📋 What It Does

| Feature | Detail |
|---|---|
| **Instruments** | NIFTY, BANKNIFTY, SENSEX + 218 NSE F&O stocks |
| **Strategy** | Intraday CE/PE buying only |
| **Market data** | Dhan WebSocket (v2 binary) → REST fallback |
| **Signals** | Top-3 longs, top-3 shorts, up to 3 index signals every 5s |
| **Paper trader** | Auto-enters qualifying signals, trails profits, restart-safe |
| **Risk** | ₹1,000/trade · ₹5,000 daily limit · ₹20,000 index budget |
| **Dashboard** | React/TypeScript trading terminal at `127.0.0.1:8080` |
| **Updates** | SSE push (falls back to 5s REST polling) |
| **Mode** | 🔒 READ ONLY — no live orders, no broker API |

---

## 🏗 Architecture

```
Market Data (Dhan WS/REST)
        ↓
  LiveEngine (live.py)      ← 5m candle context (signals.py)
        ↓                        ↓ Mood (mood.py)
  PaperTrader (papertrader.py)  ← Option chain (option_plan.py)
        ↓
  Reporter (reporter.py)    → reports/   (JSONL + CSV + Markdown)
        ↓
  Dashboard API (dashboard.py)  → React UI (dashboard/dist/)
        ↓
  Backtesting (backtest.py) → backtesting/  (run artifacts)
```

---

## 📁 Directory Layout

```
├── quantedge/              Core Python engine
│   ├── config.py           All tunable thresholds — single source of truth
│   ├── live.py             Live signal engine + run_live() main loop
│   ├── signals.py          7-engine candle-based signal scorer
│   ├── papertrader.py      Paper trading engine with crash-safe entries
│   ├── reporter.py         Central reporting service (Phase 3)
│   ├── dashboard.py        HTTP server + 20+ REST API endpoints + SSE
│   ├── backtest.py         Walk-forward backtester + run manifests
│   ├── option_plan.py      Option contract selection + quality filters
│   ├── states.py           All state machines (23 enums)
│   └── ...
│
├── reports/                ← One master reports directory (Phase 3)
│   ├── signals/YYYY/MM/DD/ signal event logs (JSONL)
│   ├── paper-trades/       paper trade event logs (JSONL)
│   ├── daily/              daily JSON + Markdown reports
│   ├── audit/              deduplication audit events (JSONL)
│   └── schemas/            JSON schema v3.0 definitions
│
├── backtesting/            ← One master backtesting directory (Phase 3)
│   ├── catalog.json        index of all completed runs
│   ├── runs/YYYY/MM/DD/    per-run artifacts (immutable)
│   └── schemas/            run manifest schemas
│
├── dashboard/              React/TypeScript trading terminal (Phase 3)
│   ├── src/                TypeScript source
│   ├── dist/               compiled production build (served by dashboard.py)
│   └── package.json
│
├── out/                    Runtime state only (live_state.json, paper_trades.json, …)
├── tests/                  402 unit tests
└── .env                    Credentials (never committed)
```

---

## 🖥 Dashboard

### Starting the Dashboard

```bash
# Standard (port 8080)
python3 -m quantedge.dashboard

# Custom port
python3 -m quantedge.dashboard --port 9090

# Custom output directory
python3 -m quantedge.dashboard --out /path/to/out
```

Then open **http://127.0.0.1:8080** in your browser.

The server is **read-only** and **localhost-only** — it never reads credentials and never places orders.

### Pages

| Page | Description |
|---|---|
| **Overview** | P&L summary, open positions, daily limit gauge, signal dedup stats |
| **Signals** | Live LONG/SHORT/INDEX signals with option chain data |
| **Paper Trade** | Open positions, closed trades, dedup audit |
| **Risk** | Daily loss consumption gauge, risk configuration, reconciliation alerts |
| **Feed Health** | WS/REST mode, universe coverage, candle queue, stale instruments |
| **Reports** | Browse and inspect daily reports (`reports/daily/`) |
| **Backtesting** | Browse completed run artifacts (`backtesting/`) |
| **Settings** | Active configuration (read-only) |

### Real-Time Updates

The dashboard uses **Server-Sent Events (SSE)** at `/api/events` for push updates:
- Feed and signal state pushed when `live_state.json` changes
- Paper state pushed when `paper_trades.json` changes
- Automatic fall-back to 5-second REST polling if SSE is unavailable

The SSE mode indicator (`📡 SSE` / `⏱ poll`) is visible in the top status bar.

### API Endpoints

All endpoints are under `http://127.0.0.1:8080/api/v1/`:

```
GET /api/v1/overview              Dashboard summary (signals + paper + feed)
GET /api/v1/market/status         NSE session status
GET /api/v1/feed/health           WebSocket/REST feed health
GET /api/v1/signals/live          Live confirmed signals
GET /api/v1/signals/history?date= Historical signal files for a session
GET /api/v1/paper/summary         Full paper trading state
GET /api/v1/paper/positions/open  Open positions
GET /api/v1/paper/positions/closed?date=&page=  Closed trades (paginated)
GET /api/v1/paper/trades/{id}     Single trade detail
GET /api/v1/paper/entry-decisions?date=  Entry attempt log (from reports/)
GET /api/v1/risk/status           Risk metrics + daily limit status
GET /api/v1/risk/events?date=     Risk breach events (from reports/)
GET /api/v1/audit/deduplication?date=  Signal dedup audit
GET /api/v1/reports/list          Available daily reports
GET /api/v1/reports/daily?date=   Daily report JSON
GET /api/v1/reports/export?date=&format=csv  CSV export
GET /api/v1/backtest/catalog      Backtest run catalog
GET /api/v1/backtest/runs/{id}    Backtest run detail
GET /api/v1/config                Active configuration (read-only)
GET /api/v1/diagnostics           System diagnostics + reconciliation
GET /api/events                   SSE event stream
```

### Rebuilding the UI

The compiled React build in `dashboard/dist/` is served automatically. To rebuild after modifying source:

```bash
cd dashboard
npm install       # only needed once
npm run build     # compiles to dashboard/dist/
```

Requires Node.js ≥ 18 and npm.

---

## 🔧 Setup

### Prerequisites

- Python 3.11+
- Dhan HQ account with **Market Feed API** access
- Node.js 18+ (for rebuilding the dashboard only — not needed to run)

### Installation

```bash
pip install -r requirements.txt
```

### Configuration

```bash
cp .env.example .env
```

Edit `.env`:
```
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_access_token
```

Credentials are read at runtime — never committed to git.

---

## 📅 Daily Routine

### Automated (recommended)

```bash
# Start at 09:00, runs until 15:15, then exits
python3 -m quantedge --auto
```

### Manual

```bash
# Terminal 1: live scanner + paper trader (runs until 15:15)
python3 -m quantedge --live

# Terminal 2: dashboard (keep running all day)
python3 -m quantedge.dashboard
```

### Backtesting

```bash
# Download historical data (~60 days of 5m candles)
python3 -m quantedge.backtest --download

# Run backtest and save artifacts to backtesting/
python3 -m quantedge.backtest --save-run

# Run specific variant with walk-forward validation
python3 -m quantedge.backtest --walk-forward
```

### End-of-Session Reports

The daily report is **generated automatically** at the end of each live session (when `run_live()` exits at 15:15). It is saved to:
```
reports/daily/YYYY/MM/YYYY-MM-DD/daily-report.json
reports/daily/YYYY/MM/YYYY-MM-DD/daily-report.md
```

You can also generate it on-demand via the API: `GET /api/v1/reports/daily?date=YYYY-MM-DD`

---

## ⚙️ Risk Configuration

All risk parameters live in `quantedge/config.py` and are enforced at every entry:

| Parameter | Default | Description |
|---|---|---|
| `paper_max_loss_per_trade_rs` | ₹1,000 | Maximum **gross** planned risk per trade |
| `paper_max_net_risk_per_trade_rs` | 0 (disabled) | Maximum **net** risk including transaction costs (0 = use gross only) |
| `paper_max_daily_loss_rs` | ₹5,000 | Daily net loss limit (realised + unrealised); survives restarts |
| `index_position_budget_rs` | ₹20,000 | Total premium budget per index trade |
| `paper_max_positions` | 3 | Maximum concurrent open positions |
| `paper_max_trades_per_signal` | 1 | One paper trade per signal lifecycle (enforced by dedup registry) |

### Enabling Net-Risk Gate

To enforce a true ₹1,000 net-risk limit that includes ~₹60 round-trip transaction costs:

```python
# In config.py
paper_max_net_risk_per_trade_rs: float = 1_060.0
```

This rejects any trade where `gross_risk + estimated_costs > 1,060`.

---

## 🛡 Trading Integrity (Phase 3)

### Signal Deduplication

One confirmed signal lifecycle → at most one paper trade. Enforced by `ConsumedSignalRegistry`:
- Persisted atomically to `out/consumed_signals.json` (tmp → rename)
- Session-scoped: today's consumed IDs are restored on restart
- Missing signal IDs audited (never silently bypass dedup)
- Duplicate attempts counted and exposed in dashboard

### Crash-Safe Entry Protocol

Entry uses a three-phase atomic protocol:
1. **RESERVED**: entry checkpoint written to `out/entry_checkpoint_{trade_id}.json`
2. Signal marked consumed in `consumed_signals.json`
3. Position added to memory and `paper_trades.json`

On restart, `load()` recovers any uncommitted checkpoints. No position is silently lost.

### Session-Date P&L

Daily net P&L is session-scoped, not lifetime-scoped. If `paper_trades.json` is from a prior day (stale restart), the P&L offset is recorded and today's limit starts fresh at ₹0.

### Exit LTP Integrity

`close_all()` never fabricates an exit price. If no live quote is available:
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

Regime detection (COMPRESSION → EXPANSION → TREND → RANGE) adjusts weights and gates.

A signal requires **all hard gates to pass**: composite score, VWAP side, ROC, RVOL, ER, OI score, UT Bot state, engine alignment count.

---

## 📂 Reports

All signals and paper trades are written to `reports/` by the central `reporter.py`:

```
reports/
├── signals/YYYY/MM/YYYY-MM-DD/signals.jsonl      ← every confirmed signal
├── paper-trades/YYYY/MM/YYYY-MM-DD/
│   ├── trades.jsonl                               ← every paper trade event
│   ├── entry-decisions.jsonl                      ← every entry attempt + reason
│   └── risk-events.jsonl                          ← daily limit breaches
├── daily/YYYY/MM/YYYY-MM-DD/
│   ├── daily-report.json                          ← machine-readable summary
│   └── daily-report.md                            ← human-readable Markdown
└── audit/YYYY/MM/YYYY-MM-DD/deduplication.jsonl  ← signal dedup events
```

JSONL files are **append-only** (never overwritten), **idempotent** (by `event_id`), and **file-locked** for concurrency safety.

---

## 🔬 Backtesting

> ⚠️ **Data limitation**: The backtester uses underlying future candles with an **estimated option cost model**. Real option OHLC is not available from the Dhan historical API. Results are in R-multiples on the underlying future; actual premium P&L will differ due to gamma, theta, bid-ask spread, and execution slippage.

```
backtesting/
├── catalog.json               ← index of all completed runs
├── runs/YYYY/MM/DD/RUN_ID/
│   ├── manifest.json          ← run identity + data quality report
│   ├── metrics.json           ← IS/OOS performance breakdown
│   ├── trades.csv             ← all trade results
│   ├── equity-curve.csv       ← cumulative R by session
│   ├── data-quality.json      ← explicit option OHLC limitation
│   └── report.md              ← human-readable run summary
└── schemas/                   ← JSON schemas for all artifacts
```

**Only OOS (out-of-sample) performance should inform forward estimates.** A minimum of 100+ trades across varied market conditions is required before assessing strategy viability.

---

## 🧪 Tests

```bash
# Run the full test suite
python3 -m pytest tests/ -q

# Run only Phase 3 integrity tests
python3 -m pytest tests/test_phase3_integrity.py -v
```

**402 tests**, all offline (no Dhan API required):

| Test file | Coverage |
|---|---|
| `test_quantedge.py` | Signal engine, gates, regime detection |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Deduplication registry, consumed signals |
| `test_ledger_integrity.py` | Restart recovery, reconciliation |
| `test_phase_c_to_h.py` | Slippage, execution quality, trailing |
| `test_phase3_integrity.py` | Crash-safe entries, session P&L, SSE, net-risk gate, daily reports, backtesting |
| *(14 more files)* | Indices, gates, blockers, schema validation, … |

---

## 📋 Paper Trader States

| Phase | Description |
|---|---|
| `ACTIVE` | Normal trade: tracking stop (₹1,000 max risk) and target (₹1,500) |
| `TRAILING` | Target hit: stop locked, ratcheting trail engaged (₹300/step) |

Exit reasons: `STOP_HIT`, `TARGET_HIT`, `TRAIL_STOP`, `TRAIL_WEAK_EXIT`, `MARKET_CLOSE`

---

## ⚠️ Disclaimer

This is a **research and paper trading system only**.

- No live orders are placed.
- Backtested results are on simulated option prices (estimated cost model, not real OHLC).
- Over 38 sessions, stock option signals averaged −0.04R after costs. Only index signals showed positive out-of-sample returns (small sample — do not over-fit).
- Do not trade with real money until the paper trader demonstrates consistent profitability over a statistically meaningful sample.
- Past paper trading performance does not guarantee future real-money performance. Options can expire worthless. Gaps, liquidity events, and execution costs will produce larger actual losses than the simulated ₹1,000/trade stop.

---

## 🔑 Key Files

| File | Purpose |
|---|---|
| `quantedge/config.py` | All tunable thresholds — edit here, nowhere else |
| `quantedge/live.py` | Main loop: `run_live()` orchestrates engine + paper trader |
| `quantedge/papertrader.py` | Paper trading engine with crash-safe entry protocol |
| `quantedge/reporter.py` | Central reporting service (atomic JSONL writes) |
| `quantedge/dashboard.py` | HTTP server with 20+ API endpoints + SSE |
| `quantedge/signals.py` | 7-engine signal scorer |
| `quantedge/backtest.py` | Walk-forward backtester |
| `out/live_state.json` | Current live engine snapshot (overwritten every 5s) |
| `out/paper_trades.json` | Paper trading state (open positions, running P&L) |
| `out/paper_journal.csv` | Paper trade journal (all closed trades) |
| `reports/` | Central reports directory (all sessions, never deleted) |
| `backtesting/` | Backtesting run artifacts (all runs, immutable) |

---

*QuantEdge v3.0 · Phase 3 · strategy v2.1 · 402 tests*

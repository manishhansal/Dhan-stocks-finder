# QuantEdge — Institutional-Grade Intraday Options Buying Intelligence

> **Paper trading only. No live orders are ever placed. `DhanClient` is explicitly read-only.**

A fully autonomous intraday system that scans all 221 NSE F&O instruments using **only Dhan APIs**, confirms high-quality signals every 5 seconds, and runs a **paper trader** that manages option premium positions with a full audit trail from signal detection to exit.

---

## ⚡ Quick Start

```bash
git clone https://github.com/manishhansal/Dhan-stocks-finder
cd Dhan-stocks-finder
pip install -r requirements.txt

cp .env.example .env
# Edit .env: DHAN_CLIENT_ID=... DHAN_ACCESS_TOKEN=...

# Start the dashboard (read-only, localhost only)
python3 -m quantedge.dashboard
open http://127.0.0.1:8080
```

> To rebuild the React UI after source changes: `cd dashboard && npm run build`

---

## 📋 System at a Glance

| Feature | Detail |
|---|---|
| **Instruments** | NIFTY, BANKNIFTY, SENSEX + 218 NSE F&O stocks (221 total) |
| **Strategy** | Intraday CE/PE buying only — LONG → buy CE, SHORT → buy PE |
| **Market data** | Dhan WebSocket v2 (binary) → REST fallback every 5s |
| **Signal engine** | 7 engines, regime-adaptive, confirmed on 2 consecutive polls |
| **Regime classifier** | 4-state (backtest) + 10-state DetailedRegimeState (live) |
| **State machines** | 34 named enums in `states.py` (all implicit machines formalised) || **Opportunity types** | 10 classified setups per direction (sweep, VWAP reclaim, etc.) |
| **CE/PE logic** | Independent directional factors per OI state (not symmetric) |
| **Paper trader** | Scorer-ranked entry, portfolio-aware, restart-safe |
| **Starting capital** | ₹75,000 |
| **Risk per trade** | ₹1,000 gross planned (stop × qty) |
| **Daily loss limit** | ₹5,000 net (realised + unrealised) |
| **Index budget** | ₹20,000 premium per index trade |
| **Max concurrent** | 3 positions (Config.paper_max_positions) |
| **Entry quality** | Requires `ABOVE_VWAP` or `SHORT_COVERING_BLAST` when VWAP is known |
| **Quote freshness** | Stale option quote (> 30s) blocks paper entry |
| **Scorer** | 5-dimension TradeOpportunityScorer with UNCALIBRATED EV estimate |
| **Dashboard** | React/TypeScript trading terminal at `127.0.0.1:8080` |
| **Tests** | **793 pass, 1 skipped** (zero regressions) |
| **Mode** | 🔒 READ ONLY — no live orders, no broker API execution |

---

## 🏗 Architecture

```
Market Data (Dhan WS/REST)
        ↓
  LiveEngine (live.py)       ← 5m candle context (signals.py)
        ↓                        • 7 engines, regime-adaptive
        │                        • DetailedRegimeState (10 states)
        │                        • OpportunityType (10 types per direction)
        │                        • CE/PE directional factors
        ↓
  TradeOpportunityScorer     ← 5-dimension quality scoring
  (scorer.py)                   • EXECUTABLE / PROVISIONAL / UNCALIBRATED
        ↓
  PaperTrader (papertrader.py)  ← portfolio-aware ranking + 15+ entry gates
        ↓
  Reporter (reporter.py)     → reports/ (JSONL + CSV + Markdown, idempotent)
        ↓
  Dashboard API (dashboard.py)  → React UI (dashboard/dist/)
        ↓
  Backtesting (backtest.py)  → backtesting/ (rolling walk-forward, 4 cost scenarios)
```

---

## 📁 Directory Layout

```
├── quantedge/
│   ├── config.py           All tunable thresholds — single source of truth
│   ├── live.py             Live signal engine + run_live() main loop
│   ├── signals.py          7-engine scorer + DetailedRegime + OpportunityType
│   ├── scorer.py           TradeOpportunityScorer (5 dimensions, EV model)
│   ├── papertrader.py      Paper trader — crash-safe, portfolio-aware
│   ├── reporter.py         Central reporting (atomic JSONL, idempotent)
│   ├── dashboard.py        HTTP server + 20+ REST endpoints + SSE
│   ├── backtest.py         Walk-forward backtester + rolling windows
│   ├── option_plan.py      Option contract selection + quality filters
│   ├── states.py           All state machines (30 enums)
│   └── ...
│
├── reports/
│   ├── signals/YYYY/MM/DD/signals.jsonl       confirmed signal events
│   ├── paper-trades/YYYY/MM/DD/
│   │   ├── trades.jsonl                       paper trade events (OPENED/CLOSED)
│   │   ├── entry-decisions.jsonl              every attempt + rejection reason
│   │   ├── rejection-summary.json             session rejection analytics
│   │   └── risk-events.jsonl                  daily limit breaches
│   ├── daily/YYYY/MM/DD/
│   │   ├── daily-report.json                  machine-readable summary
│   │   └── daily-report.md                    human-readable Markdown
│   ├── audit/YYYY/MM/DD/deduplication.jsonl   dedup audit events
│   └── schemas/                               JSON schema v3.0 definitions
│
├── backtesting/
│   ├── runs/YYYY/MM/DD/RUN_ID/
│   │   ├── manifest.json         variant + data quality status
│   │   ├── metrics.json          IS/OOS performance metrics
│   │   ├── trades.csv            all simulated trades
│   │   ├── data-quality.json     INDICATIVE_ONLY label + limitations
│   │   └── report.md
│   └── schemas/
│
├── dashboard/              React/TypeScript trading terminal
├── scripts/                Analysis scripts (backtest, counterfactuals, missed signals)
├── tests/                  793 tests across 26 test files
└── .env                    Credentials (never committed)
```

---

## 🆕 What's New (Phases 1–6)

### Phase 1 — Critical Defect Fixes
- **Stale option quote blocks paper entry** — was: logged but allowed. Now: hard rejection with `STALE_QUOTE` audit event. Signal_id NOT consumed on rejection (retryable).
- **Config.paper_max_positions wired** — was: hardcoded constant ignored Config. Now: passed explicitly to PaperTrader.load().
- **Backtest feature cache Config-keyed** — was: date+universe size only (silent stale reuse on param changes). Now: 8-char MD5 of all signal-extraction Config fields in filename.
- **walk_forward_validate() fixed** — was: `KeyError: 'net_r'` for any non-empty OOS period. Now: correctly reads `r` and `cost_r` columns from run_variant() output.
- **Stop cooldown durations moved to Config** — `paper_cooldown_stop_min=25`, `paper_cooldown_trail_min=15`, `paper_cooldown_target_min=15`.

### Phase 2 — Signal Intelligence
- **DetailedRegimeState (10 states)**: STRONG_BULLISH, STRONG_BEARISH, WEAK_BULLISH, WEAK_BEARISH, SIDEWAYS, COMPRESSION, EXPANSION, HIGH_VOLATILITY, OPENING_RANGE, FAILED_BREAKOUT. Computed additively in `analyze()` — backward-compatible with the 4-state RegimeState used in backtester.
- **OpportunityType (10 types per direction)**: LIQUIDITY_SWEEP_REVERSAL, OPENING_RANGE_BREAKOUT, VWAP_RECLAIM, VWAP_REJECTION, PULLBACK_CONTINUATION, FAILED_BREAKOUT_REVERSAL, VOLATILITY_EXPANSION, MOMENTUM_ACCELERATION, TREND_CONTINUATION, UNCLASSIFIED. Independently classified for CE (LONG) and PE (SHORT).
- **CE/PE independent directional factor**: `_directional_factor()` assigns OI-state-specific quality scores independently for CE buyers vs PE buyers. SHORT_COVERING = +1.0 for CE buyers; LONG_UNWINDING = +1.0 for PE buyers. Tables are intentionally asymmetric.
- **OI multi-timeframe**: Eval now tracks `oi_1m_chg_pct`, `oi_5m_chg_pct`, `oi_acc` (acceleration) from live snapshot history.
- **opt["entry"] refresh**: When live option_ltp > opt["entry"] × 1.02, the paper entry fill uses a current price estimate (live_ltp + half-spread), capped at 1.20× original ask.
- **plan_time stored**: option dict now carries `plan_time` ISO timestamp enabling stale-ask detection.
- **SignalSourceType**: FORMING_CANDLE (live engine) vs CLOSED_CANDLE (5m scanner).

### Phase 3 — Opportunity Selection
- **TradeOpportunityScorer** (`quantedge/scorer.py`): 5 independent quality dimensions (0–100 each):
  - Underlying directional edge (25%)
  - Market confirmation — regime + mood (20%)
  - Option demand and quality — VWAP, spread, OI, freshness (25%)
  - Execution quality — quote age, stop vs spread ratio (15%)
  - Entry timing + R/R — opportunity type bonus (15%)
- **Verdicts**: EXECUTABLE / PROVISIONAL / UNCALIBRATED / DATA_DEGRADED / REJECTED
- **UNCALIBRATED EV model**: EV = P(win_proxy) × avg_win − P(loss_proxy) × avg_loss. P(win) is a heuristic; explicitly labelled UNCALIBRATED.
- **Portfolio-aware selection**: `paper_max_per_underlying=1` prevents double-stacking the same stock/index. `paper_max_long_positions` / `paper_max_short_positions` cap direction concentration (0 = disabled).
- **DATA_DEGRADED excluded from ranked candidates** — prevents stale-quote signals from occupying a slot that could go to a fresh signal.
- **Mood score** passed from live engine → paper trader → scorer for market_confirmation dimension.

### Phase 4 — Backtesting Improvements
- **`summarize_extended()`**: 4 execution-cost scenarios (optimistic 0.5×, base 1×, conservative 1.5×, stress 2×), Sharpe, Sortino, max drawdown in R, max consecutive losses, CE/PE breakdown, INDEX/STOCK breakdown, time-of-day breakdown.
- **`rolling_walk_forward()`**: Multiple IS/OOS windows (configurable window/step/oos sessions). Pools all OOS trades for aggregate performance across regimes. Graceful error handling when frames are missing.
- **Helper metrics**: `_sharpe()`, `_sortino()`, `_max_drawdown()`, `_max_consecutive_losses()`.
- All backtest results labelled **`INDICATIVE_ONLY`** — futures-based simulation, not option-level.

### Phase 5 — Reporting & Audit Trail
- **Signal events wired**: `write_signal_event()` called on CONFIRMED (when option attached) and FADED (when dropped from active).
- **Trade events wired**: `write_paper_trade_event()` called on OPENED and CLOSED.
- **Entry decisions wired**: `write_entry_decision()` called on every OPENED trade.
- **Rejection analytics**: `write_rejection_summary()` aggregates rejections by reason/symbol/side → `rejection-summary.json` at session end.
- All reporter writes are **idempotent** (by `event_id`), **append-only**, and **file-locked**.

### Phase 6 — Production Hardening
- 33 new tests covering: restart recovery, capital invariant, signal registry session guard, stale feed, WS fallback, daily limit kill-switch, aggregate risk cap, session-end close, hard-exit timing, stock-disabled mode, configuration consistency, reconciliation.
- Verified: **no live trading code paths exist** — DhanClient has no order endpoints.

### State Machine Formalization

All implicit state machines identified and promoted to named, documented enums.
`states.py` now contains **34 enums** (up from 30); every transition rule is documented inline.

**Backend — 4 new enums:**

- **`BackoffState`** (`ws_feed.py`) — Names the three states encoded in `DhanFeed._backoff_s`:
  `INITIAL` (2 s reset on success), `BACKING_OFF` (doubles on each failure), `MAX_BACKOFF` (60 s cap).
  Module constants `_WS_BACKOFF_INITIAL_S` / `_WS_BACKOFF_MAX_S` replace the two magic numbers in
  `_connect_loop`. New `backoff_state` property makes the state observable.

- **`QuoteFreshnessState`** (`live.py`) — Names the per-instrument
  `NEVER_RECEIVED` / `FRESH` / `STALE` state previously encoded as an inline dict-membership
  + timestamp-delta in `to_json()`. Now computed by `LiveEngine._quote_freshness_state(sym, now)`.
  Module constant `_QUOTE_STALE_S = 20.0` replaces the hardcoded literal.

- **`EmptyScanState`** (`scanner.py`) — Names the `SCANNING_NORMALLY` / `HOLIDAY_SUSPECTED` states
  driven by the `empty_scans` counter. `_empty_scan_state(n)` replaces the bare
  `>= _HOLIDAY_SCAN_THRESHOLD` comparison in the main loop.

- **`PendingSignalState`** (`papertrader.py`) — Names the four lifecycle states of signals waiting
  for an option plan: `AWAITING_OPTION` (keep in dict), `ENTERED`, `TIMED_OUT`,
  `FADED_BEFORE_OPT` (all three remove from dict).
  `PaperTrader._pending_signal_state(key, now, active)` mirrors `_cooldown_state` in structure.
  `_update_pending()` iterates by named state instead of cascading `if sig is None / if sig.option is None`.

**Frontend — 2 explicit state types:**

- **`SseConnectionState`** (`useApi.ts`) — 4-state union
  (`polling_fallback | connecting | connected | retrying`) replaces two independent `useState`
  variables (`connected: boolean` + `mode: 'sse' | 'polling'`) and an unnamed `useRef` error
  counter. Named constant `SSE_MAX_RETRIES = 3` replaces the hardcoded `>= 3` threshold.
  Existing callers are unchanged — `connected` and `mode` are still returned as
  backward-compatible derived fields.

- **`RunDetailState`** (`Backtest.tsx`) — Discriminated union
  (`idle | loading | loaded | error`) replaces three independent `useState` variables (`detail`,
  `loading`, plus the overloaded `detail === null` ambiguity). `runState.detail` is only
  accessible in the `loaded` branch — the TypeScript compiler now enforces the guard.

### Blocker Fixes (post-Phase 6)

**FIX-1: Paper profit target now uses signal T1**
- `_open()` sets `profit_target_px = opt["t1"]` (the delta-projected target from the option plan).
- `profit_target_rs` is derived as `(T1 − entry) × qty`, so the trailing stop activates at the correct profit level.
- **Before:** entry=50, T1=60, lot=100 → paper target was `50 + 1500/100 = 65` (60% beyond the signal's intent).
- **After:** paper target is `60` — exactly what the signal planned.
- Automatic fallback to fixed-Rs target when T1 is missing, ≤ entry, > 5× entry, or < 1.5% move.
- `Config.paper_use_signal_t1_target = False` restores the legacy fixed-Rs behaviour.

**FIX-2: SESSION_MIN now from cfg.session_open**
- `build_ctx()` and `scan_times()` previously hard-coded `09:15` and `09:20`. Both now read from `cfg.session_open` and `cfg.first_signal_bars`. Changing the session open time in Config now propagates everywhere.

**FIX-3: Dead Config fields removed**
- `paper_max_trades_per_signal` and `paper_allow_same_signal_reentry` were defined but never read by any code path. Removed. `ConsumedSignalRegistry` already enforces the described semantics.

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

Verdicts:
- `EXECUTABLE` — score ≥ 60, option quality ≥ 25, fresh quote
- `PROVISIONAL` — passes most checks, minor caveats
- `DATA_DEGRADED` — stale option quote; excluded from ranked list
- `UNCALIBRATED` — insufficient quality score

---

## ⚙️ Risk Configuration

All parameters in `quantedge/config.py` — one authoritative source.

| Parameter | Default | Description |
|---|---|---|
| `paper_max_loss_per_trade_rs` | **₹1,000** | Maximum gross planned risk per trade |
| `paper_max_net_risk_per_trade_rs` | 0 (disabled) | Net risk gate: gross + costs |
| `paper_max_daily_loss_rs` | **₹5,000** | Daily net loss limit — kills all positions |
| `index_position_budget_rs` | **₹20,000** | Premium budget per index trade |
| `paper_max_positions` | **3** | Maximum concurrent open positions (Config.paper_max_positions) |
| `paper_max_per_underlying` | **1** | Prevent double-stacking same stock/index |
| `paper_max_quote_age_s` | **30s** | Stale quote threshold — older quotes reject entry |
| `paper_require_opt_quality` | **True** | Require `ABOVE_VWAP` or `SC_BLAST` |
| `paper_use_signal_t1_target` | **True** | Use opt["t1"] as profit target (aligns paper P&L with signal intent) |
| `paper_cooldown_stop_min` | **25 min** | Cooldown after STOP_HIT |
| `paper_cooldown_trail_min` | **15 min** | Cooldown after TRAIL_STOP |
| `paper_cooldown_target_min` | **15 min** | Cooldown after TARGET_HIT |

---

## 📈 Paper Trader States

| Phase | Description |
|---|---|
| `ACTIVE` | Normal trade: stop (≤₹1,000 gross risk) + target (₹1,500) |
| `TRAILING` | Target hit with strong signal: stop locked, ₹300/step ratchet trail |

Exit reasons: `STOP_HIT`, `TARGET_HIT`, `TRAIL_STOP`, `TRAIL_WEAK_EXIT`, `MARKET_CLOSE`

Entry rejection reasons (all audited in `entry-decisions.jsonl`):
`SIGNAL_ALREADY_TRADED`, `STALE_QUOTE`, `NO_OPT_QUALITY`, `BUYER_TRAP`,
`RISK_BUDGET_EXCEEDED`, `NET_RISK_BUDGET_EXCEEDED`, `DAILY_LOSS_LIMIT`,
`INSUFFICIENT_CAPITAL`, `STOP_TOO_TIGHT`, `ZERO_LOTS_AFFORDABLE`,
`MAX_POSITIONS_REACHED`, `AFTER_LAST_ENTRY`, `AGGREGATE_RISK_CAP`.

---

## 🛡 Trading Integrity

### Signal Deduplication
One signal lifecycle → at most one paper trade. Persisted atomically to `out/consumed_signals.json`. Session-scoped with cross-session guard.

### Crash-Safe Entry Protocol
Three-phase atomic: create position → write entry checkpoint → consume signal_id → write paper_trades.json → clean up checkpoint. `PaperTrader.load()` recovers uncommitted checkpoints on restart.

### Quote Freshness
Option LTP timestamps tracked per security_id. `quote_age_s > paper_max_quote_age_s` → hard rejection with `STALE_QUOTE` reason. Stale rejections do not consume the signal_id.

### Portfolio Concentration
`paper_max_per_underlying=1` prevents opening a second position on the same stock/index. Direction limits configurable via `paper_max_long_positions` / `paper_max_short_positions`.

### Reconciliation
`PaperTrader.reconcile()` checks capital invariant, journal vs memory trade count, and duplicate trade IDs. Called at startup and session end. Result surfaced in dashboard.

---

## 🔬 Backtesting

> ⚠️ **Data limitation**: Futures-based simulation with estimated option costs. Real option OHLC is not available from Dhan historical API. All results labelled **`INDICATIVE_ONLY`**.

**Latest run (42 sessions, Oct–Dec 2026):**

| Segment | OOS Trades | Win Rate | Net R/trade | Total R |
|---|---|---|---|---|
| All (stocks + index) | 1,050 | 43% | −0.030R | −31.9R |
| **Index only ★** | **32** | **66%** | **+0.207R** | **+6.6R** |
| Stocks only | 1,018 | 42% | −0.038R | −38.5R |

**Recommendation**: run with `stock_signals = False` until stock signals show positive OOS expectancy over ≥ 100 sessions.

**New backtesting functions:**
```bash
# Download 60-day candle history
python3 -m quantedge.backtest --download

# Standard walk-forward (60/40 IS/OOS split)
python3 -m quantedge.backtest

# Extended summary with 4 cost scenarios + CE/PE/time-of-day breakdowns
# (available programmatically via summarize_extended())

# Rolling walk-forward with multiple windows
# (available programmatically via rolling_walk_forward())
```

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
| **Risk** | Daily loss gauge, risk config, reconciliation alerts |
| **Feed Health** | WS/REST mode, universe coverage, candle queue |
| **Reports** | Daily reports, rejection analytics |
| **Backtesting** | Run catalog with INDICATIVE_ONLY warnings |
| **Settings** | Active configuration (read-only) |

### Real-Time Updates
Server-Sent Events at `/api/events` with `overview` and `paper` event types. Falls back to 5s REST polling if SSE unavailable.

---

## 📅 Daily Routine

```bash
# Automated (starts 09:00, runs until 15:15)
python3 -m quantedge --auto

# Manual (two terminals)
python3 -m quantedge --live       # scanner + paper trader
python3 -m quantedge.dashboard    # dashboard
```

At **15:15**, the live engine:
1. Closes all open paper positions
2. Generates `reports/daily/YYYY/MM/DD/daily-report.json` and `.md`
3. Writes `reports/paper-trades/YYYY/MM/DD/rejection-summary.json`

---

## 🧪 Tests

```bash
# Full test suite (no live server needed)
python3 -m pytest tests/ -q

# Single phase
python3 -m pytest tests/test_phase1_fixes.py -v
python3 -m pytest tests/test_phase2_signal_intelligence.py -v
python3 -m pytest tests/test_phase3_opportunity_selection.py -v
python3 -m pytest tests/test_phase4_backtesting.py -v
python3 -m pytest tests/test_phase5_reporting.py -v
python3 -m pytest tests/test_phase6_production_hardening.py -v

# API contract tests (requires dashboard on :8080)
python3 -m pytest tests/test_api_contract.py -v
```

**793 pass, 1 skipped** across 26 test files.

| Test file | What it covers |
|---|---|
| `test_blocker_fixes.py` | Signal T1 target, session_open from cfg, dead field removal |
| `test_phase1_fixes.py` | Stale quote rejection, max_positions wiring, cache fingerprint, _fvs columns, cooldowns |
| `test_phase2_signal_intelligence.py` | 10-state regime, 10 opportunity types, CE/PE directional factors, OI multi-timeframe |
| `test_phase3_opportunity_selection.py` | Scorer dimensions, EV model, portfolio gates, mood score |
| `test_phase4_backtesting.py` | Sharpe, Sortino, drawdown, rolling walk-forward, cost scenarios |
| `test_phase5_reporting.py` | Signal events, trade events, rejection analytics, idempotency |
| `test_phase6_production_hardening.py` | Restart recovery, feed failure, kill-switch, no live trading |
| `test_quantedge.py` | 7 engines, regime detection, UT Bot, ZLEMA |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Dedup registry, session guard, crash recovery |
| `test_ledger_integrity.py` | Restart recovery, reconciliation, capital invariant |
| `test_opt_quality_gate.py` | ABOVE_VWAP / SC_BLAST gate: 24 deterministic tests |
| `test_api_contract.py` | 131 live API contract tests (25 endpoints) |
| *(12 more files)* | Indices, gates, blockers, schema validation, WS feed, … |

---

## 🔑 Key Files

| File | Purpose |
|---|---|
| `quantedge/config.py` | All tunable thresholds — single source of truth |
| `quantedge/live.py` | Main loop: `run_live()` orchestrates engine + paper trader |
| `quantedge/signals.py` | 7-engine scorer + DetailedRegime + OpportunityType + CE/PE factors |
| `quantedge/scorer.py` | TradeOpportunityScorer — 5 dimensions, EV model, verdicts |
| `quantedge/papertrader.py` | Paper trader — crash-safe, portfolio-aware, scorer-ranked |
| `quantedge/reporter.py` | Central reporting (atomic JSONL, idempotent, file-locked) |
| `quantedge/dashboard.py` | HTTP server: 20+ API endpoints + SSE |
| `quantedge/backtest.py` | Walk-forward backtester, rolling windows, extended metrics |
| `quantedge/option_plan.py` | Option selection: VWAP trap, OI quality, delta targeting |
| `quantedge/states.py` | All state machines (34 enums, all transitions documented) |
| `reports/audits/` | Full system audit: MASTER_SYSTEM_AUDIT.md, 10 audit documents |

---

## ⚠️ Disclaimer

This is a **research and paper trading system only**.

- No live orders are placed. `DhanClient` has no order endpoints and is explicitly documented as read-only.
- All backtest metrics are `INDICATIVE_ONLY` — futures-based simulation with an estimated option cost model. Real option OHLC is not available from the Dhan historical API.
- The `TradeOpportunityScorer` EV model is `UNCALIBRATED`. No historical validation has been performed. `calibration_note = "UNCALIBRATED — no historical validation yet"` on all scorer outputs.
- Over 42 OOS sessions, only index signals showed positive expectancy (+0.207R/trade). Stock signals are negative (−0.038R/trade). Do not trade stocks live.
- Do not trade real money until the paper trader demonstrates consistent profitability over a statistically meaningful sample (≥ 100 sessions, ≥ 2,000 filled trades, positive net expectancy after all costs).

---

*QuantEdge · strategy v2.1 · Phases 1–6 + blocker fixes + state machine formalization · **793 tests** · 34 named state enums*

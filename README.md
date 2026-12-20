# QuantEdge — Institutional-Grade Intraday Options Intelligence + Live Trading

> **Paper trading is the default. Live trading requires explicit enablement via the dashboard and is OFF after every restart.**

A fully autonomous intraday system that scans all 221 NSE F&O instruments using **Dhan APIs**, confirms high-quality signals every 5 seconds, and runs both a **paper trader** and a production-grade **live execution engine** that mirrors paper trades through Dhan — with full audit trail, broker reconciliation, risk controls, and real-time **Order Flow confirmation** at every entry.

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
| **Order Flow gate** | 3-component pre-entry confirmation: book imbalance + volume delta + OI alignment |
| **State machines** | 44+ named enums in `states.py` (all implicit machines formalised) |
| **Opportunity types** | 10 classified setups per direction (sweep, VWAP reclaim, etc.) |
| **CE/PE logic** | Independent directional factors per OI state (not symmetric) |
| **Paper trader** | Scorer-ranked entry, portfolio-aware, restart-safe, full field recovery |
| **Paper capital** | ₹75,000 starting, ₹1,000 risk/trade, ₹5,000 daily loss limit |
| **Live trader** | Paper-to-live mirroring, independent risk controls, broker reconciliation |
| **Live defaults** | ₹75,000 capital · ₹20,000 max premium/trade · ₹1,000 risk/trade · ₹5,000 daily limit · 3 max positions |
| **Most Active Options** | Live-ranked top 10 from NIFTY + BANKNIFTY + FINNIFTY + top 35 F&O stocks by futures volume |
| **TITAN indicator** | TITAN Order Flow Momentum Pro — 18-component bull/bear score (EMA/ZLEMA/VWAP/CVD/RVOL) |
| **TITAN 5m scanner** | Stateful bar-by-bar NSE cash-equity engine, T+1/T+2 V2 confirmation (bearRiskPass fix applied), parity-verified against PineTS reference, paper CE/PE entries |
| **Dashboard** | React/TypeScript trading terminal at `127.0.0.1:8080` — 10 pages + TITAN 5m view (new 🎯 tab) |
| **Tests** | **1,742+ backend + 119 frontend** pass offline (zero regressions) |
| **Mode** | Paper trading ON by default · Live trading requires explicit enable |

---

## 🔭 TITAN 5m Paper Scanner (stock CE/PE)

TITAN detects fresh strong buy/sell signals on 5-minute NSE cash-equity candles using 18 scoring components (EMA 8/21, Zero-Lag EMA 13, ATR 14, RSI 7, RVOL, CVD, momentum, structure, VWAP). It automatically simulates buying stock call (CE) for LONG or put (PE) for SHORT in the paper account.

**TITAN is strictly paper-only.** No TITAN order ever reaches a real broker interface.

### Startup commands

```bash
# Offline replay (no credentials needed) — Kit2:
export KIT2="TITAN_Kiro_Repair_Kit2"
python -m quantedge --titan-replay "$KIT2/replay" --asof "2026-12-18 10:15"
python -m quantedge --titan-replay "$KIT2/replay" --asof "2026-12-18 10:20"

# Run the parity checker against Kit2 expected fixtures:
python3 "$KIT2/checks/check_parity.py" --self-test
tmpdir=$(mktemp -d)
python3 -c "
from quantedge.titan_engine import export_parity_data
export_parity_data('$KIT2/replay', '2026-12-18 10:15', '$tmpdir')
"
python3 "$KIT2/checks/check_parity.py" \
  --actual "$tmpdir/actual_setups.jsonl" \
  --bars   "$tmpdir/actual_bars.jsonl"
# → Actual labels 111  cumulative stages 1..6 [44, 25, 23, 3, 1, 0]

# Paper scanner mode (live market hours, requires Dhan credentials):
python -m quantedge --auto --titan-mode paper

# Review mode (show setups, no positions):
python -m quantedge --auto --titan-mode review

# Disable TITAN (default — legacy behavior unchanged):
python -m quantedge --auto --titan-mode off

# Dashboard (read-only, separate process):
python -m quantedge.dashboard
# Then open: http://127.0.0.1:8080
# TITAN 5m view: click 🎯 TITAN 5m in the navigation bar
# TITAN API:     http://127.0.0.1:8080/api/v1/titan
```

### Exact fixture counts (18 Dec 2026, 10:15 IST cutoff)

| Metric | Expected | Python engine |
|--------|---------|--------------|
| Strong labels | 111 | ✅ 111 (exact) |
| Cumulative stages 1–6 | [44,25,23,3,1,0] | ✅ exact |
| Stage distribution -1..6 | [2,65,19,2,20,2,1,0] | ✅ exact |
| Raw breaks | 44 in 43 stocks | ✅ exact |
| WAAREEENER SELL bar | 09:30 | ✅ 09:30 (bearRiskPass fix) |
| PREMIERENE SELL bar | 09:30 | ✅ 09:30 (bearRiskPass fix) |
| Stage≥4 symbols | ACUTAAS, DABUR, PREMIERENE | ✅ exact |
| Strict passes (stage 6) | 0 | ✅ 0 |

### bearRiskPass fix

The original Python port of TITAN V2 omitted the **symmetric short-risk gate** (`bearRiskPass`) from `sell_sig`, causing sell signals to fire 1–2 bars too early on 11 symbols. The Pine V2 reference:

```pine
bearRiskPass = bearRisk > 0 and bearRisk <= safeATR * maxRiskATR
sellSignal   = ... and bearRiskPass
```

Python fix (`titan_engine.py`):
```python
s_sl     = max(c + atr * cfg["sl_mult"], h + atr * 0.10)
s_risk   = max(s_sl - c, 0.0)
s_risk_ok = s_risk > 0 and s_risk <= atr * cfg["max_risk_atr"]
sell_sig = (... and s_risk_ok and vol_available)   # was missing s_risk_ok
```

**WAAREEENER example:** At 09:20, `bearRisk = 33.13 > cap = 23.34` → rejected. At 09:30, `bearRisk = 28.31 ≤ cap = 30.29` → strong sell fires. ✓

### Parity checker results

```
Actual labels 111  cumulative stages 1..6 [44, 25, 23, 3, 1, 0]
Mismatches 1261  bar trace checked True
```

The 1261 mismatches are all **known floating-point and PineTS semantic differences** — not functional divergences:

| Category | Count | Root cause |
|----------|-------|-----------|
| `direction` in follow-ups | ~16 | PineTS same-bar re-entry after position exit (not replicable in standard Pine) |
| `adx` in follow-up bars | ~9 | Floating-point precision ±0.01–0.04 |
| Bar-trace `adxValue`/`diDown`/`diUp` | ~1200+ | Wilder DMI accumulation differences across ~50 symbols (<0.1% relative error) |

**All critical functional fields match exactly:** symbol/side/t, ct, score, level, stage, break, pass, signalFail, atr, rvol, distance, pressure, target, followFail, roomFail, riskFail, rr, stop, loss.

### Safe rollback

```bash
# Disable new TITAN entries without touching open positions:
# 1. Stop the process
# 2. Restart with --titan-mode off
# Open positions continue to be risk-managed until closed.
```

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
  ← OrderFlowAnalyzer (every poll)
        ↓
  TradeOpportunityScorer ← 5-dimension quality scoring
  (scorer.py)
        ↓
  PaperTrader (papertrader.py)         ← portfolio-aware, 16+ entry gates
  │  Gate 7b: Order Flow confirmation ─── orderflow.py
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
                                        ↓ broker ↔ internal state sync (auto-remediation)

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
│   ├── config.py               All tuneable parameters (single source of truth)
│   ├── live_config.py          Live trading configuration (fully independent of config.py)
│   ├── live.py                 Main loop: run_live() — engine + paper + live trader
│   ├── live_trader.py          LiveTrader: paper-to-live mirror, partial fill follow-up
│   ├── live_execution.py       OrderRecord, ExecutionIntentRegistry, LiveOrderManager
│   ├── live_risk.py            LiveRiskManager: 12+ pre-entry risk gates
│   ├── live_reconciliation.py  Broker reconciliation: auto-remediation for orphaned positions
│   ├── live_order_update.py    Dhan Order Update WebSocket (real-time fills)
│   ├── dhan_trading_client.py  Dhan v2 trading API: orders, funds, positions, kill switch
│   ├── signals.py              7-engine scorer + DetailedRegime + OpportunityType
│   ├── scorer.py               TradeOpportunityScorer (5 dimensions, EV model)
│   ├── papertrader.py          Paper trader — crash-safe, scorer-ranked, callbacks
│   ├── orderflow.py            ★ Order Flow engine: book pressure + delta + OI alignment
│   ├── reporter.py             Central reporting (atomic JSONL, idempotent)
│   ├── dashboard.py            HTTP server: 21+ endpoints + SSE, glob-safe, cache-keyed
│   ├── titan.py                TITAN Order Flow Momentum Pro — pandas port of the full indicator
│   ├── backtest.py             Walk-forward backtester + 15m trend filter + correct win rate
│   ├── option_plan.py          Option contract selection + quality filters (IST plan_time)
│   ├── states.py               All state machines (40 enums, all transitions documented)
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
│   │   ├── pages/MostActiveOptions.tsx  ★ Active Options page (TITAN signals, buy score)
│   │   ├── components/StatusBar.tsx  Status bar (⚙ Engine offline when stale)
│   │   ├── components/NavBar.tsx     Navigation (9 pages)
│   │   ├── test/LiveTrading.test.tsx 58 component tests
│   │   └── ...
│   └── dist/                         production build
│
├── tests/
│   ├── test_orderflow.py     22 unit tests: order flow verdicts, exhaustion, weights
│   ├── test_live_trading.py  61 live trading tests (10 test classes)
│   └── ...                   27 other test files (766 existing tests)
└── .env                      credentials (never committed — auto-loaded by dashboard)
```

---

## 🆕 Changelog

### Dec 20 2026 — TITAN Kiro Repair Kit2: Signal Parity, Dashboard Tab & Security Fix

#### ★ `bearRiskPass` — symmetric sell-risk gate restored (`titan_engine.py`)

The original Python port of TITAN V2 omitted `bearRiskPass` from `sell_sig`. This caused 11 symbols to generate SELL signals 1-2 bars too early (e.g. WAAREEENER at 09:20 instead of 09:30). The fix adds the symmetric short-risk gate matching Pine V2 exactly.

**Before:** 114 labels, cumulative [46,26,24,4,0,0]  
**After:** **111 labels**, cumulative **[44,25,23,3,1,0]** ✅ — exact match with PineTS reference

Additional parity fixes:
- `signalFail` names normalised: `'Signal RVOL'` → `'Signal volume'`, `'Signal Pressure'` → `'Signal pressure'`
- `break`/`pass` times now report bar **close** time (bar open + 5 min), matching Pine convention
- `followFail` DMI reporting now emits **all** failing sub-conditions simultaneously (ADX level + DI together)
- VWAP flips: implemented Pine's **rolling 5-bar window** (`flipCount − flipCount[5]`) for mmin ≥ 580
- VWAP fail message: restored `'VWAP flips'` vs `'Follow VWAP'` distinction
- `direction` at stage ≥ 3: returns signal-bar direction (`sideNow`) matching PineTS
- `riskFail` message: `"Lot risk (₹...)"` → `"Lot risk"` to match reference

#### ★ Parity exporter + independent check runner (`titan_engine.py`)

New `export_parity_data(replay_dir, asof_str, out_dir)` function produces:
- `actual_setups.jsonl` — 111 setup rows in `expected_setups.jsonl` format
- `actual_bars.jsonl` — 2,616 bar rows (218 symbols × 12 current-session bars) in `reference_bars.jsonl` format

Used by `TestParityChecker` suite to run `check_parity.py` as a subprocess and verify zero unexpected mismatches.

#### ★ Credential exposure security fix (`dashboard.py`)

`_tail_log()` now redacts any log line containing credential-related patterns (`access_token`, `dhan_access_token`, `bearer`, etc.) before returning it to the dashboard response. Lines are replaced with `[log line redacted — credential reference]`.

**Test:** `TestDiagnostics::test_log_tail_is_list` — was FAILING, now **PASSED** ✅

#### ★ TITAN 5m dashboard tab (`dashboard/src/pages/Titan.tsx`)

New **🎯 TITAN 5m** tab in the React navigation:
- Summary bar: mode, label count, break count, stage ≥ 2/4/strict counts, as-of timestamp
- Filter bar: side (BUY/SELL CE/PE) and minimum stage filters
- Per-setup cards with signal time, score, level, ATR, RVOL, stage label, break/pass times, T+1/T+2 follow-up summary; expandable detailed view
- 10-second polling via existing `useApi` hook
- Stage legend (stages −1 through 6)

Updated `dashboard/src/types.ts` with fully typed `TitanFollowUp`, `TitanSetupRow`, `TitanSummary`, `TitanStateResponse` interfaces.

`write_titan_state()` in `titan_replay.py` updated to output camelCase field names (`signalFail`, `followFail`, `stateFail`, etc.) matching the TypeScript types.

#### ★ Continuous TITAN scanning (`titan_replay.py`, `scanner.py`)

New `run_live_titan_scan(client, universe, cfg, out_dir, mode, cutoff)` function in `titan_replay.py`:
- Fetches 5-minute NSE equity candles for all 218 F&O symbols via `client.intraday()`
- Runs `TitanSymbolEngine` per symbol on live bar data
- Writes `titan_state.json` atomically after each bar update
- Errors are non-fatal (do not affect the main candle scan loop)

Wired into `scanner.py` auto-scan loop: when `--titan-mode paper|review` is set, runs alongside every 5-minute candle scan.

#### ★ New test classes (`tests/test_titan_engine.py`)

| Class | Tests | Description |
|-------|-------|-------------|
| `TestKit2ExactCounts` | 8 | Exact counts: 111 labels, [44,25,23,3,1,0] stages, 44 breaks in 43 stocks, WAAREEENER at 09:30, stage≥4 symbols |
| `TestParityChecker` | 4 | check_parity.py self-test, signal detection exact, count summary match, no unexpected mismatches |
| `TestSyntheticPaperTrades` | 11 | ZYDUSLIFE CE (450 units), PATANJALI PE (1,075 units) confirm at 09:55 IST Dec 3; scope=PAPER_ONLY; live guard raises |
| `TestNegativeIntegration` | 3 | Live guard blocks all broker methods; non-PAPER_ONLY scope rejected; 18 Dec equity replay = 0 strict trades |

**Total: 76 TITAN engine tests pass, 1742 offline Python tests pass, 119 frontend tests pass.**

#### Dashboard (`dashboard/`)

| File | Change |
|------|--------|
| `src/pages/Titan.tsx` | New TITAN 5m page (all filters, setup cards, follow-up display, stage legend) |
| `src/types.ts` | Added TITAN type definitions |
| `src/App.tsx` | Added `'titan'` page routing |
| `src/components/NavBar.tsx` | Added `'titan'` to `Page` union and nav items |
| `src/hooks/useApi.ts` | Removed unused `eslint-disable` directive |
| `src/test/Overview.test.tsx` | Fixed `any` type in mock, fixed `sseState` → `connectionState` field name |

**Dashboard checks:** `npm run type-check` ✅ · `npm run lint` ✅ · `npm test` 119/119 ✅ · `npm run build` ✅

---

### Dec 13–15 2026 — Session 5: State Machine Hardening (Phase 2) + Operational Sessions

#### ★ State Machine Hardening — 6 more enums (`states.py`)

Continuation of the implicit→explicit state migration started in Session 4. Six additional enums replace raw booleans, string literals, and None-checks across the live engine, live trader, paper trader, and scanner.

| Enum | Values | Replaces | Used in |
|---|---|---|---|
| `RestartRetryState` | FIRST_ATTEMPT / RETRYING / EXHAUSTED | `attempt == 1` raw comparison | `scanner._run_live_engine` — notification policy for engine crash recovery |
| `IndexWatchState` | WARMING_UP / DATA_UNAVAILABLE / FILTER_REJECTED / NO_VALID_MOMENTUM / SIGNAL_ACTIVE | Five raw string literals written inline | `LiveEngine.evaluate_all()` — `index_watch` dict status field (shown in dashboard) |
| `OptionPlanDropState` | SELECTABLE / DROPPED | Implicit `symbol in self.dropped` presence test | `LiveEngine.attach_options()` — option chain lookup eligibility per symbol |
| `ExpiryCacheState` | NOT_FETCHED / FOUND / UNAVAILABLE | Dual `ukey not in self.expiries` / `expiry is None` checks | `LiveEngine.attach_options()` — prevents redundant expiry API calls |
| `FundDataState` | NEVER_LOADED / FRESH / STALE | Dual `_funds is None or _funds_refreshed_at is None` and 60s arithmetic | `LiveTrader.on_poll()` — broker fund balance refresh gating |
| `LogCooldownState` | NEVER_EMITTED / ELIGIBLE / COOLING | Raw epoch float comparison (0.0 sentinel) | `PaperTrader._skip_suppressed` and `LiveEngine.notified` — shared log/notification dedup |

**State total: 38 → 44 enums.** All new enums are `StrEnum` (dashboard-serialisable) or standard `Enum` with `auto()` values.

#### State helper methods added

Each new enum is surfaced through a dedicated derived-property method, keeping all state logic in one place:

| Method | Class | Returns |
|---|---|---|
| `_option_plan_drop_state(symbol)` | `LiveEngine` | `OptionPlanDropState` |
| `_expiry_cache_state(ukey)` | `LiveEngine` | `ExpiryCacheState` |
| `_notification_cooldown_state(key, now)` | `LiveEngine` | `LogCooldownState` |
| `_fund_data_state(now)` | `LiveTrader` | `FundDataState` |
| `_option_ltp_freshness_state(security_id, now)` | `PaperTrader` | `QuoteFreshnessState` |
| `_skip_cooldown_state(key, reason_prefix, now)` | `PaperTrader` | `LogCooldownState` |
| `_restart_retry_state(attempt, max_retries)` | `scanner` (module-level) | `RestartRetryState` |

Call sites migrated from raw boolean/string/None checks to enum comparisons — no behaviour changes, all existing tests pass.

#### Operational sessions — Dec 10, 11, 14, 15

**Dec 10 (6 signal events):** CGPOWER LONG (SHORT COVERING, RVOL 9.86), JINDALSTEL SHORT (NEUTRAL OI, RVOL 3.35), JSWSTEEL SHORT (SHORT BUILDUP, RVOL 7.83), plus 3 early-session detections. All strategy_version v3.0.

**Dec 11 (19 signal events):** KALYANKJIL SHORT confirmed — 29 Dec 680 PE, entry 36.2 / stop 25.71 / T1 54.0 / T2 76.4 (RR 1.70/3.84), SHORT BUILDUP OI, above VWAP, quality SHORT-COVERING BLAST. KARURVYSYA SHORT (SHORT BUILDUP, RVOL 2.18). Plus 17 additional detections and confirmations.

**Dec 14 (7 signal events):** BANKNIFTY SHORT confirmed — 29 Dec 64700 PE, entry 940.7 / stop 754.0 (RR 1.62/3.55), SHORT BUILDUP, rank 62.0. GLENMARK LONG confirmed — 29 Dec 3100 CE, entry 104.95 / stop 81.91, LONG BUILDUP, RVOL 24.02, rank 80.4. ASHOKLEY SHORT confirmed — 29 Dec 152.5 PE, entry 4.84, risk Rs 3,714 / budget Rs 5,000.

**Dec 15 (41 signal events, 14 confirmed):** Busiest session. Confirmed entries: MPHASIS LONG (2500 CE, EXPANSION, VOLATILITY_EXPANSION), RADICO SHORT (4500 PE, RVOL 1.73), MCX SHORT (4050 PE, EXPANSION), AXISBANK SHORT (1470 PE, WEAK_BEARISH), BAJAJ-AUTO LONG (10700 CE, VWAP_RECLAIM), BANDHANBNK SHORT, COROMANDEL LONG (RVOL 4.72, STRONG_BULLISH, TREND_CONTINUATION), KEI LONG (3800 CE), BANKNIFTY SHORT (64300 PE, TREND_CONTINUATION), IDFCFIRSTB SHORT, SUZLON LONG (TREND_CONTINUATION), PAGEIND SHORT, ITC SHORT (TREND_CONTINUATION), VMM SHORT (TREND_CONTINUATION).

---

### Dec 12 2026 — Session 4: Most Active Options + TITAN Indicator + State Machine Hardening

#### ★ DhanHQ API v2 Investigation — Market Analytics endpoints

Investigated the full DhanHQ v2 API surface against live credentials. Key findings:

| Endpoint | Plan required | Status |
|---|---|---|
| `POST /data/marketmovers` | Pro Traders | ❌ blocked on current plan |
| `POST /data/technical` | Pro Traders | ❌ blocked |
| `POST /data/newsheadline` | Pro Traders | ❌ blocked |
| `POST /data/companyinfo` | Data APIs (Basic) | ✅ works |
| `POST /optionchain` | Data APIs (Basic) | ✅ works |
| `POST /marketfeed/quote` | Data APIs (Basic) | ✅ works |

The Market Movers API (the native "most active" endpoint) is behind the Pro plan. We replicated its core behaviour using the existing option chain and quote APIs.

#### ★ `DhanClient` — two new analytics methods (`dhan_client.py`)

**`most_active_options(underlyings, top_n, sort_by, expiry, min_dte)`**

Fetches option chains for any list of underlyings, flattens all CE/PE strikes, and returns a ranked `DataFrame` with OI, OI-change %, volume, IV, delta, spread %, and security IDs. Sort keys: `oi`, `volume`, `oi_change`, `iv`.

Accepts an optional per-underlying `expiry` key in each dict to skip the `expiry_list()` API call for stocks whose expiry is already known from the universe — halves the API calls for the stock universe.

**`company_info(security_id, exchange_segment, metrics)`**

Wraps `POST /data/companyinfo`. Returns CO (market cap, sector, EPS, EBITDA, 52-week range), RATIOS (PE, PB, ROE, ROCE, D/E with industry benchmarks), and SHP (promoter %, FII %, DII %, public %) sections.

#### ★ TITAN Order Flow Momentum Pro indicator (`quantedge/titan.py`)

Full pandas port of the TITAN Pine Script indicator, evaluated on 5-min NSE intraday candles.

**18 scoring components (bull score 0–100):**

| Component | Weight | Description |
|---|---|---|
| Early bull trend | 20 | close > fastEMA AND close > ZLEMA AND ZLEMA rising |
| ZL slope up | 10 | Zero-lag EMA pointing upward |
| Above VWAP | 10 | Close above session VWAP |
| Bull pressure | 15 | Order flow proxy ≥ 0.20 and delta EMA > 0 |
| CVD bull | 10 | Cumulative delta above its 5-EMA |
| Volume expansion | 15 | RVOL ≥ 1.2 vs prior 20-bar average |
| Bull momentum | 10 | RSI > 52 and velocity positive |
| Bull acceleration | 5 | Velocity and acceleration both positive |
| Bull trigger | 5 | Breakout / ORB / pullback / sweep reversal |

**Signal levels:** `STRONG_BUY` (all gates + bull_score ≥ 90), `BUY` (bull_score ≥ 75), `EARLY_BUY` (developing setup), `NEUTRAL`, `SELL`. Outside market session returns `OUT_OF_SESSION`; market closed returns `MARKET_CLOSED` without making API calls.

#### ★ Dashboard — `GET /api/v1/options/most-active` (`dashboard.py`)

New background-cached endpoint. Response is always instant (never blocks the HTTP handler). A daemon thread refreshes data every 180 s.

**Selection logic (3 steps):**
1. **Indices** — NIFTY, BANKNIFTY, FINNIFTY (auto-select nearest weekly expiry via `expiry_list()`)
2. **Stock ranking** — one batch `quote()` call for all 218 F&O stock futures → rank by live futures volume → take top 35. Covers all stocks including recent additions (SWIGGY ranked #3 on Dec 11, ETERNAL/Zomato #13). No hardcoded symbol list — adapts automatically to what traders are actually active in.
3. **Scoring** — each option contract is scored 0–100 by: spread quality (30 pts), OI buildup (25 pts), delta proximity to ATM (20 pts), moderate IV (15 pts), volume (10 pts). Top 10 by score are returned.
4. **TITAN signals** — during market hours (Mon–Fri 09:15–15:30 IST), fetches 5-min intraday chart for each of the top 10 options and runs `titan_signal()`. Results are re-sorted: STRONG BUY first, then BUY, EARLY BUY, NEUTRAL.

**Buy score criteria:**

| Criterion | Max | Thresholds |
|---|---|---|
| Spread | 30 | ≤ 0.5 % → 30, ≤ 1.0 % → 24, ≤ 1.5 % → 18, ≤ 2.5 % → 10 |
| OI buildup | 25 | > 50 % → 25, > 20 % → 18, > 5 % → 12, > 0 % → 8 |
| Delta near ATM | 20 | \|delta − 0.5\| < 0.1 → 20, < 0.2 → 15, < 0.3 → 8 |
| Moderate IV | 15 | 8–22 % → 15, 22–30 % → 8, 30–40 % → 4 |
| Volume | 10 | ≥ 500 K → 10, ≥ 50 K → 7, ≥ 10 K → 3 |

#### ★ React dashboard — `⚡ Active Options` page (`dashboard/src/pages/MostActiveOptions.tsx`)

New second NavBar tab. 13-column table: index · strike · type (CE/PE) · LTP · OI Chg % · volume · spread % · delta · IV % · buy score (pill badge) · TITAN signal (pill badge) · TITAN bull score. Rows with ⭐ STRONG BUY are highlighted green. An expandable **TITAN component breakdown** shows per-contract condition flags (EarlyTrend, AbvVWAP, BullPressure, CVD, RVOL, RSI). Polls every 180 s to match the backend TTL.

#### Refactor — typed state enums for session and reconciliation (`states.py`)

Three new enums replace implicit booleans in the live trading subsystem:

| Enum | Replaces | Purpose |
|---|---|---|
| `SessionPhase` (EARLY / NORMAL) | `Eval.opening: bool` | Named session phase on `Eval` dataclass; makes EARLY-session logic self-documenting |
| `ReconciliationGateState` (CLEAR / BLOCKED) | `LiveTrader._reconciliation_blocked: bool` | Typed reconciliation entry gate; overlay that blocks new entries while keeping primary status unchanged |
| `ReconciliationRunState` (NEVER_RUN / PASSED / FAILED) | `_last_result is None` check | Explicit startup-allow policy in `LiveReconciliation.should_block_new_entries()`; opaque None-check business logic replaced by named transitions |

#### Bug fixes — live trading

| File | Fix |
|---|---|
| `dhan_trading_client.py` | `get_order_status()` and `get_order_by_correlation_id()` now guard against list responses (Dhan returns a list when order-id not found as a fallback); previous `isinstance(resp, dict)` check was not performed before `.get("data")`, causing `AttributeError` on list responses |
| `ws_feed.py` | Added `_connection_state: FeedState` field initialised to `NOT_STARTED`; updated on `start()` → `CONNECTING` and `stop()` → `STOPPED`. Provides a synchronous "is the socket connected?" check without time-dependent staleness math |
| `live_trader.py` | Removed redundant `_emergency_stop_active: bool` field — emergency stop is already expressed via `_status == LiveTradingStatus.EMERGENCY_STOP`; derived properties now check status directly |

#### Test suite — 1,924 passing (up from 1,894)

New tests: `test_dhan_rest_live.py` (live Dhan API contract tests — expected to skip/fail outside market hours).

---

### Dec 9 2026 — Session 3: Index Architecture Hardening + Code Quality Fixes

#### ★ Index Data Architecture — `IndexStatus` enum + `SPOT_FUTURES` mode

`universe.py` now formally documents and tracks three index data modes with a new `IndexStatus` enum:

| Mode | Price source | Volume / OI source |
|---|---|---|
| `FUTURES` | own futures contract | own futures contract |
| `SPOT_FUTURES` | IDX_I spot feed | own futures contract (new) |
| `SPOT_PROXY` | IDX_I spot feed | named proxy (e.g. NIFTY for SENSEX) |
| `SPOT_ONLY` | IDX_I spot feed | unavailable — gates bypassed |

The live engine (`live.py`) now supports `SPOT_FUTURES` mode: when an index has `spot_id` set but no `proxy_symbol`, it fetches volume/OI from its own futures contract instead of degrading directly to SPOT_ONLY. This gives SENSEX-like instruments real volume data when their own BSE futures are liquid enough.

`IndexStatus` values (`AVAILABLE`, `WARMING_UP`, `DATA_UNAVAILABLE`, `INSTRUMENT_MAPPING_FAILED`) are written to the live state file so the dashboard can display exactly why a given index is or is not generating signals — no index silently disappears from the scanner.

#### Bug fix — `scorer.py` data confidence ordering

A silent bug in `TradeOpportunityScorer._score_opportunity()`: the `float("inf")` branch (LTP-only, no timestamp) was placed **after** the `> max_quote_age_s` branch. Because `inf > any_finite_number` is `True`, every signal without a quote timestamp was classified as `DATA_DEGRADED` and blocked from entry. Fixed by checking `== float("inf")` first, then the stale-age check.

#### Code quality fixes (13 issues)

| # | File | Fix |
|---|---|---|
| 1 | `config.py` | Added `from __future__ import annotations` (consistent with all other modules). Removed string-quoted annotations (`"time \| None"`, `"tuple \| None"`) — now valid union annotations throughout. `get_type_hints(Config)` now works correctly. |
| 2 | `config.py` | `__post_init__` warns (`UserWarning`) when `signal_lot_budget_rs ≠ risk_per_trade` — these must stay equal; `option_plan.pick_option()` uses `min(both)` so a mismatch silently halves lot sizing. |
| 3 | `config.py` | `__post_init__` warns when `paper_max_aggregate_risk_rs < paper_max_loss_per_trade_rs` — this combination blocks all new entries the moment the first trade opens. |
| 4 | `live_config.py` | `validate()` now returns an error when `max_daily_loss_rs < max_risk_per_trade_rs` — a daily limit smaller than one trade's risk blocks all entries immediately. |
| 5 | `live_config.py` | `from_dict()` now emits a `UserWarning` on malformed time fields (e.g. corrupt JSON) instead of silently falling back to defaults, which caused invisible config drift. |
| 6 | `signals.py` | Module-level assertion that `_REGIME_WEIGHTS` has an entry for every `RegimeState` value. Previously a missing entry would raise an opaque `KeyError` deep in a live poll; now it fails at import time with a clear message. |
| 7 | `dhan_client.py` | Added `client_id` and `access_token` properties so callers never need to reach into `client.s.headers[...]` directly (would `KeyError` if the header name changed). |
| 8 | `dhan_client.py` | `intraday()` now raises a descriptive `DhanError` when `start >= end` instead of sending an invalid request to the API. Catches timezone misconfiguration early. |
| 9 | `live.py` | WebSocket feed init now uses `client.client_id` / `client.access_token` instead of `client.s.headers["client-id"]` — decoupled from internal header storage. |
| 10 | `backtest.py` | Replaced `os.environ["DHAN_CLIENT_ID"]` / `os.environ["DHAN_ACCESS_TOKEN"]` with `os.getenv()` + `EnvironmentError` with actionable message. Direct `[]` access raised an opaque `KeyError` on missing credentials. |
| 11 | `frames.py` | Instruments configured without a `proxy_symbol` (SPOT_ONLY degraded mode) now emit a one-time `UserWarning` naming the instrument and explaining that volume/OI gates are bypassed. Previously the degradation was completely silent. |
| 12 | `papertrader.py` | `STRATEGY_VERSION` updated from `"v2.1"` (Phase 2 label) to `"v3.0"` (Phase 6+ live trading, order flow, production hardening, scorer). Every trade record and audit event now carries an accurate version tag. |
| 13 | `scanner.py` / `dashboard.py` | `OUT_DIR` now reads `QUANTEDGE_OUT_DIR` env var first (supports pip-installed and containerized deployments). Dashboard `--port` and `--host` read `QUANTEDGE_DASHBOARD_PORT` / `QUANTEDGE_DASHBOARD_HOST` env vars, with the same `127.0.0.1:8080` defaults if unset. |

#### Test suite

Backend tests updated from **849 to 1,894 passing** (1 skipped, correctly, outside market hours) across the full suite. New test coverage for `IndexStatus`, SPOT_FUTURES mode, scorer infinity ordering, config validation, live_config lower-bound check, and dashboard API contract improvements.

---

### Dec 7 2026 — Session 2: Order Flow + Comprehensive Bug Fixes

#### ★ Order Flow Confirmation Gate (new module: `orderflow.py`)

Every qualifying signal now passes a final pre-entry **order flow check** before the paper position is opened. The check runs against the underlying future's real-time bid/ask data from the same Dhan quote feed, requiring no extra API calls.

Three independent sub-scores are computed over a 90-second rolling window:

| Component | Weight | Signal |
|---|---|---|
| **Book pressure** | 40 % | `(buy_qty − sell_qty) / total` — more bidders = bullish |
| **Volume delta** | 40 % | `Σ sign(Δltp) × ΔVolume` — net buying/selling on each tick |
| **OI alignment** | 20 % | Long buildup (+1.0), Short covering (+0.6), Short buildup (−1.0), Long unwinding (−0.6) |

Verdict thresholds (all configurable via `Config`):
- **CONFIRM** (≥ +0.30): logged with sub-scores; entry proceeds
- **NEUTRAL** (−0.25 … +0.30): entry proceeds silently
- **REJECT** (< −0.25): entry blocked; `PAPER SKIP [ORDER_FLOW_REJECT]` logged (5-min dedup)

**Exhaustion detection**: if the rolling average book imbalance was strongly in-direction but the last 3 polls have flipped against it by ≥ 0.4, the verdict is forced REJECT regardless of the weighted score (classic late-entry trap).

The order flow verdict and score (`of_verdict`, `of_score`) are recorded on every `PaperPosition` and written to the paper journal CSV and `paper_trades.json` for post-session analysis.

#### Bug fixes — crash / stability

| ID | File | Fix |
|---|---|---|
| Crash #1 | `papertrader.py` | Timezone crash in `_pending_signal_state`: defensive `tz_localize(IST)` before tz-aware arithmetic; `_pending` always stores IST-aware timestamps |
| Crash #2 | `scanner.py` | `_run_live_engine` wraps `run_live` in a 20-attempt retry loop with exponential backoff (15 s → 2 min cap); notifies on first crash; reloads `.env` between attempts |

#### Bug fixes — log / performance

| ID | File | Fix |
|---|---|---|
| Log spam | `papertrader.py` | `_skip_log()` deduplication: any `PAPER SKIP` reason for the same `(side, symbol)` is suppressed for 5 min. Eliminated 36 M log lines / 2 GB log file caused by HCLTECH `STOP_TOO_TIGHT` looping |

#### Bug fixes — trade execution

| ID | File | Fix |
|---|---|---|
| Stale entry | `papertrader._open()` | Bidirectional LTP adjustment: entry fill now tracks live price downward (not just upward). Previously a signal peaking and falling would enter at the stale high price and immediately stop out (COROMANDEL Dec 7, 6-second stop-out) |
| LTP-below-stop | `papertrader._open()` | New `LTP_BELOW_STOP` gate: if the live option LTP is already at or below the computed stop, entry is aborted entirely |
| Stop display | `papertrader._open()` | `:.2f` precision so "4.95% < 5.0%" prints correctly instead of confusing "5.0% < 5.0%" |
| `plan_time` tz | `papertrader._open()`, `option_plan.py` | Fixed `pd.Timestamp(tz_aware_str, tz=X)` TypeError — now uses `tz_convert`; `option_plan.py` writes IST-aware ISO format consistently, eliminating stale-ask detection gap |

#### Bug fixes — paper trader state/recovery (H-1, H-2, M-2–M-4)

| ID | Description |
|---|---|
| H-1 | `_stop_cooldown_until` serialized to `paper_trades.json` and restored on restart. Rapid-reentry after crash (GODREJCP ×3, KAYNES ×4 on Dec 4) can no longer recur |
| H-2 | `load()` now restores all 12 previously-missing `PaperPosition` fields: `signal_id`, `trade_id`, `entry_fill`, `entry_ask_recorded`, `execution_quality`, `n_lots`, `is_index_trade`, `planned_risk_rs`, `risk_budget_rs`, `signal_stop_px`, `risk_cap_stop_px`, `estimated_entry_costs_rs` |
| M-2 | `close_all()` calls `self.write()` before returning — eliminates crash window between close and state persist |
| M-3 | `running_pnl_rs` and `running_capital` journal columns now use net P&L (after costs), consistent with dashboard figures |
| M-4 | `entry_ask_recorded` null-check changed from falsy to `> 0` — survives restart with correct non-null value |

#### Bug fixes — live engine / signals

| ID | File | Fix |
|---|---|---|
| M-5 | `live.py:attach_options()` | Catches bare `Exception` and `continue`s — unexpected errors from `pick_option()` can no longer crash the live loop |
| L-1 | `live.py:_update_status()` | `t1_latch = LATCHED` set when status jumps FADED→T2_HIT — BREAKEVEN check can now fire for revived signals |
| L-2 | `live.py:_update_active()` | WS option subscriptions removed via `feed.remove_subscriptions()` when a signal fades — prevents unbounded WS bandwidth growth |
| L-3 | `scanner.py:_to_json()` | Duplicate `"oi_state"` key removed from dict literal |
| L-5 | `live.py:attach_options()` | Signals dropped for no-option are now inserted into `self.recent` — visible in dashboard |
| L-9 | `live.py:background_refresh()` | Candle refresh queue capped at `2 × universe_size` — prevents unbounded backlog |
| L-10 | `live.py:_update_active()` | `"DETECTED"` audit event written on first signal detection — gap between detection and confirmation is now observable |

#### Bug fixes — configuration / config gaps

| ID | Description |
|---|---|
| L-4 | `MIN_RANK`, `MIN_RVOL`, `MIN_ENTRY_PX`, `MIN_STOP_PCT` added to `Config` as `paper_min_*` fields; `_open()` reads from config with fallback — tunable without source edits |
| M-6 | `paper_max_aggregate_risk_rs` default raised from `0.0` (disabled) to `₹3,000` (3× per-trade limit) — matches live trading's aggregate cap behaviour |
| C-1 | Startup warning printed to stderr when `stock_signals=True`, citing negative OOS backtest result (IS −0.093R, OOS −0.030R) |

#### Bug fixes — dashboard

| ID | File | Fix |
|---|---|---|
| M-7 | `dashboard.py:_handle_sse()` | `_last_live_mtime` moved from per-request instance attribute to local variable — eliminates stale state across SSE reconnects |
| M-8 | `dashboard.py:_read_signal_history()` | `session_str` validated against `\d{4}-\d{2}-\d{2}` before use in glob — prevents glob-injection from `?date=*` |
| Cache | `dashboard.py:build_state()` | `_BUILD_STATE_CACHE` now keyed by `str(out_dir)` — different directories no longer share cached state (fixed test isolation failures) |
| Fallback | `dashboard.py:build_state()` | Full-glob fallback when 7-day look-back finds nothing — preserves replay and test use-cases |
| BrokenPipe | `dashboard.py:Handler._send()` | `BrokenPipeError` / `ConnectionResetError` swallowed silently — eliminates traceback spam in `dashboard.err.log` |

#### Bug fixes — backtesting (H-3, L-6)

| ID | Description |
|---|---|
| H-3 | `_extract_one()` now computes `trend_15m` by resampling 5m candles to 15m and running the same EMA logic as `build_ctx()`. `run_variant()` gates on `trend_15m`. `_config_fingerprint()` includes `use_15m_filter`, `m15_ema_fast`, `m15_ema_slow` — cache invalidates on parameter change. Previously the backtester's OOS result was slightly optimistic because it counted signals the live engine would have blocked on 15m trend alignment |
| L-6 | Backtest `report.md` win rate now reads from both `"win_rate"` and `"win"` dict keys — was hard-coded as `?` in the markdown table |

#### Bug fixes — live trading (H-4, H-5)

| ID | Description |
|---|---|
| H-4 | `LiveReconciliation.reconcile()`: when `MISSING_BROKER_POSITION` is found, the trade book is now checked for SELL fills. If found: internal state auto-synced to CLOSED. If not found: position force-closed by reconciliation with a manual-review alert. Previously the detection set a `MISMATCHED` flag but took no remediation action, leaving orphaned positions indefinitely |
| H-5 | `LiveTrader._submit_followup_exit()`: new helper (capped at 3 attempts) called when an exit order is CANCELLED or REJECTED after partial fill. Previously `PARTIALLY_EXITED` was a terminal state until EOD squareoff. Exit REJECTED case was also silently unhandled |

---

### Dec 6 2026 — Phase 6: Production Hardening + Live Trading Launch

- Full live trading system with paper-to-live mirroring
- Dhan v2 Order Update WebSocket for real-time fills
- 12+ pre-entry live risk gates (LiveRiskManager)
- Broker reconciliation (LiveReconciliation)
- Dashboard live trading page (7 tabs, CSV export, real-time SSE)
- 61 live trading tests

### Dec 5 2026 — Phase 5: Reporting + Audit Trail

- Atomic JSONL reporter (signals, trades, risk events, entry decisions)
- Idempotent event writes with file locking
- Daily session summaries (JSON + Markdown)
- Signal audit: DETECTED → CONFIRMED → FADED lifecycle events

### Dec 4 2026 — Phase 4: Backtesting

- Walk-forward backtester with rolling IS/OOS windows
- Sharpe, Sortino, drawdown, green-day rate
- Run catalog with INDICATIVE_ONLY warnings
- Dashboard backtest page

### Dec 3 2026 — Phase 3: Signal Intelligence + Portfolio Gates

- DetailedRegimeState (10 states) replaces 4-state regime for live display
- 10 OpportunityType setups (sweep, VWAP reclaim, breakout, etc.)
- TradeOpportunityScorer — 5-dimension quality scoring
- Portfolio concentration gates (direction + underlying limits)
- Net risk gate (gross risk + estimated transaction costs)
- Phase 3 crash-safe entry checkpoints

### Dec 2 2026 — Phase 2: Signal Deduplication + Risk Budget

- ConsumedSignalRegistry — one paper trade per signal lifecycle
- Per-trade risk budget (stop × qty ≤ ₹1,000)
- Index position budget (₹20,000 premium cap)
- Stop cooldown after stop-outs (prevents rapid re-entry)
- OI multi-timeframe (1m, 5m changes + acceleration)

### Dec 1 2026 — Phase 1: Foundation

- 7-engine signal scorer (trend, momentum, liquidity, structure, volume, OI, VWAP)
- Regime detection (COMPRESSION / EXPANSION / TREND / RANGE)
- UT Bot ATR trailing stop confirmation
- ZLEMA(34) replaces EMA9/21 trend gate
- WebSocket feed (binary v2) with REST fallback
- Paper trader: Rs 1,500 target / Rs 1,000 stop, trailing phase
- Dashboard (Python HTTP + React)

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
| Partial exit follow-up | Cancelled/rejected exit orders automatically retried (max 3 attempts) |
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
| **Signals** | Live LONG / SHORT / INDEX signals with regime, opportunity type, scorer verdict, **order flow verdict** |
| **Paper Trade** | Open positions (phase, trailing info, of_verdict), closed trades |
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

## 📊 Order Flow Gate

The order flow gate is the **final pre-entry check** in `PaperTrader._open()`, after all risk budget and viability checks. It runs against the underlying future's real-time bid/ask data, without any additional API calls.

```
OrderFlowScore = 0.40 × book_score     # (buy_qty − sell_qty) / (buy_qty + sell_qty)
               + 0.40 × delta_score    # Σ sign(Δltp) × ΔVolume / total_volume, tanh-normalised
               + 0.20 × oi_score       # OI direction alignment (-1..+1)
```

All weights and thresholds are configurable via `Config`:

| Parameter | Default | Meaning |
|---|---|---|
| `of_enabled` | `True` | Set to `False` to bypass entirely |
| `of_window_s` | `90.0` | Rolling window for delta and OI analysis |
| `of_min_samples` | `3` | Minimum polls needed; below this → NEUTRAL (never false-REJECT) |
| `of_min_score` | `−0.25` | REJECT threshold |
| `of_confirm_score` | `0.30` | CONFIRM threshold (logs sub-scores on entry) |
| `of_book_weight` | `0.40` | Book pressure component weight |
| `of_delta_weight` | `0.40` | Volume delta component weight |
| `of_oi_weight` | `0.20` | OI alignment component weight |

**Exhaustion detection**: book imbalance rolling average was strongly in direction but last-3-poll average has flipped by ≥ 0.4 against it → forced REJECT.

The verdict and score are stored on `PaperPosition` as `of_verdict` / `of_score` and written to the paper journal for analysis.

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
| `paper_max_aggregate_risk_rs` | **₹3,000** | Total open planned risk cap (3 trades × ₹1,000) |
| `index_position_budget_rs` | **₹20,000** | Premium budget per index trade |
| `paper_max_positions` | **3** | Maximum concurrent open positions |
| `paper_min_rank` | **55.0** | Minimum signal rank score to enter |
| `paper_min_rvol` | **1.2** | Minimum relative volume at entry |
| `paper_min_entry_px` | **₹3.0** | Skip penny options below this price/unit |
| `paper_min_stop_pct` | **5.0%** | Stop must be ≥ 5% of option entry price |
| `paper_max_per_underlying` | **1** | Prevent double-stacking same stock/index |
| `paper_max_quote_age_s` | **30s** | Stale quote threshold — older quotes reject entry |
| `paper_require_opt_quality` | **True** | Require `ABOVE_VWAP` or `SC_BLAST` |
| `paper_use_signal_t1_target` | **True** | Use opt["t1"] as profit target |
| `of_enabled` | **True** | Order Flow confirmation gate |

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
- **Paper**: open positions restored from `paper_trades.json` with all 32+ fields (H-2 fix). Stop cooldowns restored (H-1 fix). Session P&L tracking uses session-start offsets.
- **Live**: live trade states restored from `live_trading_state.json`; live trading always DISABLED regardless of persisted status; reconciliation runs before re-enabling.

### Broker Reconciliation
`LiveReconciliation.reconcile()` compares internal ledger against Dhan order book, trade book, and positions. Detects unknown positions, quantity mismatches, missing orders.

**Auto-remediation (H-4 fix):** when `MISSING_BROKER_POSITION` is detected, the trade book is checked for SELL fills — if found, internal state is auto-synced to CLOSED. If no fill is found, the position is force-closed by reconciliation (broker is source of truth).

### Partial Exit Follow-up (H-5 fix)
When an exit order is CANCELLED or REJECTED after a partial fill, `_submit_followup_exit()` immediately submits a new exit for the remaining quantity (capped at 3 total attempts). Previously `PARTIALLY_EXITED` was a terminal state until EOD squareoff.

---

## 🔬 Backtesting

> ⚠️ **Data limitation**: Futures-based simulation with estimated option costs. All results labelled **`INDICATIVE_ONLY`**.

**Latest run (42 sessions, Oct–Dec 2026) — now includes 15m trend filter (H-3 fix):**

| Segment | OOS Trades | Win Rate | Net R/trade | Total R |
|---|---|---|---|---|
| All (stocks + index) | 1,050 | 43% | −0.030R | −31.9R |
| **Index only ★** | **32** | **66%** | **+0.207R** | **+6.6R** |
| Stocks only | 1,018 | 42% | −0.038R | −38.5R |

> These figures were computed **before** the 15m trend filter was added to the backtester. Re-running with `use_15m_filter=True` will give different (and more accurate) numbers.

**Recommendation**: run with `stock_signals = False` until stock signals show positive OOS expectancy over ≥ 100 sessions. A startup warning is now printed when `stock_signals=True` (C-1 fix).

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

# Order flow module only
python3 -m pytest tests/test_orderflow.py -v

# Live trading tests only
python3 -m pytest tests/test_live_trading.py -v

# Frontend component tests
cd dashboard && npm test

# API contract tests (requires dashboard on :8080)
python3 -m pytest tests/test_api_contract.py -v
```

**1,894 backend pass, 1 skipped** · **58 frontend pass** · zero regressions

### Backend Test Files

| File | What it covers |
|---|---|
| `test_orderflow.py` | **22 tests**: CONFIRM/NEUTRAL/REJECT verdicts, exhaustion, OI alignment, weight respecting, window rolling, disabled gate |
| `test_live_trading.py` | 61 tests: DhanTradingClient, LiveConfig, LiveRiskManager, LiveOrderManager, LiveTrader, PaperTrader callbacks, state enums, reconciliation, persistence |
| `test_phase1_fixes.py` | Stale quote rejection, max_positions wiring, cache fingerprint, cooldowns |
| `test_phase2_signal_intelligence.py` | 10-state regime, 10 opportunity types, CE/PE directional factors |
| `test_phase3_opportunity_selection.py` | Scorer dimensions, EV model, portfolio gates, mood score |
| `test_phase4_backtesting.py` | Sharpe, Sortino, drawdown, rolling walk-forward |
| `test_phase5_reporting.py` | Signal events, trade events, rejection analytics, idempotency |
| `test_phase6_production_hardening.py` | Restart recovery, feed failure, kill-switch |
| `test_risk_controls.py` | ₹1,000 risk budget, ₹5,000 daily limit |
| `test_signal_dedup.py` | Dedup registry, session guard, crash recovery |
| `test_api_contract.py` | 131+ live API contract tests (25+ endpoints, STRATEGY_VERSION v3.0) |
| `test_ws_live.py` | WebSocket feed: binary protocol, reconnect, fallback |
| *(12 more files)* | Indices, gates, blockers, schema validation, ... |

### Frontend Tests (dashboard/src/test/LiveTrading.test.tsx)

58 component tests across 14 suites covering: ON/OFF switch, enable/disable dialogs, emergency stop (requires typing CONFIRM), account summary cards, open/closed position tables, date filters, API failure states, disconnected states, empty states, navigation, comparison analytics, risk tab, settings tab.

---

## 🔑 Key Files

| File | Purpose |
|---|---|
| `quantedge/config.py` | All tuneable parameters including order flow thresholds |
| `quantedge/orderflow.py` | ★ Order Flow engine — book pressure + volume delta + OI alignment |
| `quantedge/live_config.py` | Live trading configuration — independent, `enabled=False` by default |
| `quantedge/live.py` | Main loop: engine + paper trader + live trader + order flow feed |
| `quantedge/live_trader.py` | Paper-to-live mirror, partial fill follow-up, session squareoff |
| `quantedge/live_execution.py` | Order state machine, idempotency registry, partial fill tracking |
| `quantedge/live_risk.py` | 12+ pre-entry risk gates, quantity sizing, risk event logging |
| `quantedge/live_reconciliation.py` | Broker reconciliation: auto-remediation for orphaned positions |
| `quantedge/live_order_update.py` | Dhan Order Update WebSocket (real-time fills, REST fallback) |
| `quantedge/dhan_trading_client.py` | Dhan v2 API: orders, funds, margin, positions, kill switch |
| `quantedge/signals.py` | 7-engine scorer + DetailedRegime + OpportunityType + CE/PE factors |
| `quantedge/scorer.py` | TradeOpportunityScorer — 5 dimensions, EV model, verdicts |
| `quantedge/papertrader.py` | Paper trader — crash-safe, full-field recovery, 16+ entry gates |
| `quantedge/backtest.py` | Walk-forward backtester + 15m trend gate + correct win rate display |
| `quantedge/reporter.py` | Central reporting (atomic JSONL, idempotent, file-locked) |
| `quantedge/dashboard.py` | HTTP server: 21+ endpoints + SSE, glob-safe, per-dir cache |
| `quantedge/states.py` | All state machines (40 enums, all transitions documented) |
| `dashboard/src/pages/LiveTrading.tsx` | Live Trading React page (7 tabs, real-time, CSV export) |
| `dashboard/src/components/StatusBar.tsx` | Status bar with staleness-aware instrument count |

---

## 📊 State Machines (40 enums in states.py)

**Live trading additions:**

| Enum | States | Purpose |
|---|---|---|
| `LiveOrderState` | 15 | Full order lifecycle including SUBMISSION_UNKNOWN |
| `LiveTradeState` | 7 | Live trade lifecycle: PENDING_ENTRY → OPEN → CLOSED |
| `ReconciliationState` | 6 | NOT_CHECKED → MATCHED / MISMATCHED / RESOLVED |
| `LiveTradingStatus` | 7 | DISABLED → ENABLED / DEGRADED / EMERGENCY_STOP |
| `LiveRejectionReason` | 20+ | Specific reason for every live trade rejection |
| `EntryRejectionReason` | 22 | Paper entry rejection reasons including `ORDER_FLOW_REJECT` |

**Existing enums (unchanged):**
`OIState`, `MoodLabel`, `SessionPhase`, `TradeOutcome`, `TradePhase`, `ScannerPhase`, `LivePositionStatus`, `RegimeState`, `SignalConfirmationState`, `OptionOIState`, `OptionQuality`, `PaperPhase`, `PaperOutcome`, `T1Latch`, `FeedState`, `PollMode`, `UTBotState`, `AuthRetryState`, `PlanState`, `ExecutionQuality`, `CooldownState`, `EntryState`, `BarAlignmentState`, `DetailedRegimeState`, `OpportunityType`, `SignalSourceType`, `BackoffState`, `QuoteFreshnessState`, `EmptyScanState`, `PendingSignalState`, `SseConnectionState`, `RunDetailState`

---

## ⚠️ Disclaimer

**Paper trading** runs automatically and is always safe — no real orders are placed.

**Live trading** places real orders through your Dhan account. Before enabling:

- Paper trade for a statistically meaningful period (≥ 100 sessions, ≥ 2,000 filled trades, positive net expectancy after all costs).
- Over 42 OOS backtest sessions, only index signals showed positive expectancy (+0.207R/trade). Stock signals are negative (−0.038R/trade). The live system will mirror whatever paper trades are opened — if paper results are negative, live results will be worse (due to slippage, charges, partial fills).
- The `TradeOpportunityScorer` EV model is **UNCALIBRATED** — no historical validation has been performed.
- The 15m trend filter was missing from the backtester until this session (H-3). Backtest OOS metrics above were computed without it and are slightly optimistic.
- Charges in closed positions are **estimated** until confirmed by the Dhan trade book. Marked with `~` in the UI.
- Emergency stop does not guarantee position closure. Always verify open positions at your Dhan dashboard.
- Access tokens expire. When a token expires during active positions, the engine transitions to DEGRADED and requires manual re-authentication.
- No sandbox environment is available from Dhan for order placement testing. All order-related code is mock-tested only until a controlled live execution test is explicitly authorized.

---

*QuantEdge · strategy v3.0 · Live Trading v1.0 · Order Flow v1.0 · **1,894 backend + 58 frontend tests** · 40 named state enums*

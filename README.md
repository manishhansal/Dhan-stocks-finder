# QuantEdge: Dhan intraday F&O live scanner + paper trader

A fully autonomous intraday system that scans all 221 NSE F&O instruments (218 stocks + NIFTY + BANKNIFTY + SENSEX) using **only Dhan APIs**, shows the **top 3 stock longs**, **top 3 stock shorts**, and **up to 3 index signals** every 5 seconds, and runs a **paper trader** that automatically enters and trails the best signals with real option premium tracking.

**What it does**
- Connects to Dhan's WebSocket feed (v2 binary protocol) for sub-second quote updates; falls back to REST poll every 5 seconds if the feed is stale
- Signals appear within 10 seconds of a qualifying move (not 5-7 minutes late)
- Each signal comes with the exact option to buy: contract, entry limit, stop loss, take profit Rs 1,500, trailing stop, lot size, and cost
- Paper trader auto-enters qualifying signals, tracks live option premiums, and trails profits — with restart recovery and daily loss cap
- **Phase 2 risk controls:** one paper trade per signal lifecycle (never duplicates); Rs 1,000 maximum planned risk per trade; Rs 5,000 hard daily net loss limit; Rs 20,000 automatic lot sizing for index options
- Local dashboard at `http://127.0.0.1:8080` refreshes every 5 seconds showing all of this
- Fully read-only: no orders are ever placed
- 353 offline unit tests cover all major components

**Honest disclaimer**: over 38 sessions of backtesting, stock option signals averaged −0.04R after costs. Only index signals showed positive returns (small sample). Do not trade with real money until the paper trader journals prove consistent profitability. See section 12.

---

## Contents
1. [Architecture overview](#1-architecture-overview)
2. [File layout](#2-file-layout)
3. [Setup](#3-setup)
4. [Daily routine](#4-daily-routine)
5. [Running manually](#5-running-manually)
6. [How the live engine works](#6-how-the-live-engine-works)
7. [Signal engines — 7 layers, regime-adaptive](#7-signal-engines--7-layers-regime-adaptive)
8. [Signal gates — all must pass](#8-signal-gates--all-must-pass)
9. [Market mood](#9-market-mood)
10. [Option selection and quality filters](#10-option-selection-and-quality-filters)
11. [Paper trader](#11-paper-trader)
12. [Backtest results and evidence](#12-backtest-results-and-evidence)
13. [The dashboard](#13-the-dashboard)
14. [Auto-start (macOS launchd)](#14-auto-start-macos-launchd)
15. [Watching the logs](#15-watching-the-logs)
16. [Output files](#16-output-files)
17. [Universe: stocks + NIFTY + BANKNIFTY + SENSEX](#17-universe-stocks--nifty--banknifty--sensex)
18. [Configuration reference](#18-configuration-reference)
19. [Tests](#19-tests)
20. [Troubleshooting](#20-troubleshooting)
21. [Uninstalling](#21-uninstalling)

---

## 1. Architecture overview

```
                 ┌────────────────────────────────────────────────────┐
                 │                  DHAN APIS (read-only)             │
                 │  /marketfeed/quote  /charts/intraday  /optionchain │
                 │  wss://api-feed.dhan.co  (WebSocket v2 binary)     │
                 └───────────────────┬────────────────────────────────┘
                                     │
                 ┌───────────────────▼──────────────────────────────────┐
                 │            WS FEED  (ws_feed.py)                     │
                 │  binary ticker/quote/full packets  auto-reconnect     │
                 │  REST fallback when stale (ws_stale_s = 10 s)        │
                 └───────────────────┬──────────────────────────────────┘
                                     │
                 ┌───────────────────▼─────────────────────────────────┐
                 │                LIVE ENGINE  (live.py)               │
                 │  polls 221 instruments every 5 s                   │
                 │  builds 3-min snap buffer per instrument            │
                 │  refreshes 5m + 15m candle context in background   │
                 └──┬──────────────────────────────────────────┬──────┘
                    │                                          │
         ┌──────────▼──────────┐                   ┌──────────▼──────────┐
         │  SIGNAL ENGINE      │                   │  PAPER TRADER v2.1  │
         │  7 engines scored   │                   │  (papertrader.py)   │
         │  regime-adaptive    │                   │  signal dedup       │
         │  3 layers of gates  │                   │  1 trade/lifecycle  │
         │  15m trend filter   │                   │  Rs 1,000 risk/trade│
         │  mood adjustment    │                   │  Rs 5,000 daily cap │
         └──────────┬──────────┘                   │  Rs 20,000 idx alloc│
                    │                               └──────────┬──────────┘
                    │                                          │
         ┌──────────▼──────────────────────────────────────────▼──────────┐
         │                      out/  folder                               │
         │  live_state.json  signals_*.json  paper_trades.json            │
         │  paper_journal.csv  consumed_signals.json                      │
         └─────────────────────────────┬───────────────────────────────────┘
                                       │
                 ┌─────────────────────▼─────────────────────┐
                 │          DASHBOARD  (dashboard.py)         │
                 │  http://127.0.0.1:8080  refreshes 5 s     │
                 │  mood · signals · paper P&L · feed health  │
                 └────────────────────────────────────────────┘
```

**Data flow every 5 seconds:**
1. **Quote call** — `poll()` uses `feed.snapshot()` when the WebSocket is connected and fresh (age < `ws_stale_s = 10 s`). Falls back to `POST /v2/marketfeed/quote` when WS is stale or disconnected. Either path covers all 221 futures + tracked option IDs in one shot (~0.3 s for REST).
2. Each stock/index is evaluated across 7 scoring engines using 3 minutes of live snapshots
3. Signals that pass all gates (including 15m trend filter) appear in the top-3 lists
4. `attach_options()` calls `/optionchain` for the 3 best new signals (3 chain calls per poll = 3× faster than before); new option IDs are immediately subscribed to the WS feed
5. The paper trader gets priority LTP updates for all open positions via the same quote call
6. `out/live_state.json` is atomically written every poll (includes `feed_mode` and `feed_age_s`)
7. The dashboard reads it every 5 seconds

---

## 2. File layout

```
dhan-stocks-finder/
├── README.md                   this file
├── requirements.txt            pandas, numpy, requests, websockets, certifi
├── .env                        Dhan credentials (never commit)
├── .env.example                template
│
├── quantedge/                  all application code
│   ├── config.py               every threshold and weight in one place
│   ├── signals.py              7 scoring engines, regime detection, gates (is_index support)
│   ├── live.py                 live engine: WS-first polling, 15m context, feed health
│   ├── ws_feed.py              Dhan WebSocket v2 binary feed with auto-reconnect
│   ├── papertrader.py          paper trading: signal dedup, risk budget, index sizing, trailing stop, restart
│   ├── mood.py                 market mood (index + breadth + OI bias + VIX)
│   ├── universe.py             F&O stock list + NIFTY/BANKNIFTY/SENSEX universe
│   ├── frames.py               5m + 15m candle fetch (SENSEX: index price + NIFTY proxy)
│   ├── option_plan.py          option contract selection and premium plan
│   ├── optionchain.py          chain OI context: PCR, walls, wall-OI-rising
│   ├── scanner.py              candle scan engine, CLI, --auto loop
│   ├── backtest.py             38-session walk-forward backtest
│   ├── tracker.py              outcome journal: replay options on 5m candles
│   ├── dhan_client.py          rate-limited Dhan API client
│   ├── dashboard.py            local HTTP server for the dashboard
│   ├── dashboard.html          the dashboard page
│   └── states.py               enums (OIState, PaperPhase, PaperOutcome, LivePositionStatus,
│                               FeedState, PollMode, UTBotState, AuthRetryState, CooldownState,
│                               EntryRejectionReason, ExecutionQuality…)
│
├── tests/
│   ├── test_quantedge.py       signal scoring, gates, mood, options, dashboard (46 tests)
│   ├── test_live.py            live engine gates, options, indices, paper (20 tests)
│   ├── test_indices.py         index universe, SENSEX proxy, chain segments (9 tests)
│   ├── test_rules_v3.py        v3 rule changes: wider stops, sizing, tracker (12 tests)
│   ├── test_paper_trading.py   transaction costs, stop execution, trailing, restart (42 tests)
│   ├── test_blockers.py        WebSocket feed, backtest quality, negative-expectancy (42 tests)
│   ├── test_index_gates.py     index-specific thresholds, COMPRESSION handling (19 tests)
│   ├── test_ws_live.py         WS snapshot → live poll integration (127 tests)
│   ├── test_ledger_integrity.py  trade IDs, restart recovery, reconciliation, capital accounting (23 tests)
│   ├── test_phase_c_to_h.py    execution quality, slippage, quote age, risk breach, champion/challenger (55 tests)
│   ├── test_schema_and_versions.py  schema migration, version tracking, dashboard build_state, startup reconcile (24 tests)
│   ├── test_signal_dedup.py    Phase 2: ConsumedSignalRegistry, 1-trade-per-signal, restart safety (23 tests)
│   ├── test_risk_controls.py   Phase 2: Rs 1,000 planned risk, Rs 5,000 daily limit, unrealised P&L (22 tests)
│   ├── test_index_sizing.py    Phase 2: Rs 20,000 budget, lot formula, risk constraint, capital limit (16 tests)
│   │
│   │   ── diagnostic / calibration scripts (not part of the test suite) ──
│   ├── analyse_live_vs_simulation.py
│   ├── analyse_today_paper.py
│   ├── check_live_output.py
│   ├── check_today_signals.py
│   ├── diagnose_index_signals.py
│   ├── diagnose_paper_stops.py
│   ├── optimal_stop_analysis.py
│   └── sweep_stop_loss.py
│
├── scripts/
│   └── autostart.sh            launchd install/uninstall for scanner and dashboard
│
├── out/                        created at run time
│   ├── live_state.json         written every poll (dashboard reads this)
│   ├── signals_*.json          per-scan snapshots (1 per changed pick + 1/min)
│   ├── paper_trades.json       paper trader state (open positions, P&L summary, signal dedup stats)
│   ├── paper_journal.csv       closed paper trades (entry, exit, P&L, signal_id, risk audit)
│   ├── consumed_signals.json   persistent consumed-signal registry (Phase 2 dedup)
│   └── journal.csv             outcome journal (5m option candle replay of signals)
│
├── logs/
│   ├── quantedge.log           all scanner output (signals, paper trades, heartbeat)
│   ├── quantedge.err.log       errors and progress lines
│   ├── dashboard.log           dashboard server log
│   └── dashboard.err.log       dashboard errors
│
├── .cache/
│   ├── scrip_master_*.csv      Dhan instrument master (cached daily)
│   └── bt/                     backtest cache (candle data + extracted features)
│
└── legacy/                     original Pine scripts (not used)
```

---

## 3. Setup

### 3.1 Requirements
- macOS (launchd for auto-start; scanner also works on Linux/Windows when started manually)
- Python 3.10 or newer
- Dhan account with **DhanHQ Data APIs enabled** (intraday candles and option chain)
- Mac clock set to **IST**

### 3.2 Install dependencies
```bash
cd /Users/manishkumar/Desktop/dhan-stocks-finder
pip3 install -r requirements.txt
```

### 3.3 Get your Dhan credentials
1. Log in at web.dhan.co → **My Profile → Access DhanHQ APIs**
2. Note your **Client ID**
3. Generate an **access token** (expires every 24 hours)

### 3.4 Put them in `.env`
```bash
cp .env.example .env
# edit .env:
DHAN_CLIENT_ID=1100000000
DHAN_ACCESS_TOKEN=eyJ0eXAi...
```
`.env` is git-ignored. Never paste the token anywhere public.

### 3.5 Verify
```bash
python3 -m unittest discover -s tests          # 353 tests, no network needed
python3 -m quantedge --probe RELIANCE          # live API check
```

---

## 4. Daily routine

**Before 09:00 IST:**
1. Generate a fresh token in Dhan and paste it into `.env`
2. That is the only daily task

**What happens automatically:**
- 09:00: job starts, loads 221-instrument candle context (~70 s), verifies token and OI feed, sends "Ready" notification
- 09:15: live engine starts polling quotes every 5 seconds; WebSocket feed connects in parallel
- ~09:18: first possible signals (need 3 minutes of live history to build the snap buffer)
- 14:45: no new signals
- ~15:35 (candle engine only): outcome report written to `out/journal.csv`

**Watch:**
```bash
tail -f logs/quantedge.log                # signals, paper trades, heartbeat
open http://127.0.0.1:8080               # dashboard
```

---

## 5. Running manually

| Command | What it does |
|---|---|
| `python3 -m quantedge --live` | Run the live engine now until 14:45 |
| `python3 -m quantedge --auto` | Full unattended day: prep at 09:00, live engine, paper_journal.csv at session end |
| `python3 -m quantedge --asof "2026-12-01 11:30" --explain` | Replay a past moment (candle scan, no option plan) |
| `python3 -m quantedge --asof "..." --no-chain` | Replay without option chain |
| `python3 -m quantedge --probe RELIANCE` | Check live API response shapes |
| `python3 -m quantedge --report [YYYY-MM-DD]` | Score saved picks against option candles |
| `python3 -m quantedge --paper-report [YYYY-MM-DD]` | Paper trader performance report for a date |
| `python3 -m quantedge.dashboard` | Start the dashboard at http://127.0.0.1:8080 |
| `python3 -m quantedge.backtest --download` | Fetch ~60 days of candles for backtesting |
| `python3 -m quantedge.backtest` | Run all variant comparisons |
| `python3 -m quantedge.backtest --explain-costs` | Detailed cost breakdown by block/time/OI state |
| `python3 -m quantedge.backtest --quality-check` | Flag instruments with sparse or missing data |

**All flags:**
`--top N`, `--interval {1,5,15,25,60}`, `--no-chain`, `--no-mood`, `--watch`, `--force`, `--explain`, `--symbols A,B`, `--refresh-master`, `--save`, `--auto`, `--live`, `--engine {live,candle}`, `--report`, `--paper-report`, `--notify`, `--probe`

---

## 6. How the live engine works

The live engine is the default mode (`--auto` and `--live`). It eliminates the 5-7 minute lag of the candle scan.

### Polling loop (every 5 seconds)
1. **Quote source** — `poll()` checks whether the WebSocket feed has a fresh snapshot (age < `ws_stale_s = 10 s`). If yes, it uses `feed.snapshot()` for all 221 instruments. If the feed is stale or disconnected, it falls back to `POST /v2/marketfeed/quote`. Either way, all futures + tracked option IDs + paper position option IDs are covered in one shot.
2. **Snap buffer** — each instrument keeps a rolling 12-minute buffer of `(time, ltp, volume, oi)` snapshots.
3. **15m trend context** — a background task fetches 15-minute candles (`frames.fetch_frame_m15()`). An EMA 8/21 crossover computes `Ctx.trend_15m`: +1 uptrend, −1 downtrend, 0 unavailable. When `use_15m_filter = True`, a signal direction must agree with the 15m trend.
4. **Evaluate all** — each instrument is scored for LONG and SHORT using the 3-minute window.
5. **Confirmation** — a signal must pass all gates on **2 consecutive polls** (~10 s) before appearing.
6. **Option attachment** — `live_chain_per_cycle=3` chain calls per poll. Options attach to new signals within 5-15 seconds instead of the old 20-30 seconds. New option IDs are immediately subscribed to the WS feed.
7. **Paper trader** — runs in the same poll cycle. Priority LTP: open paper positions' option IDs are always in the quote request so their premiums update every 5 seconds even after the signal fades from the live engine.
8. **Feed health** — `_last_valid_quote[symbol]` is updated each poll. `no_quote_count` and `healthy` flag are tracked per instrument. `feed_mode` (`websocket`/`rest`) and `feed_age_s` are written to `live_state.json`.
9. **Write** — `out/live_state.json` is written atomically every poll.

### WebSocket feed (ws_feed.py)
The Dhan v2 WebSocket feed (`wss://api-feed.dhan.co?version=2&token={}&clientId={}&authType=2`) delivers binary packets in little-endian format:

| Type | Bytes | Contents |
|---|---|---|
| 2 Ticker | 16 | LTP + LTT |
| 4 Quote | 50 | LTP + OHLC + volume |
| 8 Full | 162 | LTP + OHLC + volume + OI + depth |
| 50 Disconnect | — | Server disconnect (raises ConnectionError) |

All instruments are subscribed with Full (RequestCode=21) so OI is always available. Auto-reconnect uses exponential backoff (2 s → 60 s). `snapshot()` is an O(n) copy protected by a threading lock — safe to call from the main poll thread.

### 15m trend context
`frames.fetch_frame_m15()` fetches 3 days of 15-minute candles via `DhanClient.intraday()`. `build_ctx()` computes an EMA crossover (fast=8, slow=21) to populate `Ctx.trend_15m`. The gate rejects signals where the 15m trend disagrees with the signal direction. Disable with `use_15m_filter = False` in config.

### Lifecycle of a live signal
```
Snap buffer builds (3 min)
        ↓
Passes all 3-layer gates + 15m trend filter on 2+ polls
        ↓
signal_id (UUID) assigned on first confirmation — stable for the whole lifecycle
        ↓
Option chain called → option plan computed
        ↓
Shown as ACTIVE (>>> BUY ... lot ... ENTRY ... SL ... T1 ... T2 ...)
  Paper trader: checks signal_id against consumed registry → at most ONE trade opened
        ↓
Activity stops for 3 consecutive polls (15 s)
        ↓
Moves to RECENT (live premium still tracked for 90 min)
  Signal_id preserved on revival (FADED → ACTIVE); consumed status unchanged
        ↓
Status: ACTIVE → T1 HIT → T2 HIT / BREAKEVEN / STOPPED / FADED
```

### Pre-market wait (09:00 to 09:15)
Before `SESSION_MIN = 09:15`, the engine loads candle context in a sleep loop. No quote calls are made. The first quote poll fires at exactly 09:15.

---

## 7. Signal engines — 7 layers, regime-adaptive

Each stock and index is scored from -100 to +100 on 7 independent engines. The composite is a **regime-adaptive weighted sum** (weights shift based on whether the market is trending, expanding, compressing, or ranging).

| Engine | Weight (trend regime) | What it measures |
|---|---|---|
| **Trend** (ZLEMA 34) | 25% | Zero-lag EMA slope + position. ZLEMA(34) = EMA applied to `2×close − close[lag]`, halving the phase lag versus plain EMA. |
| **Momentum** | 18% | 6-bar + 3-bar move in ATR units, RSI(7) centred, plus ROC acceleration. Includes the opening gap before the first candle closes. |
| **Liquidity sweeps** | 12% | Sweep-and-reverse (stop-hunt): price undercuts the 20-bar low then closes above = ±85. Clean structure break = ±25. High-probability patterns from QuantEdge v0.3 Pine indicator. |
| **Structure** | 10% | Opening-range break, day high/low expansion, position in day range, previous-day high/low break. |
| **Volume** | 15% | Time-of-day relative volume × volume-weighted candle pressure (last 6 bars). Compares against the same clock time on prior sessions. |
| **OI** | 10% | Price vs OI over 30 minutes and over the day, z-scored against the instrument's own OI history. Buildups score strongest; covering/unwinding score ~40% as much. |
| **VWAP** | 10% | Session VWAP distance and slope. |

**Regime detection** (from QuantEdge v0.3 Pine indicator):
- **ATR ratio** = current ATR / 30-bar average ATR
- **Efficiency ratio** = net move / total path length over 20 bars
- COMPRESSION (ATR ratio < 0.75): ranging market → signal is **blocked** (stocks) or allowed for strong composites (indices)
- EXPANSION (ATR ratio > 1.25): volatile trending → weights shift to momentum+trend
- TREND (slope > 0.20 AND ER > 0.25): clean trend → highest trend weight
- RANGE: balanced weights

**UT Bot ATR trailing stop** (from Super Confluence Engine):
- A ratcheting ATR stop (1.5× ATR multiplier) that tracks the trend direction
- For a LONG signal: price must be **above** the UT Bot stop (bull state confirmed)
- Computed on 5-minute candles for the candle engine; on the live snap buffer for the live engine

---

## 8. Signal gates — all must pass

A stock shows up only when every gate passes. Gates are evaluated in this order:

**Layer 1 — Core momentum**

Stocks use the standard thresholds. Indices (NIFTY/BANKNIFTY/SENSEX) use relaxed thresholds — see the index-specific row at the bottom.

| Gate | Stocks | Indices | Failure message |
|---|---|---|---|
| Composite ≥ min | ≥ 55 | ≥ 45 | `composite +48` |
| Correct side of VWAP | price above/below | price above/below | `wrong side of VWAP` |
| Not overextended | within 6 ATR | within 6 ATR | `extended from VWAP` |
| 6-bar move | ≥ 0.8 ATR | ≥ 0.55 ATR | `6-bar move +0.31 ATR` |
| Relative volume | ≥ 1.2 | ≥ 0.7 | `RVOL 0.85` |
| Efficiency ratio | ≥ 0.35 (after 3+ bars) | ≥ 0.22 | `choppy ER 0.21` |
| OI score | ≥ 10 in direction | ≥ 5 | `OI score +4 < 10` |
| Turnover | ≥ Rs 3 Cr / 12 bars | ≥ Rs 3 Cr / 12 bars | `illiquid` |
| Engine alignment | ≥ 4/7 engines agree | ≥ 3/7 | `only 2 engines agree` |

**Layer 2 — High-quality gates (from Pine indicators)**
| Gate | Threshold | Why |
|---|---|---|
| Regime filter | COMPRESSION blocked (stocks); allowed for strong composites (indices) | Ranging markets cause most time-stopped signals |
| UT Bot state | Price on right side of ATR stop | Better entry timing than EMA crossover |
| 15m trend filter | Signal direction must match 15m EMA 8/21 crossover | Avoids counter-trend entries on intraday moves |

**Layer 3 — Live engine specific gates (3-min window)**
| Gate | Stocks | Indices |
|---|---|---|
| 3-min velocity | ≥ 0.5 ATR | ≥ 0.25 ATR |
| Volume burst | ≥ 2.0× normal | ≥ 1.3× normal |
| Distance from day extreme | within 0.3 ATR | within 2.5 ATR |
| VWAP side | correct | correct |
| Last trade age | < 2 min | < 2 min |
| Confirmation polls | ≥ 2 consecutive | ≥ 2 consecutive |
| Day RVOL | ≥ 1.2 | ≥ 0.7 |
| 5m composite context | — | ≥ 15 |

Indices use separate (more relaxed) thresholds because they move more gradually and are rarely within 0.3 ATR of their day extreme.

**Early session (09:18 to 09:45):**
- Tagged `[EARLY]` / `[OPENING]`
- Composite ≥ 65, RVOL ≥ 1.5, must agree with the opening gap
- EMA alignment skipped (EMAs lag at open)
- Option volume requirement cut to 25%

---

## 9. Market mood

Mood is a single score −100 (risk-off) to +100 (risk-on), computed every poll from Dhan data only, then **smoothed over 3 polls** (weights 0.5 / 0.3 / 0.2):

| Input | Weight | Source |
|---|---|---|
| Index trend (NIFTY 60% + BANKNIFTY 40%) | 40% | Day change, 6-bar momentum, EMA 9/21, VWAP side |
| Breadth | 25% | % of 218 stocks up on day and above VWAP |
| OI bias | 20% | Bullish vs bearish OI states across all stocks |
| India VIX | 15% | VIX change vs prior close (rising = fear) |

Labels: `NEUTRAL` (< ±25), `BULLISH/BEARISH` (±25–50), `STRONG` (≥ ±50)

Effects:
- Neutral: no change
- Bullish/bearish: aligned signals +8 rank, counter signals −8 rank
- Strong: counter-mood signals also face extra gates (need RS vs NIFTY ≥ 1% AND activity ≥ 80)

---

## 10. Option selection and quality filters

After a signal clears all gates, the option chain is called to pick the contract to buy.

### Selection criteria
1. **Expiry**: nearest expiry at least 2 days away (avoids gamma/theta blow-up at expiry)
2. **Strike**: within 3 strikes of ATM, delta closest to 0.55 (slightly ITM: less theta, tracks the underlying)
3. **Liquidity**: spread ≤ 3%, OI ≥ 10 lots, volume ≥ 2 lots (25% in early session)

### Option quality filters (Dhanvaan / Core Value Research rules)

**Buyer trap filter:** Skip if `average_price > 0` (session VWAP from exchange) and `LTP < VWAP × 0.98`. Spot may be breaking out but the option has been sold down — retail entering here gets trapped.

**OI direction:** Compare `oi` vs `previous_oi` from the chain:
- For CE (long): `SHORT_COVERING` (OI falling) = best; `NEW_SHORT_ENTRY` (OI rising) = riskier
- For PE (short): `SHORT_BUILDUP` (OI rising) = best

**Wall OI rising:** If OI is building at the opposing wall (call wall for longs, put wall for shorts) by 5%+ — institutional selling at a key level. Chain adjustment is penalised −3 points.

**PCR regime:** PCR > 1.5 = BULLISH (market hedged to downside, supports bulls). PCR < 0.7 = BEARISH (heavy call sellers).

**Live option VWAP:** In the live engine, `average_price` from `/marketfeed/quote` is the exchange-computed session VWAP of the option contract. Quality labels:
- `✓✓ SHORT-COVERING BLAST`: option above VWAP + OI unwinding
- `✓ above VWAP`: option above its session VWAP
- `⚠ below VWAP`: potential buyer trap (shown as a warning)

### Premium plan (trade plan)

| Level | Computation |
|---|---|
| **Entry** | Limit order at the ask |
| **Stop loss** | Uses the signal's own delta-adjusted stop (`opt["stop"]` from option_plan) — typically 10-25% of premium. |
| **Target 1 (T1)** | Underlying moves 1.5R in your favour, converted through delta + gamma, minus theta drag for 1.5 hours |
| **Target 2 (T2)** | Underlying moves 3R, same conversion |
| **Sizing** | `lots = floor(risk_per_trade / actual_1_lot_loss)`. Every trade risks approximately Rs 1,000 |
| **Quality check** | T1 reward/risk ≥ 0.8 after spread and theta. If not achievable, signal is dropped |

**Root-cause fix for stop loss:**
Before this fix, the stop was computed as `entry − LOSS_LIMIT / lot` = Rs 500 / lot. For large-lot options (ASTRAL lot=425), that gave Rs 1.18/unit stop on a Rs 41 option = **2.9% stop** — hit in one market tick. The fix uses `opt["stop"]` which is computed by the option plan as `entry − delta × underlying_risk` — a delta-adjusted, meaningful 10-25% stop. The loss budget per trade is now Rs 1,000 (calibrated against real data: Rs 1,000 gave PF 2.05 vs Rs 500 at PF 1.72).

---

## 11. Paper trader

The paper trader runs alongside the live engine in the same poll cycle. It enforces strict risk discipline: one trade per signal lifecycle, Rs 1,000 maximum planned risk per trade, Rs 5,000 hard daily net loss limit, and automatic lot sizing for index options.

**Strategy version: v2.1** — stamped on every trade.

### Phase 2 risk controls (single source of truth)

| Setting | Value | Description |
|---|---|---|
| Starting capital | Rs 75,000 | Virtual book starting value |
| Max planned loss per trade | **Rs 1,000** | Hard risk budget per paper trade |
| Max daily net loss | **Rs 5,000** | Triggers trading halt + protective liquidation |
| Index premium budget | **Rs 20,000** | Premium capital allocated per index trade |
| Max concurrent positions | 3 | Subject to capital and risk constraints |
| Trades per signal lifecycle | **1** | One confirmed signal → at most one paper trade ever |
| Re-entry after exit | **Never** | Consumed signal IDs are permanently blocked |

### Signal deduplication — one trade per signal lifecycle

Every confirmed signal receives a stable `signal_id` (UUID) assigned the first time it enters `self.active`. This ID is:
- Preserved when a faded signal revives (FADED → ACTIVE), so revivals cannot retrade
- Different for genuinely new signal lifecycles (old signal expired from recent, new qualifications, new ID)
- Stored on every `PaperPosition` and written to `paper_journal.csv`

Before opening any trade, `_open()` checks the **ConsumedSignalRegistry**:

1. If the signal_id is already in the registry → **SIGNAL_ALREADY_TRADED** → skip (no position, no capital change)
2. If not consumed → proceed with capital/risk/stop checks
3. On successful trade open → `mark_consumed()` writes the record to `out/consumed_signals.json` immediately

The registry is:
- **Persistent**: loaded at startup from `out/consumed_signals.json`; survives process restarts
- **Session-aware**: only today's records are active; yesterday's are preserved but ignored
- **Idempotent**: calling `mark_consumed()` twice for the same ID is safe
- **Auditable**: every entry attempt (opened or rejected) is logged with an explicit `EntryRejectionReason`

**Consequence:** replaying the same signal 100 times across 100 polls creates exactly one paper trade.

### Risk-budget stop calculation

The stop price is derived from **both** the signal's delta-adjusted stop and the Rs 1,000 risk cap:

```
pct_floor_stop   = entry × (1 − opt_max_loss_pct / 100)   # 35% of premium floor
risk_cap_stop    = max(entry − 1000 / total_qty, pct_floor_stop)
final_stop       = max(signal_stop, risk_cap_stop)          # tighter wins
planned_risk_rs  = (entry − final_stop) × total_qty         # must be ≤ Rs 1,000
```

If `final_stop` results in a stop distance below `MIN_STOP_PCT = 5%` of the premium, or inside the bid-ask spread, the trade is **skipped** — the system never widens the stop beyond Rs 1,000 to force a trade.

Risk audit fields stored on every position and journal row: `planned_risk_rs`, `risk_budget_rs`, `signal_stop_px`, `risk_cap_stop_px`.

### Index position sizing — Rs 20,000 premium budget

For index signals (NIFTY, BANKNIFTY, SENSEX), the paper trader allocates up to Rs 20,000 of premium capital:

```
premium_per_lot  = entry_ask × contract_lot_size
n_lots           = floor(20,000 / premium_per_lot)      # integer lots
total_qty        = n_lots × contract_lot_size
```

Both constraints must pass independently:

```
budget_lots  = floor(20,000 / premium_per_lot)          # premium budget
capital_lots = floor(available_capital / (entry × lot)) # affordability
risk OK?     = (entry − final_stop) × total_qty ≤ 1,000 # Rs 1,000 limit
final_lots   = min(budget_lots, capital_lots)            # risk checked last
```

If `n_lots = 0` (option too expensive for even 1 lot within Rs 20,000): skip.

Stock signals always use **1 lot** (lot_size = contract_lot_size); the index budget does not apply.

**Example — NIFTY at Rs 100/unit, lot = 75:**
- premium_per_lot = Rs 7,500 → `n_lots = floor(20,000 / 7,500) = 2`
- total_qty = 150, deployed = Rs 15,000
- risk_cap_stop = 100 − 1000/150 = 93.33 → stop distance 6.67% ✓
- planned_risk = Rs 1,000 ✓

**Example — expensive contract at Rs 300/unit, lot = 75:**
- premium_per_lot = Rs 22,500 > Rs 20,000 → `n_lots = 0` → trade skipped ✓

### Daily net loss limit — Rs 5,000

The daily limit uses net P&L (realised + unrealised), not gross:

```
daily_net_pnl = (total_pnl_rs − total_costs_rs)        # net realised
              + sum((ltp − entry) × qty − est_costs)    # net unrealised
```

When `daily_net_pnl ≤ −5,000`:
1. All pending signals are cleared immediately
2. All new entries are blocked for the rest of the session
3. **Protective liquidation** (`_enforce_daily_loss_limit`) closes all open positions at current bid prices with slippage applied
4. The breached state is persisted through process restarts

The limit resets only at the start of a new trading session. Actual realised losses from gaps may exceed Rs 5,000 — this is reported transparently, not capped.

### Entry gates (all must pass in order)

| Gate | Rejection reason |
|---|---|
| signal_id not consumed | `SIGNAL_ALREADY_TRADED` |
| Daily net loss ≤ −Rs 5,000 | `DAILY_LOSS_LIMIT` |
| Open positions < 3 | `MAX_POSITIONS_REACHED` |
| Available capital ≥ trade cost | `INSUFFICIENT_CAPITAL` |
| entry_px ≥ Rs 3/unit | `INVALID_OPTION` |
| stop distance ≥ 5% of premium | `STOP_TOO_TIGHT` |
| stop distance > bid-ask spread | `STOP_TOO_TIGHT` |
| planned_risk_rs ≤ Rs 1,000 | `RISK_BUDGET_EXCEEDED` |
| aggregate risk cap (if set) | `AGGREGATE_RISK_CAP` |
| Rank ≥ 55, RVOL ≥ 1.2 | pre-filter in `_rank_signals` |
| Not a buyer trap | pre-filter in `_rank_signals` |
| Quote age < 30 s | `STALE_QUOTE` (logs warning, proceeds as LTP_ONLY) |
| Index: n_lots ≥ 1 | `ZERO_LOTS_AFFORDABLE` |

### Take profit and trailing stop (Rs 1,500 target)

```
Entry → Phase: ACTIVE
   │
   ├── LTP ≤ final_stop           → STOP_HIT (exit at stop_px or at LTP if gapped below)
   │
   └── LTP ≥ profit_target_px (+Rs 1,500)
           │
           ├── Signal still active → Phase: TRAILING
           │       trail_stop = profit_target_px       (Rs 1,500 locked)
           │       next_target = trail_stop + Rs 300/lot
           │
           │   On each Rs 300 ratchet:
           │       trail_stop = old next_target
           │       next_target += Rs 300/lot
           │
           │   Exit when: LTP ≤ trail_stop OR signal weakens OR 15:15
           │
           └── Signal already weak → TARGET_HIT (exit at profit_target_px, +Rs 1,500)
```

Stop cooldowns (time-based, separate from signal-lifecycle dedup):
- After STOP_HIT: 25-minute cooldown before re-entry on the same symbol/side
- After TRAIL_STOP: 15-minute cooldown (momentum reversed)

### Paper trader log output examples

```
PAPER OPEN  LONG NIFTY  25 Apr 2026 22200 CE
   entry 100.00  SL 93.33 (-Rs 1,000 / budget Rs 1,000  stop 6.7%)
   TGT 110.00  [2 lots x 75 = 150 units  budget Rs 20,000  deployed Rs 15,000]
   lot 150  cost Rs 15,000  rank 85.1  ABOVE VWAP  [LTP_ONLY]
   |  capital Rs 460,000  sig=a3f2c1b0

PAPER SKIP [SIGNAL_ALREADY_TRADED]  LONG NIFTY  id=a3f2c1b0

PAPER SKIP [ZERO_LOTS_AFFORDABLE: cost/lot Rs 22,500 > budget Rs 20,000]  LONG BANKNIFTY

PAPER SKIP [STOP_TOO_TIGHT: 2.1% < 5%]  LONG ASTRAL

DAILY LOSS LIMIT BREACHED  net Rs -5,100 (limit -Rs 5,000)
   -- PROTECTIVE LIQUIDATION of 2 open position(s)
PROTECTIVE LIQUIDATION  LONG NIFTY  entry 100.00 -> 95.50  P&L Rs -675  net Rs -680

PAPER OPEN  SHORT ASTRAL  29 Dec 2026 1260 PE
   entry 41.15  SL 35.82 (-Rs 1,000 / budget Rs 1,000  stop 13.0%)
   TGT 44.68  lot 425  cost Rs 17,489  rank 98.5  SC BLAST  [LTP_ONLY]

SIGNAL REGISTRY: loaded 3 consumed signal(s) for 2026-04-01
```

### Journals

`out/paper_trades.json` — live state, written every poll:
- Capital, deployed, realised, unrealised, net P&L
- `total_equity_rs`, `available_capital`, gross realised, transaction costs, net realised
- **Signal dedup stats**: `consumed_today`, `duplicates_prevented`, `audit_events`
- **Daily net P&L**: `daily_net_pnl_rs` (realised + unrealised)
- Open positions with LTP, phase, unrealised P&L, `quote_age_s`, `execution_quality`
- Closed positions with `entry_ask_recorded`, `entry_fill`, `exit_fill`, `max_risk_rs`, `risk_breach_rs`, `planned_risk_rs`, `signal_id`
- `reconciliation_status` (ok / mismatch details)
- Settings footer: `max_loss_per_trade_rs`, `max_daily_loss_rs`, `index_position_budget_rs`, `strategy_version`, `git_sha`

`out/paper_journal.csv` — permanent record (one row per closed trade):
`date, entry_time, exit_time, side, symbol, contract, trade_id, strategy_version, signal_id, entry_ask_recorded, entry_fill, exit_fill, entry_px, exit_px, lot_size, cost_rs, profit_target_px, stop_px, pnl_rs, status, trail_activated, trail_count, locked_pnl_rs, rank, quality, rvol, spread_pct, max_risk_rs, execution_quality, risk_breach_rs, planned_risk_rs, risk_budget_rs, signal_stop_px, risk_cap_stop_px, n_lots, is_index_trade, running_pnl_rs, running_capital`

`out/consumed_signals.json` — persistent signal deduplication registry:
One record per consumed signal per session date: `signal_id, session_date, symbol, side, trade_id, consumed_at, strategy_version`. Older session dates are preserved as archive.
| Quote age | Option quote must not be older than `paper_max_quote_age_s = 30 s` |
| Aggregate risk | Sum of open `max_risk_rs` must not exceed `paper_max_aggregate_risk_rs` (0 = disabled) |

---

## 12. Backtest results and evidence

**How it works:**
```bash
python3 -m quantedge.backtest --download        # ~60 days of 5m candles (~2 min)
python3 -m quantedge.backtest                   # run all variants, compare
python3 -m quantedge.backtest --variants PROD,PROD-I,PROD-S
python3 -m quantedge.backtest --explain-costs   # cost breakdown: spread, theta, time-of-day, OI state
python3 -m quantedge.backtest --quality-check   # flag instruments with no data, NaN OI, or < 5 bars/day
```

The `ab_test()` function runs a **champion/challenger comparison**: by default, champion = current production variant, challenger = same with risk_scale=1.5. It returns a verdict of `PROMOTE_CHALLENGER` or `KEEP_CHAMPION` based on out-of-sample net R, profit factor, and standard error.

Walk-forward on 38 sessions (Oct–Dec 2026): first 60% in-sample, last 40% out-of-sample. Entries at next-bar open. Option costs modelled per trade (spread + charges + theta).

**Out-of-sample results (net R per trade after modelled costs):**

| Variant | Signals/day | Gross R | Net R | PF | Green days |
|---|---|---|---|---|---|
| Old rules (1R/2R/30 min) | 85 | +0.044 | −0.097 | 0.73 | 12% |
| **Current rules (1.5R/3R/2h, new engines)** | **66** | **+0.063** | **−0.032** | **0.89** | **25%** |
| Current rules, stocks only | 64 | +0.055 | −0.039 | 0.87 | 25% |
| Current rules, **indices only** | **3** | **+0.349** | **+0.211** | **2.25** | **60%** |

**What the evidence says:**
1. Stock option signals have no edge after costs. Gross R is +0.06/trade; option costs (spread, theta, charges) are ~0.10R. The gap is not bridged by any rule variant tested.
2. Index signals are the only net-positive subset — NIFTY, BANKNIFTY, SENSEX CE/PE — but only 28 trades in 16 sessions. Not statistically significant (t ≈ 1.8).
3. The current rules (wider stop ×2, targets 1.5R/3R, 2-hour time stop) improved net R by +65% vs the old rules. This was consistent in both in-sample and out-of-sample.
4. Mood alignment, minimum alignment gate, and regime filter all helped reduce signals but did not create an edge.
5. `stock_signals = False` in `config.py` runs index-only. Recommended until paper trader journals show consistent profitability.
6. `--explain-costs` breaks down cost drag by block (STOCK/INDEX), time of entry (09:xx best, 14:xx worst), OI state (SHORT_COVERING +0.17R; LONG_BUILDUP −0.13R), and early vs normal session.

---

## 13. The dashboard

A local read-only web page at `http://127.0.0.1:8080`, refreshing every 5 seconds. Holds no Dhan credentials, makes no Dhan calls, serves only `out/` files, binds to 127.0.0.1 only.

### Start it
```bash
python3 -m quantedge.dashboard                # foreground
./scripts/autostart.sh install-dashboard      # persistent launchd job
./scripts/autostart.sh uninstall-dashboard    # remove
```

### What you see

**Header:** last scan time, freshness badge (green < 1 min, amber < 3 min, red stale), instruments scored, engine type badge (LIVE / candle). The engine pill also shows the **feed mode** (`websocket` or `rest`) and turns amber with a stale instrument count if the WebSocket feed has stale data.

**Market mood:** Score gauge −100 to +100, NIFTY / BANKNIFTY / VIX values, breadth %, OI bias, component scores. Explanation of which side is favoured.

**Index signals (NIFTY / BANKNIFTY / SENSEX):** Live watch line per index (price, day %, activity, velocity, main fail reason). Contract cards for active index signals.

**Top F&O stock longs (buy CE) / shorts (buy PE):** One card per pick:
- Symbol, score, OI state, RVOL, relative strength vs NIFTY
- **BUY [symbol] [contract]** — entry, stop loss, T1, T2
- Cost per lot, max loss per lot, sizing (lots), risk budget
- Delta, IV, spread, OI, volume
- **Option quality**: `✓✓ SHORT-COVERING BLAST` / `✓ above VWAP` / `⚠ below VWAP (buyer trap?)`
- Option OI: state, session change, wall OI rising warning, PCR regime
- Exit rules

**Paper Trader:**
- Capital bar: **Total Equity** (capital + deployed), **Available Capital** (after open costs), Deployed, Realised, Unrealised, Net
- Gross realised, transaction costs, and net realised P&L shown separately
- Performance row: profit factor, avg win Rs, avg loss Rs, max drawdown Rs
- **Daily loss limit warning** banner when `daily_limit_active = true`
- Open positions with live LTP, unrealised P&L, `quote_age_s`, and `execution_quality` (phase shows `ACTIVE` or `🔒 TRAIL` with locked Rs amount)
- Closed positions: `entry_ask_recorded`, `entry_fill`, `exit_fill`, `max_risk_rs`, `risk_breach_rs`, `execution_quality` columns
- **Reconciliation alert** banner when `reconciliation_status.ok == false`
- Settings footer: `stop_model`, entry/exit slippage, `strategy_version`, `git_sha`, `max_daily_loss_pct`

**System Health (🩺):** A dedicated health card shows:
- Feed state: healthy/stale · feed mode (WebSocket/REST) · age in seconds
- Universe coverage: `universe_size`, `last_poll_received`, `last_poll_usable`, `ctx_loaded`
- Ledger: reconciliation status · trades in memory vs journal
- Open position quote ages: flags positions with stale LTPs (> 30 s)
- Risk breaches and daily loss limit status

**Recent live signals:** Signals that stopped qualifying, with live premium tracking and final status (T1 HIT / T2 HIT / STOPPED / FADED / BREAKEVEN). Trail exits show amber (`TRAIL_STOP`) or green (`TRAIL_WEAK_EXIT`) styling.

**Scan timeline:** Every scan showing mood, longs, shorts, indices.

**Outcome journal:** Today's and all-time stats (net R per trade after costs, win rate, profit factor).

**Scanner log:** Last 40 lines.

---

## 14. Auto-start (macOS launchd)

```bash
./scripts/autostart.sh install              # scanner: Mon-Fri 09:00
./scripts/autostart.sh install-dashboard    # dashboard: at login, keeps running
./scripts/autostart.sh status               # check state
./scripts/autostart.sh uninstall            # remove scanner job
./scripts/autostart.sh uninstall-dashboard  # remove dashboard job
./scripts/autostart.sh dry-run              # print plist without installing
```

The scanner job runs `python3 -m quantedge --auto` with `caffeinate` so the Mac stays awake. It restarts automatically if it crashes. The dashboard job starts at login and auto-restarts.

**What --auto does each trading day:**

| Time | Action |
|---|---|
| **09:00** | Load instrument master + universe (221 instruments). Prove token + candle+OI feed. Send "Ready" notification. If token invalid: notify and retry every minute, picks up new token from `.env` automatically. |
| 09:00–09:15 | Wait in sleep loop (30 s intervals). |
| **09:15** | Start polling live quotes every 5 seconds. WebSocket feed connects in parallel. |
| ~09:18 | First possible signals (3-min warm-up complete). |
| 14:45 | No new signals. |
| Session end | Paper trader closes all open positions at current LTP (trailing positions exit at max(LTP, trail_stop)). Log points to `paper_journal.csv` for the day's record. |

**Note:** `--auto --engine live` no longer runs `tracker.report()` at session end. The paper journal (`paper_trades.json` + `paper_journal.csv`) is the operational record and is written continuously. Use `--paper-report` for on-demand analysis.

**Requirements:** You are logged in. Clock is on IST. `.env` has today's token. Mac is awake or wakes by 09:00.

---

## 15. Watching the logs

```bash
tail -f logs/quantedge.log                            # live: signals and heartbeats
tail -f logs/quantedge.err.log                        # errors and progress
tail -f logs/quantedge.log logs/quantedge.err.log     # both together
```

**Key log messages:**

| Message | Meaning |
|---|---|
| `09:01 Ready: 221 F&O stocks, Dhan token and candle+OI feed OK.` | Prep succeeded |
| `09:15:01 live engine ready: context for 221 stocks. Polling every 5s.` | Live engine started |
| `📋 Paper trader ready: capital Rs 75,000...` | Paper trader initialised |
| `SIGNAL REGISTRY: loaded N consumed signal(s) for YYYY-MM-DD` | Consumed signals restored on restart |
| `[WS] connected. Subscribed 221 instruments.` | WebSocket feed live |
| `[WS] stale (12 s) → REST fallback` | Feed health event, REST takes over |
| `[09:20:08] LIVE MOOD BEARISH (-31) NIFTY -0.38%` | Pick list changed, details follow |
| `>>> BUY ASTRAL 1260 PE lot 425 ENTRY 41.15 SL 35.82 T1 44.68 T2 48.21` | Live signal shown |
| `📋 PAPER OPEN SHORT ASTRAL entry 41.15...` | Paper trade entered |
| `PAPER SKIP [SIGNAL_ALREADY_TRADED]  LONG NIFTY  id=a3f2c1b0` | Signal already consumed this session |
| `PAPER SKIP [ZERO_LOTS_AFFORDABLE: cost/lot Rs 22,500 > budget Rs 20,000]` | Index too expensive for even 1 lot |
| `DAILY LOSS LIMIT BREACHED  net Rs -5,100 — PROTECTIVE LIQUIDATION` | Daily limit hit, all positions closed |
| `📋 TRAIL STARTED / TRAIL RATCHET ↑` | Trailing stop engaged / ratcheted up |
| `📋 PAPER STOP_HIT 🛑 / TARGET_HIT 🎯 / TRAIL_STOP 🔒` | Trade exited |
| `📋 PAPER RECOVERY: restored 1 open position(s) from paper_trades.json` | Restart recovery |
| `⚠ Daily loss limit active — no new entries` | Rs 5,000 daily net loss cap reached |
| `[10:30:00] live ok | polls 180 | shown 2 | mood BEARISH -32` | Minute heartbeat |
| `Dhan token invalid or expired. Update in .env (retrying every minute).` | Paste fresh token |
| `No usable data for 3 consecutive scans...` | Exchange holiday or data outage |

---

## 16. Output files

### `out/live_state.json`
Written every poll (~5 s). Dashboard reads this. Contains: asof, mood, LONG/SHORT/INDEX signals, paper trader state, index_watch, recent signals, stats, `feed_mode`, `feed_age_s`, `universe_size`, `last_poll_received`, `last_poll_usable`, `ctx_loaded`.

### `out/signals_YYYYMMDD_HHMMSS.json`
Written when the shown picks change OR once per minute as a heartbeat. Used by the outcome journal and backtester.

### `out/paper_trades.json`
Written every poll. Contains: capital summary (`total_equity_rs`, `available_capital`, gross realised, costs, net realised), performance metrics, open positions (with live LTP, phase, `quote_age_s`, `execution_quality`, `planned_risk_rs`), closed positions (with `entry_ask_recorded`, `entry_fill`, `exit_fill`, `max_risk_rs`, `risk_breach_rs`, `signal_id`), **signal dedup stats** (`consumed_today`, `duplicates_prevented`), `daily_net_pnl_rs`, `daily_limit_active`, `reconciliation_status`, settings (`max_loss_per_trade_rs`, `max_daily_loss_rs`, `index_position_budget_rs`, `strategy_version`, `git_sha`).

### `out/paper_journal.csv`
Permanent record of every closed paper trade:
`date, entry_time, exit_time, side, symbol, contract, trade_id, strategy_version, signal_id, entry_ask_recorded, entry_fill, exit_fill, entry_px, exit_px, lot_size, cost_rs, profit_target_px, stop_px, pnl_rs, status, trail_activated, trail_count, locked_pnl_rs, rank, quality, rvol, spread_pct, max_risk_rs, execution_quality, risk_breach_rs, planned_risk_rs, risk_budget_rs, signal_stop_px, risk_cap_stop_px, n_lots, is_index_trade, running_pnl_rs, running_capital`

### `out/consumed_signals.json`
Persistent signal deduplication registry written by `ConsumedSignalRegistry`. One record per consumed signal per session date. Loaded at startup so a process restart cannot reopen a signal that was already traded. Older dates are archived (not loaded). Format:
```json
{
  "consumed": [
    {
      "signal_id": "a3f2c1b0-...",
      "session_date": "2026-04-01",
      "symbol": "NIFTY",
      "side": "LONG",
      "trade_id": "20260401_NIFTY_L_100012_ab3c4d5e",
      "consumed_at": "2026-04-01T10:00:12+05:30",
      "strategy_version": "v2.1"
    }
  ]
}
```

### `out/journal.csv`
Outcome of signals replayed against 5-minute option candles:
`date, signal_time, side, symbol, contract, entry, stop, t1, t2, outcome, exit_price, pnl_r, pnl_rupees, cost_r, net_r, pnl_budget`

**Outcomes:** `T2`, `T1+BE`, `T1+EOD`, `STOP`, `TIME`, `EOD`, `NO FILL`, `SKIP` (premium already at/below stop), `NO DATA`

**net_r** = `pnl_r − cost_r` (after exit half-spread + Rs 60 charges). This is the number to judge signals by, not `pnl_r`.

---

## 17. Universe: stocks + NIFTY + BANKNIFTY + SENSEX

### F&O stocks (218)
Every NSE `FUTSTK` in Dhan's instrument master, excluding test symbols. Uses the nearest-month future at least 2 days from expiry (rolls before the last 2 days). Option chain uses the NSE equity ID.

### NIFTY and BANKNIFTY
Near-month NSE futures (`FUTIDX`). Weekly options for NIFTY (IDX_I 13), monthly for BANKNIFTY (IDX_I 25). Lot sizes: 65 and 30 respectively.

### SENSEX (special proxy)
The SENSEX future on BSE is too thin (many 5m candles with zero volume, price at round numbers). Instead:
- **Price + range**: from SENSEX spot index (IDX_I 51)
- **Volume + OI**: from the NIFTY future (closely correlated, liquid)
- **Options**: weekly BSE SENSEX options (BSE_FNO, OPTIDX), lot size 20

This is flagged as `vol/OI from NIFTY fut` in the dashboard.

---

## 18. Configuration reference

All settings are in `quantedge/config.py`. Change one at a time and judge by the paper journal over many sessions.

### WebSocket feed
| Setting | Default | Effect |
|---|---|---|
| `ws_enabled` | `True` | Prefer WebSocket feed; `False` = REST-only |
| `ws_stale_s` | 10.0 | Fall back to REST if WS snapshot is older than this |
| `ws_fallback_rest` | `True` | Use REST when WS is disconnected or stale |
| `feed_stale_warn_s` | 20.0 | Log a warning when no valid quote received for this long |
| `feed_stale_block_s` | 60.0 | Block new signal entries if feed has been silent this long |

### 15m trend context
| Setting | Default | Effect |
|---|---|---|
| `use_15m_filter` | `True` | Require 15m trend to agree with signal direction |
| `m15_ema_fast` | 8 | Fast EMA period (8 × 15m ≈ 2-hour view) |
| `m15_ema_slow` | 21 | Slow EMA period (21 × 15m ≈ 5-hour view) |
| `m15_lookback_days` | 3 | History needed for 15m warm-up |

### Live engine
| Setting | Default | Effect |
|---|---|---|
| `live_chain_per_cycle` | 3 | Chain calls per 5s poll. 3 = options attach to new signals in 5-15s (was 20-30s with 1). |
| `live_window_s` | 180 | 3-minute evaluation window for all gates |
| `live_min_vel_atr` | 0.5 | 3-min price move (stocks) in ATR units |
| `live_min_burst` | 2.0 | 3-min volume vs normal (stocks) |
| `live_max_ext_atr` | 0.3 | Distance from day extreme (stocks) |
| `live_persist_polls` | 2 | Consecutive passing polls before signal shows |
| `live_drop_polls` | 3 | Consecutive failing polls before signal fades |
| `index_live_max_ext_atr` | 2.5 | Distance from day extreme (indices) |
| `index_live_min_vel_atr` | 0.25 | 3-min velocity (indices) |
| `index_live_min_burst` | 1.3 | Volume burst (indices) |
| `index_live_min_context` | 15.0 | 5m composite context required (indices) |
| `index_live_min_rvol` | 0.7 | Day RVOL floor (indices) |

### Signal engines
| Setting | Default | Effect |
|---|---|---|
| `zlema_len` | 34 | ZLEMA period (zero-lag EMA, from QuantEdge v0.3) |
| `liq_len` | 20 | Lookback for liquidity sweeps (20-bar prior high/low) |
| `sweep_min_atr` | 0.10 | Minimum sweep depth in ATR to count |
| `compress_thr` | 0.75 | ATR ratio below this = COMPRESSION, signal blocked |
| `expand_thr` | 1.25 | ATR ratio above this = EXPANSION |
| `trend_slope_thr` | 0.20 | ZLEMA slope threshold for TREND regime |
| `er_regime_thr` | 0.25 | Efficiency ratio threshold for TREND regime |
| `ut_multiplier` | 1.5 | ATR multiplier for UT Bot trailing stop |
| `min_aligned` | 4 | Minimum of 7 engines that must agree (stocks) |
| `use_regime_filter` | True | Block COMPRESSION signals (stocks) |
| `use_ut_bot` | True | Require UT Bot state alignment |
| `use_min_engines` | True | Require `min_aligned` engine agreement |
| `min_composite` | 55.0 | Minimum composite score (stocks) |
| `min_roc_atr` | 0.8 | Minimum 6-bar move in ATR (stocks) |
| `min_rvol_cum` | 1.2 | Minimum cumulative RVOL (stocks) |
| `min_er` | 0.35 | Minimum efficiency ratio (stocks) |

### Index-specific gate thresholds
| Setting | Default | Equivalent stock threshold |
|---|---|---|
| `index_min_composite` | 45.0 | 55.0 |
| `index_min_er` | 0.22 | 0.35 |
| `index_min_roc_atr` | 0.55 | 0.80 |
| `index_min_aligned` | 3 | 4 |
| `index_min_oi_score` | 5.0 | 10.0 |

### Trade plan
| Setting | Default | Effect |
|---|---|---|
| `risk_scale` | 2.0 | Stop distance = swing risk × this |
| `t1_r` | 1.5 | T1 at 1.5R |
| `t2_r` | 3.0 | T2 at 3R |
| `risk_per_trade` | 1000 | Rs per trade for sizing (`lots = budget / max_loss_per_lot`) |
| `charges_per_lot` | 60 | Rs brokerage+taxes per lot (for journal net R) |
| `opt_time_stop_bars` | 24 | 24 × 5m = 2-hour time stop |
| `opt_target_delta` | 0.55 | Preferred option delta (slightly ITM) |
| `opt_min_dte` | 2 | Skip expiry < 2 days away |

### Option quality
| Setting | Default | Effect |
|---|---|---|
| `opt_vwap_trap_thr` | 0.02 | Skip option if LTP > 2% below its session VWAP |
| `opt_wall_oi_guard` | True | Penalise (+5% OI at opposing wall = institutional selling) |
| `live_opt_vwap_gate` | True | Flag option below VWAP in live engine |

### Market mood
| Setting | Default | Effect |
|---|---|---|
| `mood_neutral_band` | 25 | Below this = NEUTRAL, no ranking change |
| `mood_strong` | 50 | At/above this = STRONG, counter-mood signals face extra gates |
| `mood_bonus_max` | 8.0 | Rank points for aligned/counter signals at |mood| = 100 |
| `mood_counter_rs` | 1.0 | Counter-mood signal needs RS vs NIFTY ≥ 1% |

### Paper trader
| Constant / Setting | Value | Description |
|---|---|---|
| `PROFIT_TARGET_RS` | Rs 1,500 | Take-profit per trade |
| `LOSS_LIMIT_RS` | Rs 1,000 | Per-trade stop loss budget (backward-compat constant) |
| `TRAIL_STEP_RS` | Rs 300 | Trailing ratchet step after TP hit |
| `MAX_POSITIONS` | 3 | Max concurrent paper positions |
| `MIN_RANK` | 55 | Minimum signal rank for entry |
| `MIN_RVOL` | 1.2 | Minimum RVOL for entry |
| `MIN_ENTRY_PX` | Rs 3 | No penny options |
| `MIN_STOP_PCT` | 5% | Stop must be ≥ 5% of option entry |
| **`paper_max_loss_per_trade_rs`** | **Rs 1,000** | **Maximum planned loss per trade (Phase 2 risk budget)** |
| **`paper_max_daily_loss_rs`** | **Rs 5,000** | **Hard daily net loss limit — overrides pct when > 0 (Phase 2)** |
| **`index_position_budget_rs`** | **Rs 20,000** | **Premium capital per index trade (Phase 2)** |
| **`paper_max_positions`** | **3** | **Maximum concurrent positions (Phase 2 explicit config)** |
| **`paper_max_trades_per_signal`** | **1** | **One paper trade per confirmed signal lifecycle (Phase 2)** |
| **`paper_allow_same_signal_reentry`** | **False** | **Block re-entry for consumed signal IDs (Phase 2)** |
| `paper_max_daily_loss_pct` | 6.0% | Legacy pct-based limit — only used if `paper_max_daily_loss_rs = 0` |
| `paper_pending_timeout_s` | 90.0 | Max wait for option data before abandoning a pending entry |
| `paper_entry_slippage_pct` | 0.0% | Adverse slippage at entry above ask (0 = no slippage) |
| `paper_exit_slippage_pct` | 0.0% | Adverse slippage at exit below LTP/bid (0 = no slippage) |
| `paper_max_quote_age_s` | 30.0 | Reject entries when option quote is older than this |
| `paper_max_aggregate_risk_rs` | 0.0 | Cap total open `max_risk_rs` across all positions (0 = disabled) |

---

## 19. Tests

```bash
python3 -m unittest discover -s tests       # 353 tests, ~3 s, no network
```

| Test file | Coverage |
|---|---|
| `test_quantedge.py` | Signal scoring (7 engines), gates, OI states, early session, option plan, outcome simulator, market mood, schedule logic, dashboard HTTP |
| `test_live.py` | Live engine gates, two-poll confirmation, top-3 cap, notifications, dropping after fade, premium tracking, re-qualifying signal, index signals, wall OI guard |
| `test_indices.py` | Index entries (IDs, segments, lots, NIFTY before SENSEX), SENSEX proxy, all-segment polling, index chain expiries |
| `test_rules_v3.py` | v3 rule changes: wider stops, signal stop as stop_px, sizing, one-trade-per-window deduplication, net R after costs, option quality, scan non-stacking |
| `test_paper_trading.py` | Transaction costs, entry at executable ask price, capital allocation, stop-loss execution (gap-down model), trailing ratchet, restart recovery, daily loss limit, performance metrics, feed health, pending timeout, market-close exits |
| `test_blockers.py` | WebSocket segment mapping, packet parsing, disconnect/truncated/text frame handling, snapshot vs REST, backtest data quality, `explain_negative_expectancy()` |
| `test_index_gates.py` | Config hierarchy (index vs stock thresholds), `gate_fails()` `is_index` flag, COMPRESSION blocked/allowed, stock unchanged |
| `test_ws_live.py` | WS snapshot → live poll integration, feed state transitions, REST fallback, stale detection |
| `test_ledger_integrity.py` | Trade IDs, restart recovery, reconciliation (memory vs journal), capital accounting |
| `test_phase_c_to_h.py` | Realistic execution: `entry_ask_recorded` vs `entry_fill`, slippage, `exit_fill`, `ExecutionQuality`, quote-age stale blocking, `risk_breach_rs`, aggregate risk cap, champion/challenger `ab_test()` |
| `test_schema_and_versions.py` | Schema migration, `strategy_version` and `git_sha` stamped on trades, `build_state()` coverage fields, `paper_trades.json` read exactly once |
| **`test_signal_dedup.py`** | **Phase 2: ConsumedSignalRegistry unit tests (persist/reload, idempotency, session date isolation, corrupted JSON), 1-trade-per-signal (100 polls → 1 trade), blocked after stop-loss/target/restart, legacy empty signal_id bypasses, signal_id on position and journal** |
| **`test_risk_controls.py`** | **Phase 2: planned_risk_rs ≤ Rs 1,000 always, risk-cap stop formula, stop-too-tight skipped, risk breach on gap, actual P&L never capped; daily limit at exactly -5000/-5001/4999, unrealised included, restart preserves limit, protective liquidation** |
| **`test_index_sizing.py`** | **Phase 2: Example A (ask=100, lot=75 → n=2, qty=150), Example B (ask=300 → n=0 → skip), budget never exceeded, integer lot count, BANKNIFTY lot=15, stock always 1 lot, is_index_trade flag, capital/risk/zero-lot constraints, concurrent index positions** |

The `tests/` folder also contains **diagnostic scripts** (`analyse_today_paper.py`, `diagnose_index_signals.py`, `sweep_stop_loss.py`, etc.) that run against real `out/` data for calibration. They are not part of the test suite.

---

## 20. Troubleshooting

| Symptom | Fix |
|---|---|
| `auth failed (401) DH-901` | Token expired — paste fresh token into `.env` |
| `not a trading weekday or session is over` | Normal after hours. Use `--asof` to replay or `--force` to override |
| Dashboard badge red (stale) | Scanner not running — `./scripts/autostart.sh status` and check err log |
| No index signals firing | Indices are more selective (2.5 ATR distance gate). They fire on sharp directional moves, not in ranging/mid-session conditions |
| Paper trader not trading anything | Check `logs/quantedge.log` for `PAPER` messages. Signals may be failing `SIGNAL_ALREADY_TRADED` (already traded this lifecycle), `ZERO_LOTS_AFFORDABLE` (index too expensive), `STOP_TOO_TIGHT`, `RISK_BUDGET_EXCEEDED`, or `DAILY_LOSS_LIMIT`. |
| Paper position losing more than Rs 1,000 | Gap-down slippage: option gapped below the stop level before the 5-second poll caught it. Rs 1,000 is the *planned* risk at entry, not a cap on actual loss. `risk_breach_rs` in the journal records the overage. |
| "SIGNAL_ALREADY_TRADED" in logs | Correct behaviour: the same signal lifecycle cannot generate more than one paper trade. Check `out/consumed_signals.json` to see the registry. |
| "ZERO_LOTS_AFFORDABLE" for index signal | The index option is too expensive per lot for the Rs 20,000 budget (e.g. BANKNIFTY at Rs 300/unit × lot 75 = Rs 22,500 > Rs 20,000). Wait for a cheaper strike, or temporarily increase `index_position_budget_rs`. |
| "DAILY LOSS LIMIT BREACHED" in logs | Rs 5,000 net daily loss hit; protective liquidation fires and all entries are blocked for the session. The limit resets the next trading day. |
| Dashboard engine pill amber | WebSocket feed has stale instruments. Check `[WS]` lines in `quantedge.err.log`. REST fallback is active. |
| `[WS] stale → REST fallback` repeated | Possible network or Dhan WS endpoint issue. Set `ws_enabled = False` in config to stay on REST-only. |
| Reconciliation alert on dashboard | In-memory trade count differs from `paper_journal.csv`. Usually harmless after a mid-session restart. Check `out/paper_trades.json` → `reconciliation_status` for details. |
| `Cannot bind 127.0.0.1:8080` | Old dashboard still running — `lsof -nP -iTCP:8080 \| awk 'NR>1{print $2}' \| xargs kill` |
| `non-default argument follows default argument` | Old papertrader.py with wrong dataclass field ordering — upgrade to latest code |
| `tz-naive and tz-aware subtraction` | Old pending queue code — upgrade to latest code |

---

## 21. Uninstalling

```bash
./scripts/autostart.sh uninstall             # remove scanner job
./scripts/autostart.sh uninstall-dashboard   # remove dashboard job
# then delete the project folder if desired
```

The `legacy/` folder contains original Pine scripts (QuantEdge v0.3.1 and v0.4) and OI service. They are not used by the scanner and can be deleted.

---

*Research tool. Heuristic scores, not validated for profit. Option levels are model estimates from chain greeks. This is not investment advice and no orders are ever placed. Paper-trade first. Let the journal collect at least 100 filled trades before considering real money.*

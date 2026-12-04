# QuantEdge: Dhan intraday F&O live scanner + paper trader

A fully autonomous intraday system that scans all 221 NSE F&O instruments (218 stocks + NIFTY + BANKNIFTY + SENSEX) using **only Dhan APIs**, shows the **top 3 stock longs**, **top 3 stock shorts**, and **up to 3 index signals** every 5 seconds, and runs a **paper trader** that automatically enters and trails the best signals with real option premium tracking.

**What it does**
- Polls Dhan's live quote API every 5 seconds for all instruments
- Signals appear within 10 seconds of a qualifying move (not 5-7 minutes late)
- Each signal comes with the exact option to buy: contract, entry limit, stop loss, take profit Rs 1,500, trailing stop, lot size, and cost
- Paper trader auto-enters qualifying signals, tracks live option premiums, and trails profits
- Local dashboard at `http://127.0.0.1:8080` refreshes every 5 seconds showing all of this
- Fully read-only: no orders are ever placed
- 87 offline unit tests cover all major components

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
                 └────────────────────────────────────────────────────┘
                                        │
                 ┌──────────────────────▼─────────────────────────────┐
                 │                LIVE ENGINE  (live.py)               │
                 │  polls 221 instruments every 5 s                   │
                 │  builds 3-min snap buffer per instrument            │
                 │  refreshes 5m candle context in background          │
                 └──┬──────────────────────────────────────────┬──────┘
                    │                                          │
         ┌──────────▼──────────┐                   ┌──────────▼──────────┐
         │  SIGNAL ENGINE      │                   │  PAPER TRADER       │
         │  7 engines scored   │                   │  (papertrader.py)   │
         │  regime-adaptive    │                   │  auto-enters signals│
         │  3 layers of gates  │                   │  Rs 1,500 TP + trail│
         │  mood adjustment    │                   │  live LTP via quote │
         └──────────┬──────────┘                   └──────────┬──────────┘
                    │                                          │
         ┌──────────▼──────────────────────────────────────────▼──────────┐
         │                      out/  folder                               │
         │  live_state.json  signals_*.json  paper_trades.json            │
         │  journal.csv      paper_journal.csv                            │
         └─────────────────────────────┬───────────────────────────────────┘
                                       │
                 ┌─────────────────────▼─────────────────────┐
                 │          DASHBOARD  (dashboard.py)         │
                 │  http://127.0.0.1:8080  refreshes 5 s     │
                 │  mood · signals · paper P&L · journal       │
                 └────────────────────────────────────────────┘
```

**Data flow every 5 seconds:**
1. `LiveEngine.poll()` calls `/marketfeed/quote` for all 221 futures + tracked option IDs in one request (~0.3 s)
2. Each stock/index is evaluated across 7 scoring engines using 3 minutes of live snapshots
3. Signals that pass all gates appear in the top-3 lists
4. `attach_options()` calls `/optionchain` for the 3 best new signals (3 chain calls per poll = 3× faster than before)
5. The paper trader gets priority LTP updates for all open positions via the same quote call
6. `out/live_state.json` is atomically written every poll
7. The dashboard reads it every 5 seconds

---

## 2. File layout

```
dhan-stocks-finder/
├── README.md                   this file
├── requirements.txt            pandas, numpy, requests
├── .env                        Dhan credentials (never commit)
├── .env.example                template
│
├── quantedge/                  all application code
│   ├── config.py               every threshold and weight in one place
│   ├── signals.py              7 scoring engines, regime detection, gates
│   ├── live.py                 live quote-polling engine + LiveSignal lifecycle
│   ├── papertrader.py          paper trading: auto-entry, trailing stop, journal
│   ├── mood.py                 market mood (index + breadth + OI bias + VIX)
│   ├── universe.py             F&O stock list + NIFTY/BANKNIFTY/SENSEX universe
│   ├── frames.py               5m candle fetch (SENSEX: index price + NIFTY proxy)
│   ├── option_plan.py          option contract selection and premium plan
│   ├── optionchain.py          chain OI context: PCR, walls, wall-OI-rising
│   ├── scanner.py              candle scan engine, CLI, --auto loop
│   ├── backtest.py             38-session walk-forward backtest
│   ├── tracker.py              outcome journal: replay options on 5m candles
│   ├── dhan_client.py          rate-limited Dhan API client
│   ├── dashboard.py            local HTTP server for the dashboard
│   ├── dashboard.html          the dashboard page
│   └── states.py               enums (OIState, PaperPhase, LivePositionStatus…)
│
├── tests/
│   ├── test_quantedge.py       signal scoring, gates, mood, options, dashboard (46 tests)
│   ├── test_live.py            live engine gates, options, indices, paper (20 tests)
│   ├── test_indices.py         index universe, SENSEX proxy, chain segments (9 tests)
│   └── test_rules_v3.py        v3 rule changes: wider stops, sizing, tracker (12 tests)
│
├── scripts/
│   └── autostart.sh            launchd install/uninstall for scanner and dashboard
│
├── out/                        created at run time
│   ├── live_state.json         written every poll (dashboard reads this)
│   ├── signals_*.json          per-scan snapshots (1 per changed pick + 1/min)
│   ├── paper_trades.json       paper trader state (open positions, P&L summary)
│   ├── paper_journal.csv       closed paper trades (entry, exit, P&L, trail info)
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
python3 -m unittest discover -s tests          # 87 tests, no network needed
python3 -m quantedge --probe RELIANCE          # live API check
```

---

## 4. Daily routine

**Before 09:00 IST:**
1. Generate a fresh token in Dhan and paste it into `.env`
2. That is the only daily task

**What happens automatically:**
- 09:00: job starts, loads 221-instrument candle context (~70 s), verifies token and OI feed, sends "Ready" notification
- 09:15: live engine starts polling quotes every 5 seconds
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
| `python3 -m quantedge --auto` | Full unattended day: prep at 09:00, live engine, report at 15:35 |
| `python3 -m quantedge --asof "2026-12-01 11:30" --explain` | Replay a past moment (candle scan, no option plan) |
| `python3 -m quantedge --asof "..." --no-chain` | Replay without option chain |
| `python3 -m quantedge --probe RELIANCE` | Check live API response shapes |
| `python3 -m quantedge --report [YYYY-MM-DD]` | Score saved picks against option candles |
| `python3 -m quantedge.dashboard` | Start the dashboard at http://127.0.0.1:8080 |
| `python3 -m quantedge.backtest --download` | Fetch ~60 days of candles for backtesting |
| `python3 -m quantedge.backtest` | Run all variant comparisons |

**All flags:**
`--top N`, `--interval {1,5,15,25,60}`, `--no-chain`, `--no-mood`, `--watch`, `--force`, `--explain`, `--symbols A,B`, `--refresh-master`, `--save`, `--auto`, `--live`, `--engine {live,candle}`, `--report`, `--notify`, `--probe`

---

## 6. How the live engine works

The live engine is the default mode (`--auto` and `--live`). It eliminates the 5-7 minute lag of the candle scan.

### Polling loop (every 5 seconds)
1. **Quote call** — one `POST /v2/marketfeed/quote` returns all 221 futures + all tracked option IDs + paper position option IDs. Response in ~0.3 s.
2. **Snap buffer** — each instrument keeps a rolling 12-minute buffer of `(time, ltp, volume, oi)` snapshots.
3. **Evaluate all** — each instrument is scored for LONG and SHORT using the 3-minute window.
4. **Confirmation** — a signal must pass all gates on **2 consecutive polls** (~10 s) before appearing.
5. **Option attachment** — `live_chain_per_cycle=3` chain calls per poll. Options attach to new signals within 5-15 seconds instead of the old 20-30 seconds.
6. **Paper trader** — runs in the same poll cycle. Priority LTP: open paper positions' option IDs are always in the quote request so their premiums update every 5 seconds even after the signal fades from the live engine.
7. **Write** — `out/live_state.json` is written atomically every poll.

### Lifecycle of a live signal
```
Snap buffer builds (3 min)
        ↓
Passes all 3-layer gates on 2+ polls
        ↓
Option chain called → option plan computed
        ↓
Shown as ACTIVE (>>> BUY ... lot ... ENTRY ... SL ... T1 ... T2 ...)
        ↓
Activity stops for 3 consecutive polls (15 s)
        ↓
Moves to RECENT (live premium still tracked for 90 min)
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
- COMPRESSION (ATR ratio < 0.75): ranging market → signal is **blocked**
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

**Layer 1 — Core momentum (unchanged)**
| Gate | Default | Failure message |
|---|---|---|
| Composite ≥ min | ≥ 55 | `composite +48` |
| Correct side of VWAP | price above/below | `wrong side of VWAP` |
| Not overextended | within 6 ATR | `extended from VWAP` |
| 6-bar move | ≥ 0.8 ATR | `6-bar move +0.31 ATR` |
| Relative volume | ≥ 1.2 | `RVOL 0.85` |
| Efficiency ratio | ≥ 0.35 (after 3+ bars) | `choppy ER 0.21` |
| OI score | ≥ 10 in direction | `OI score +4 < 10` |
| Turnover | ≥ Rs 3 Cr / 12 bars | `illiquid` |

**Layer 2 — New high-quality gates (from Pine indicators)**
| Gate | Threshold | Why |
|---|---|---|
| Regime filter | COMPRESSION blocked | Ranging markets cause most time-stopped signals |
| Min engine alignment | ≥ 4 of 7 engines agree | Forces confluence; kills noisy edge-case signals |
| UT Bot state | Price on right side of ATR stop | Better entry timing than EMA crossover |

**Layer 3 — Live engine specific gates (3-min window)**
| Gate | Stocks | Indices |
|---|---|---|
| 3-min velocity | ≥ 0.5 ATR | ≥ 0.25 ATR |
| Volume burst | ≥ 2.0× normal | ≥ 1.3× normal |
| Distance from day extreme | within 0.3 ATR | within 2.5 ATR |
| VWAP side | correct | correct |
| Last trade age | < 2 min | < 2 min |
| Confirmation polls | ≥ 2 consecutive | ≥ 2 consecutive |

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
| **Stop loss** | Uses the signal's own delta-adjusted stop (`opt["stop"]` from option_plan) — typically 10-25% of premium. See root-cause fix note below. |
| **Target 1 (T1)** | Underlying moves 1.5R in your favour, converted through delta + gamma, minus theta drag for 1.5 hours |
| **Target 2 (T2)** | Underlying moves 3R, same conversion |
| **Sizing** | `lots = floor(risk_per_trade / actual_1_lot_loss)`. Every trade risks approximately Rs 5,000 |
| **Quality check** | T1 reward/risk ≥ 0.8 after spread and theta. If not achievable, signal is dropped |

**Root-cause fix for stop loss (4 Dec 2026):**
Before this fix, the stop was computed as `entry − LOSS_LIMIT / lot` = Rs 500 / lot. For large-lot options (ASTRAL lot=425), that gave Rs 1.18/unit stop on a Rs 41 option = **2.9% stop** — hit in one market tick. The fix uses `opt["stop"]` which is computed by the option plan as `entry − delta × underlying_risk` — a delta-adjusted, meaningful 10-25% stop.

---

## 11. Paper trader

The paper trader runs alongside the live engine in the same poll cycle, automatically entering qualifying signals and tracking their option premium via priority LTP fetch.

### How it works

**Entry:** Every poll, the paper trader checks all signals in `eng.active`:
- Must pass: rank ≥ 55, RVOL ≥ 1.2, spread ≤ 3%, OI ≥ 10 lots, entry ≥ Rs 3/unit, stop ≥ 5% of premium, actual 1-lot loss ≤ Rs 5,000, not a buyer trap
- Sorts by quality: SHORT_COVERING_BLAST gets +20 rank boost
- Opens up to 3 concurrent positions

**Pending queue:** When a qualifying signal has no option yet (option chain call pending), it is added to a pending queue. The moment the option arrives, it enters immediately — this was the main fix for missing opening signals.

**Priority LTP fetch:** Before every quote poll, all open paper position option security IDs are injected into the quote request. Their LTPs update every 5 seconds even after the signal fades from the live engine's active list.

**Take profit and trailing stop (Rs 1,500 TP):**

```
Entry → Phase: ACTIVE
   │
   ├── LTP ≤ stop_px     → STOP_HIT (exit at stop_px or at LTP if gapped below)
   │
   └── LTP ≥ profit_target_px (+Rs 1,500 for 1 lot)
           │
           ├── Signal still active → Phase: TRAILING
           │       trail_stop = profit_target_px       (Rs 1,500 locked)
           │       next_target = trail_stop + Rs 300/lot
           │
           │   On each Rs 300 ratchet:
           │       trail_stop = old next_target         (locked profit grows)
           │       next_target += Rs 300/lot
           │
           │   Exit when: LTP ≤ trail_stop (trail-stop hit) OR
           │              signal weakens (exit at locked level) OR
           │              15:15 (session end)
           │
           └── Signal already weak → TARGET_HIT (exit at profit_target_px, +Rs 1,500)
```

**Stop cooldowns:**
- After STOP_HIT: 25-minute cooldown before re-entry on the same symbol/side
- After TRAIL_STOP: 15-minute cooldown (momentum reversed)

**Signal viability gates (why signals get skipped):**

| Gate | Purpose |
|---|---|
| `entry_px ≥ Rs 3/unit` | No penny options — they can gap past the stop in one tick |
| `stop ≥ 5% of entry` | Signal's delta-adjusted stop must be meaningful, not inside noise |
| `1-lot actual loss ≤ Rs 5,000` | Lot must fit in the paper budget |
| `stop > bid-ask spread` | Stop must clear the spread |
| Not a buyer trap | Option must not be below its own session VWAP |

### Paper trader log output examples

```
📋 PAPER OPEN  SHORT ASTRAL  29 Dec 2026 1260 PE
   entry 41.15  SL 35.82 (−Rs 2,265 actual · stop 13.0% of prem)
   TGT 44.68 (+Rs 1,500) → trail Rs 300/step after TGT
   lot 425  cost Rs 17,489  rank 98.5  ✓✓ SC BLAST  |  capital Rs 57,511

📋 TRAIL STARTED  SHORT ASTRAL
   stop locked at Rs 1,500 profit  (trail_stop_px: 44.68)
   next target 45.39  (+Rs 300 more)

📋 TRAIL RATCHET ↑  SHORT ASTRAL  step 1
   locked Rs 1,800  stop 45.39  next target 46.10

📋 PAPER MARKET_CLOSE ⏰  SHORT ASTRAL
   entry 41.15 → 46.80  P&L Rs +2,406  [trailed 2× locked Rs 1,800]
```

### Journals

`out/paper_trades.json` — live state, written every poll:
- Capital, deployed, realised, unrealised, net P&L
- Open positions with LTP, phase, unrealised P&L
- Closed positions with P&L and trail history

`out/paper_journal.csv` — permanent record:
- One row per closed trade, including trail_count, locked_pnl_rs, running_capital

---

## 12. Backtest results and evidence

**How it works:**
```bash
python3 -m quantedge.backtest --download        # ~60 days of 5m candles (~2 min)
python3 -m quantedge.backtest                   # run all variants, compare
python3 -m quantedge.backtest --variants PROD,PROD-I,PROD-S
```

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

**Header:** last scan time, freshness badge (green < 1 min, amber < 3 min, red stale), instruments scored, engine type badge (LIVE / candle).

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

**Paper Trader:** Capital bar (starting / current / deployed / realised / unrealised / net), settings, open positions with live LTP and unrealised P&L (phase shows ACTIVE or 🔒TRAIL), closed trades today.

**Recent live signals:** Signals that stopped qualifying, with live premium tracking and final status (T1 HIT / T2 HIT / STOPPED / FADED / BREAKEVEN).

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
| **09:15** | Start polling live quotes every 5 seconds. |
| ~09:18 | First possible signals (3-min warm-up complete). |
| 14:45 | No new signals. |
| ~15:35 (candle engine only) | Write outcome report to `out/journal.csv`. |
| Session end | Paper trader closes all open positions at current LTP (trailing positions exit at max(LTP, trail_stop)). |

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
| `[09:20:08] LIVE MOOD BEARISH (-31) NIFTY -0.38%` | Pick list changed, details follow |
| `>>> BUY ASTRAL 1260 PE lot 425 ENTRY 41.15 SL 35.82 T1 44.68 T2 48.21` | Live signal shown |
| `📋 PAPER OPEN SHORT ASTRAL entry 41.15...` | Paper trade entered |
| `📋 TRAIL STARTED / TRAIL RATCHET ↑` | Trailing stop engaged / ratcheted up |
| `📋 PAPER STOP_HIT 🛑 / TARGET_HIT 🎯 / TRAIL_STOP 🔒` | Trade exited |
| `[10:30:00] live ok | polls 180 | shown 2 | mood BEARISH -32` | Minute heartbeat |
| `Dhan token invalid or expired. Update in .env (retrying every minute).` | Paste fresh token |
| `No usable data for 3 consecutive scans...` | Exchange holiday or data outage |

---

## 16. Output files

### `out/live_state.json`
Written every poll (~5 s). Dashboard reads this. Contains: asof, mood, LONG/SHORT/INDEX signals, paper trader state, index_watch, recent signals, stats.

### `out/signals_YYYYMMDD_HHMMSS.json`
Written when the shown picks change OR once per minute as a heartbeat. Used by the outcome journal and backtester.

### `out/paper_trades.json`
Written every poll. Contains: capital summary, open positions (with live LTP and phase), closed positions today, settings.

### `out/paper_journal.csv`
Permanent record of every closed paper trade:
`date, entry_time, exit_time, side, symbol, contract, entry_px, exit_px, lot_size, cost_rs, profit_target_px, stop_px, pnl_rs, status, trail_activated, trail_count, locked_pnl_rs, rank, quality, rvol, spread_pct, running_pnl_rs, running_capital`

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
| `min_aligned` | 4 | Minimum of 7 engines that must agree |
| `use_regime_filter` | True | Block COMPRESSION signals |
| `use_ut_bot` | True | Require UT Bot state alignment |
| `use_min_engines` | True | Require `min_aligned` engine agreement |
| `min_composite` | 55.0 | Minimum composite score |
| `min_roc_atr` | 0.8 | Minimum 6-bar move in ATR |
| `min_rvol_cum` | 1.2 | Minimum cumulative RVOL |
| `min_er` | 0.35 | Minimum efficiency ratio |

### Trade plan
| Setting | Default | Effect |
|---|---|---|
| `risk_scale` | 2.0 | Stop distance = swing risk × this |
| `t1_r` | 1.5 | T1 at 1.5R |
| `t2_r` | 3.0 | T2 at 3R |
| `risk_per_trade` | 5000 | Rs per trade for sizing (`lots = budget / max_loss_per_lot`) |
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
| Constant | Value | Effect |
|---|---|---|
| `PROFIT_TARGET_RS` | Rs 1,500 | Take-profit per trade |
| `LOSS_LIMIT_RS` | Rs 5,000 | Max per-lot loss budget (1 lot must fit in this) |
| `TRAIL_STEP_RS` | Rs 300 | Trailing ratchet step after TP hit |
| `MAX_POSITIONS` | 3 | Max concurrent paper positions |
| `MIN_RANK` | 55 | Minimum signal rank |
| `MIN_RVOL` | 1.2 | Minimum RVOL |
| `MIN_ENTRY_PX` | Rs 3 | No penny options (gap risk) |
| `MIN_STOP_PCT` | 5% | Signal's stop must be ≥ 5% of option entry |
| `MAX_SPREAD_PCT` | 3% | Max bid-ask spread |

---

## 19. Tests

```bash
python3 -m unittest discover -s tests       # 87 tests, ~1 s, no network
```

| Test file | Coverage |
|---|---|
| `test_quantedge.py` | Signal scoring (7 engines), gates (regime/UT Bot/alignment), OI states, early session, timestamp variants, option chain parsing, option plan (stops, targets, sizing), outcome simulator, market mood (smoothing, strong-mood blocking), schedule logic, dashboard HTTP |
| `test_live.py` | Live engine gates (velocity, burst, extreme, stall, 5m context), opening rules, short mirroring, strong-mood blocking, two-poll confirmation, top-3 cap, notifications, dropping after fade, live premium tracking (T1 HIT, BREAKEVEN), untradable options, re-qualifying signal (original plan kept), index signals (separate block, SENSEX proxy), wall OI guard |
| `test_indices.py` | Index entries (IDs, segments, lots, NIFTY before SENSEX), SENSEX proxy merge, composite SENSEX quote, all-segment polling, index chain expiries, premium tracking on BSE |
| `test_rules_v3.py` | v3 rule changes: wider stops, signal stop as stop_px, sizing, one-trade-per-window deduplication, net R after costs, option quality (buyer trap, OI direction, wall OI rising, PCR classification), scan non-stacking |

---

## 20. Troubleshooting

| Symptom | Fix |
|---|---|
| `auth failed (401) DH-901` | Token expired — paste fresh token into `.env` |
| `not a trading weekday or session is over` | Normal after hours. Use `--asof` to replay or `--force` to override |
| Dashboard badge red (stale) | Scanner not running — `./scripts/autostart.sh status` and check err log |
| No index signals firing | Indices are more selective (2.5 ATR distance gate). They fire on sharp directional moves, not in ranging/mid-session conditions |
| Paper trader not trading anything | Check `logs/quantedge.log` for `📋 PAPER` messages. Signals may be failing `MIN_ENTRY_PX=3`, `MIN_STOP_PCT=5%`, or `LOSS_LIMIT_RS=5000` gates |
| Paper position losing more than Rs 5,000 | Gap-down slippage: option gapped below the stop level before the 5-second poll caught it. This is real slippage, correctly modelled |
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

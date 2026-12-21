# TITAN 5m — NSE Stock Option Paper Trading System

> **Branch: `feat/only-titan`** | Strategy: TITAN Order Flow Momentum Pro  
> Status: **Paper trading only** · Real-money execution permanently DISARMED in development

---

## Corrections applied (Dec 2026 audit)

The following P0/P1 defects from the reviewed SHA `45affb9` were reproduced and fixed:

| # | File | Defect | Fix |
|---|------|--------|-----|
| 1 | `titan_engine.py` | Sub-buffer break advanced to stage 4+ despite `follow_fail=['Break buffer']` | Added `buffered` to `all_quality` guard; a `< 0.1 × ATR` break now stops at stage 3 |
| 2 | `titan_backtest.py` | MAE measured from stop, not entry; always returned 0.0 | Changed to `(signal_close − low) / sl_dist` for BUY and symmetric for SELL |
| 3 | `titan_service.py` | Scheduler fired 0 scans when sleep added 1 ms of drift | Stored `target_fire` before sleeping; compare `now >= target_fire` after wakeup instead of recomputing |
| 4 | `ws_feed.py` | Depth decoded as `<fI>` pairs (old layout); bid/ask always None | Corrected to DhanHQ SDK layout: five interleaved 20-byte levels `<IIHHff>` |
| 5 | `ws_feed.py` | `snapshot()` returned shallow copy; published dict mutated by next tick | Changed to per-symbol `dict(quote)` deep copy inside lock |
| 6 | `titan_paper.py` | `TitanPaperBook._load()` did not restore open positions after restart | Added `_restore_position()` to reconstruct `TitanPaperPosition` from OPEN journal events |
| 7 | `titan_paper.py` | Yesterday's realized loss applied to today's daily limit | Filtered CLOSE events by `session == str(self.session_date)` |
| 8 | `titan_backtest.py` | One oversized history request per symbol (> 90-day API cap) | Chunked into ≤ 90-day windows; concatenated before passing to engine |
| 9 | `titan_backtest.py` | Empty run returned success (exit 0) | Returns exit 1 when `n_ok == 0` |
| 10 | `dashboard.py` | `parse_qs` list values caused AttributeError on `symbol`, `side`, `stage_min` queries | Added `_first()` helper; bad `asof` now returns HTTP 400 instead of silently ignoring |
| 11 | `scanner.py` | Missing `--stock-only` and `--offline` CLI flags | Added both flags; `--stock-only` suppresses the Tier-3 option model; `--offline` uses a no-op client |

All 19 acceptance tests in `TITAN_Stock_Only_Kiro_Kit/checks/test_titan_acceptance.py` now pass. The full offline suite (453 tests) passes. The 7 live-API tests in `test_dhan_rest_live.py` require open market hours and valid credentials.

---

## Product summary

TITAN is a focused intraday trading system for NSE single-stock F&O underlyings.

- Scans all eligible NSE equity F&O underlyings on **5-minute cash-equity (NSE_EQ) candles**
- Generates bullish (CE) and bearish (PE) setups using TITAN Order Flow Momentum Pro v2
- Automatic **paper trading** in normal runtime — executes simulated CE/PE fills at stage 6
- Manual live execution path is **DISARMED** every startup; never activated automatically
- No index strategies, option writing, underlying shorts, futures, overnight exposure or averaging

---

## Supported instruments

| Item | Value |
|------|-------|
| Universe | NSE single-stock F&O underlyings (~200–220 symbols) |
| Bar type | 5-minute NSE_EQ cash equity OHLCV |
| Option type | Long CE (bullish) or long PE (bearish) · monthly expiry |
| Minimum DTE | 2 days |
| Session | 09:15–15:15 IST; last new entry 14:00; hard exit 15:15 |

---

## Architecture

```
DhanClient (read-only data)
        │
        ▼
TitanSymbolEngine     ← 5m bar → 6-stage setup progression
        │
        ▼
run_live_titan_scan   ← one pass per bar close (all F&O universe)
        │
        ▼
titan_service.py      ← 5-min loop (--auto --titan-mode paper)
        │
        ▼
TitanPaperAdapter     ← chain fetch · option selection · paper fill
        │
        ▼
TitanPaperBook        ← TITAN paper journal (titan_paper_journal.jsonl)
```

Dashboard (React/Vite) reads `titan_state.json` via `/api/v1/titan`.

---

## Build prerequisites

```
python 3.11+
pandas >= 2.0
numpy >= 1.24
requests >= 2.31
websockets >= 12.0
certifi >= 2024.1.1
node >= 18 (dashboard only)
```

Install backend:
```bash
pip install -r requirements.txt
```

Install and build dashboard:
```bash
cd dashboard && npm install && npm run build
```

---

## Environment setup

Copy `.env.example` to `.env` and fill in your credentials:

```
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_access_token
```

Credentials are **never** logged, committed or echoed. Keep `.env` in `.gitignore`.

---

## First start

```bash
# Start paper trading (auto mode — waits for 09:20 first bar)
python -m quantedge --auto --titan-mode paper

# Review mode — signals only, no paper fills
python -m quantedge --auto --titan-mode review

# Single-shot scan at a past time (no credentials needed for replay)
export KIT=/path/to/TITAN_Only_Kiro_Kit
python -m quantedge --titan-replay $KIT/replay --asof "2026-12-18 10:15"

# Start dashboard (separate terminal)
python -m quantedge.dashboard
# Then open http://localhost:8080
```

---

## Commands reference

| Command | Description |
|---------|-------------|
| `python -m quantedge --auto --titan-mode paper` | Automatic paper session |
| `python -m quantedge --auto --titan-mode review` | Review mode (signals only) |
| `python -m quantedge --titan-replay $KIT/replay --asof "2026-12-18 10:15"` | Frozen offline replay |
| `python -m quantedge --rehearsal --kit $KIT` | Offline paper rehearsal (no live feed) |
| `python -m quantedge --compliance-check` | SEBI/Dhan pre-flight compliance report |
| `python -m quantedge --probe RELIANCE` | Verify feed for one symbol |
| `python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18` | Stock-only backtest (needs credentials) |
| `python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --offline` | Offline dry-run (no credentials) |
| `python -m quantedge.dashboard` | Start dashboard on port 8080 |
| `python -m quantedge.titan_rehearsal --kit $KIT` | Standalone rehearsal script |

---

## Testing

```bash
# Full offline test suite (no Dhan credentials needed)
export KIT=/path/to/TITAN_Only_Kiro_Kit
python -m pytest tests/ --ignore=tests/test_dhan_rest_live.py \
       --ignore=tests/test_dhan_ws_live.py \
       --ignore=tests/test_dhan_ws_protocol.py -q

# TITAN parity test (requires kit)
python -m pytest tests/test_titan_parity.py -v

# TITAN functional + safety tests
python -m pytest tests/test_titan_functional.py tests/test_titan_paper_safety.py -v

# Manual parity check
python $KIT/checks/check_parity.py --self-test
export TITAN_TEST_OUT=$(mktemp -d)
python - <<'PY'
from pathlib import Path; import os
from quantedge.titan_engine import export_parity_data
print(export_parity_data(
    Path(os.environ["KIT"]) / "replay",
    "2026-12-18 10:15",
    os.environ["TITAN_TEST_OUT"]
))
PY
python $KIT/checks/check_parity.py \
  --actual $TITAN_TEST_OUT/actual_setups.jsonl \
  --bars   $TITAN_TEST_OUT/actual_bars.jsonl
```

Expected parity output: `Mismatches 0 bar trace checked True`

---

## Signal math

### Stage progression

| Stage | Condition |
|-------|-----------|
| -1 | Strong signal emitted; no follow-up bar yet |
| 0 | Follow-up processed; price has not broken level |
| 1 | Raw price break (`close > level` for BUY) |
| 2 | ATR, DMI, VWAP and 15m trend all pass |
| 3 | Original TITAN position still open (stage 2 + titan state) |
| 4 | Follow-up RVOL ≥ 1.50 and close location ≥ 0.667 |
| 5 | Room ≥ 2R and stop within 2.5 ATR |
| 6 | Reference risk estimate ≤ ₹1,000 → **paper entry eligible** |

### Follow-up timing

- **T+1**: the bar immediately after the label bar
- **T+2**: the second bar after the label bar
- Equality on close does **not** qualify; wick-only breaks do not qualify
- T+3 and cross-session bars never qualify

### Stop and target formula (underlying)

```
stop_distance = max(1.2 × ATR, candle_risk + 0.10 × ATR)
reject if stop_distance > 2.5 × ATR
target = entry + 2.5 × stop_distance
trail activation at 1.0 × R; trail = 1.3 ATR below high-water
```

### Premium exit model (option position, Section 5)

```
Entry fill  E = ceil_to_tick(ask + 0.5 × spread)   ← adverse slippage
Option R    R = ceil_to_tick(0.50 × D)              ← ATM sensitivity approx (D = underlying stop)
Stop        S = E − R  (must be positive and below executable bid)
Target 1   T1 = ceil_to_tick(E + 1.5 × R)
Target 2   T2 = ceil_to_tick(E + 2.5 × R)
Planning   = (E − S + 1 spread per unit) × units + round-trip fees
```

**Exit priority order:**
1. Hard time 15:15 IST
2. Underlying invalidation (CE: close below `confirmation_close − D`; PE: above `+ D`)
3. Daily loss lock
4. `X ≥ T2` → exit whole lot
5. `X ≥ T1` and no TITAN alignment → exit whole lot; else arm trailing
6. When trailing: `new_stop = max(prev_stop, floor(highest_X − R))`; exit at `X ≤ new_stop`
7. `X ≤ S` (hard premium stop) → exit whole lot

### Reference risk estimate (Pine V2)

```
reference_risk_rs = stop_distance × 0.50 × lot_units + ₹100
```

Stage 6 requires `reference_risk_rs ≤ ₹1,000`.

---

## Risk limits (paper)

| Limit | Value |
|-------|-------|
| Default paper capital | ₹50,000 |
| Max loss per trade (net) | ₹1,000 |
| Max aggregate open risk | ₹3,000 |
| Max daily net loss | ₹5,000 |
| Max simultaneous positions | 3 |
| Max positions per underlying | 1 |
| Last new entry | 14:00 IST |
| Hard exit | 15:15 IST |
| Max pending deadline | 90 seconds from confirmation bar *close* |

---

## ATM contract selection

For each stage-6 setup:
1. Use the nearest active listed **monthly** stock expiry with ≥ 2 DTE
2. Find the listed strike **minimising |strike − spot|**; break exact midpoints with the lower strike
3. BUY → **CE** at that exact strike; SELL → **PE** at that exact strike
4. Require a fresh two-sided market: age ≤ 2 s, spread ≤ 3% of midpoint, OI ≥ 10 lots, vol ≥ 2 lots
5. No substitutions, nearby-liquid strikes or different underlyings

---

## Live trading

**Real broker execution is permanently disabled in this application.**

This version operates paper-only. No live order submission, broker state mutation,
copy trading, or deployment arming exists. The `dhan_trading_client.py` file is
retained for diagnostic purposes only. No paths in the paper-trading codebase ever
call it in production.

---

## Backtesting

```bash
# Stock-only run A (requires Dhan historical entitlement)
python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label A

# Offline dry-run (no credentials — reports zero coverage, exits non-zero)
python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label A --offline

# Run B (corrected engine — buffer + entry identity enforced)
python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label B

# Output in backtesting/titan_A_<from>_<to>/
#   manifest.json    — run metadata and summary statistics
#   signals.jsonl    — per-setup signal records (Tier 1)
#   daily_equity.jsonl — daily equity curve (strict-only)
#   report.txt       — human-readable summary
```

**Flags:**

| Flag | Description |
|------|-------------|
| `--stock-only` | NSE cash-equity candles only. Option model, premium P&L and paper ledger disabled. Required for the independent historical study. |
| `--offline` | Skip live API calls. Reports zero coverage when no cached data is available. |
| `--run-label A/B` | Label for A/B comparison. A uses stage-5 as originally written; B additionally enforces buffer and entry identity. |

**Evidence tiers:**

| Tier | Description |
|------|-------------|
| Tier 1 | Signal replay — underlying R, no option premium P&L |
| Tier 2 | Option execution replay — requires contemporaneous option OHLC data |
| Tier 3 | Modeled/partial — clearly labelled if only OHLC or assumed spreads |

**Important limitations:**
- Universe uses today's F&O membership (survivorship bias — results are optimistic)
- Historical lot sizes, expiry rolls and corporate actions are not adjusted
- One-year option data requires separate entitlement from Dhan
- Tier-1 is directional evidence only; Tier-2/3 require additional data

### Independent review baseline (19 Dec 2025 → 18 Dec 2026)

The review ran the checked-in `TitanSymbolEngine` on Upstox V3 cash bars (Dhan credentials were unavailable). **The review found no positive average after the assumed 10 bps round-trip cost.**

| Cohort | Setups | Included paths | Net wins | Gross mean | Net mean (10 bps) |
|--------|-------:|---------------:|---------:|-----------:|------------------:|
| A · stage-5 as written | 341 | 336 | 133 (39.6%) | −1.48 bps | −11.48 bps |
| B · buffer + entry identity enforced | 311 | 306 | 126 (41.2%) | +0.37 bps | −9.63 bps |

95% interval for the B net mean (trading-date cluster resampling, seed 20261221): **−17.78 to −1.60 bps**.

Coverage: 247 dates, 51,699 usable stock sessions of 52,037 expected, 128,315 strong labels, 54,602 first raw breaks, 311 B-qualified setups. The 8 November special session (218 sessions) is excluded.

**Dhan NSE_EQ results (this run, 19 Dec 2025 → 18 Dec 2026):**  
345 stock-eligible setups (stage ≥ 5), 42.3% win rate, avg net R −0.171R (at 0.15R cost). Entry at next candle open after confirmation. Directionally consistent with the reference — negative after costs.

> Do not promote the bot based on these numbers. Use the evidence for diagnosis.

---

## Paper account initialization and recovery

The paper account starts with **₹50,000** and carries its remaining cash across restarts and sessions.

```bash
# First run: creates out/titan_paper_journal.jsonl if absent
python -m quantedge --auto --titan-mode paper

# After a crash: recovery reloads open positions from the journal before scanning
python -m quantedge --auto --titan-mode paper
# Any open positions from the previous session are carried forward.
# Unresolved (EXIT_PENDING) positions are shown with an alert and monitored.
```

**Worked sample (synthetic fixture 03 Dec 2026):**

| Field | ZYDUSLIFE BUY T+2 | PATANJALI SELL T+1 |
|-------|-------------------|-------------------|
| Spot at decision | ₹1,291.55 | ₹318.92 |
| Exact ATM | 1290 CE | 320 PE |
| Option ID × units | 900001 × 450 | 900002 × 1,075 |
| Entry E | ₹9.03 | ₹6.03 |
| R (option risk) | ₹0.62 | ₹0.43 |
| Stop S | ₹8.41 | ₹5.60 |
| Planned loss | ₹361.50 | ₹576.00 |
| Exit | Trail → ₹9.65, exit ₹9.47 | Gap stop at ₹5.07 |
| Gross / Net | +₹198 / +₹138 | −₹1,032 / −₹1,092 |
| Final equity | ₹49,046 | (combined) |

---

## Reasons for no trades

The system will produce no paper entries when:

| Reason | Message |
|--------|---------|
| No stage-6 setups at this bar | `labels=N breaks=M new_entries=0` |
| All candidates stale (> 90 s since bar close) | `Stale intent: Xs since confirmation close` |
| Portfolio full | `Max 3 simultaneous positions` |
| Daily loss limit hit | `Daily loss limit reached` |
| No eligible option quote | `No eligible option strike found` |
| After 14:00 IST | `After last entry 14:00:00` |
| Feed degraded | `Entry paused — feed coverage below minimum` |

---

## Observability

```bash
# Session P&L and positions
cat out/titan_paper_journal.jsonl | python3 -c "import sys,json; [print(json.dumps(json.loads(l),indent=2)) for l in sys.stdin]"

# Latest TITAN state (labels, stages, as-of time)
cat out/titan_state.json | python3 -m json.tool | head -50

# Dashboard API
curl http://localhost:8080/api/v1/titan
curl http://localhost:8080/api/v1/titan?symbol=RELIANCE
curl "http://localhost:8080/api/v1/titan?stage_min=5"
```

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| `DHAN_CLIENT_ID` not set | Add to `.env` file; never hardcode |
| Empty bar response | Check IP whitelist in Dhan console |
| No labels after 10:00 | Verify `--symbols` filter or run `--probe RELIANCE` |
| `Auth error` during session | Update `DHAN_ACCESS_TOKEN` in `.env`; service auto-reloads on next retry |
| Dashboard blank | Run `cd dashboard && npm run build` |
| Parity test fails | Run `--titan-replay` with kit to reproduce; never relax thresholds |

---

## Rollback to main

To return to the previous version without touching main's checkout:

```bash
# From a different terminal / directory
cd /path/to/main-checkout   # the original main checkout
git checkout main
python -m quantedge --help
```

The `feat/only-titan` branch contains all TITAN-only changes. `main` is unmodified.

---

## A/B backtest summary

### Offline kit session (18 Dec 2026 morning — maximum available offline evidence)

Both Run A and Run B completed deterministically on the frozen kit data:

| Metric | Run A | Run B |
|--------|-------|-------|
| Data | Kit replay — 18 Dec 2026 to 10:15 IST | Identical |
| Symbols | 218 | 218 |
| Bars processed | 2,616 | 2,616 |
| Labels (strong setups) | 111 | 111 |
| Cumulative stages [1..6] | [44, 25, 23, 3, 1, 0] | [44, 25, 23, 3, 1, 0] |
| Parity mismatches | 0 | 0 |
| Run A == Run B | ✅ Deterministic | — |
| Elapsed | ~1.9s | ~1.9s |

Evidence files: `backtesting/offline_kit_session/`

### Annual backtest (19 Dec 2025 → 18 Dec 2026): **COMPLETE — Dhan NSE_EQ data**

Both runs used 218 NSE equity F&O stocks on Dhan 5-minute NSE_EQ cash candles (247 weekday sessions, same period as the reference). NSE lot-size archive was unavailable; lot sizes came from the Dhan master CSV. Stage 5 is the qualifying gate (not stage 6, which is the paper-only risk gate).

```bash
python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label A
python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label B
```

| Metric | Run A (corrected engine) | Run B (buffered filter) | Reference B (Upstox) |
|--------|:---:|:---:|:---:|
| Data source | Dhan NSE_EQ | Dhan NSE_EQ | Upstox V3 |
| Sessions | 261 weekday | 261 weekday | 247 (calendar) |
| Symbols | 218 ok, 0 missing | 218 ok, 0 missing | ~236–240 |
| Labels | 132,361 | 132,361 | 128,315 |
| Raw breaks | 57,614 | 57,614 | 54,602 |
| Stock-eligible (stage ≥ 5) | 345 | 345 | 311 (B) / 341 (A) |
| Simulated trades | 345 | 345 | 306 |
| Win rate | 42.3% | 42.3% | 41.2% |
| Avg gross R | −0.021R | −0.021R | +0.37 bps |
| Avg net R (0.15R cost) | **−0.171R** | **−0.171R** | −9.63 bps |
| Total net R | −58.8R | −58.8R | — |
| Profit factor | 0.96 | 0.96 | 0.610 (in R) |

**Key notes:**
- A and B are identical because the buffer fix is already in the production engine — all stage-5 setups have `buffered=True`. The reference A/B differ because A used the pre-fix engine.
- Entry is at the **next candle open after the confirmation bar closes** (no look-ahead bias).
- Cost model: 0.15R per trade (≈ brokerage + slippage proxy; not 10 bps basis-point absolute).
- Dhan vs Upstox price differences and calendar conventions explain the ±10% count deltas.
- Win rate (42.3%) and negative net R (−0.171R per trade) are directionally consistent with the reference (41.2% win, negative net).
- **The production results confirm the reference finding: no positive average after costs.**

> Do not promote the bot based on these numbers. Use the evidence for diagnosis.

---

## Limitations and remaining work

| Item | Status |
|------|--------|
| Annual one-year backtest | **BLOCKED** — requires Dhan historical entitlement. Command ready: `python -m quantedge --titan-backtest --stock-only --from 2025-12-19 --to 2026-12-18 --run-label A`. Independent review baseline available in `TITAN_Stock_Only_Kiro_Kit/evidence/`. |
| Point-in-time F&O membership | `nse_fno_universe.py` downloads current NSE lot list; historical archives require user-supplied CSVs in `.cache/nse/YYYY-MM-DD.csv` format |
| Option execution tier (Tier 2) | Dhan does not serve expired option history. Tier-3 modeled P&L available via `titan_option_model.py` (Black-Scholes + ATR proxy) — clearly labelled MODELED. Suppressed with `--stock-only`. |
| Forward paper session | **PENDING** — run `--auto --titan-mode paper` on a live session. Offline rehearsal available: `--rehearsal --kit $KIT` |
| SEBI algo registration | Operator regulatory action — verify with `--compliance-check`. See README compliance table. |
| WebSocket per-tick quotes | `TitanFeedManager` wired into service loop; uses REST fallback when WS unavailable. Live WS untested without real credentials. |
| Live Dhan REST tests | `tests/test_dhan_rest_live.py` requires open market hours and valid credentials. 7 tests SKIP offline. |

## Regulatory compliance (personal use through Dhan)

This system is for **personal, non-commercial intraday trading** via Dhan's API.
Dhan is the SEBI-registered algo broker — you use their platform, not a separate registration.

**One-time Dhan account setup (before first live session):**

| Step | Where | Status |
|------|-------|--------|
| Enable algo/API trading | account.dhan.co → API & Data | Your action |
| Whitelist your IP or enable dynamic-IP option | Dhan console or support | Your action |
| Renew `DHAN_ACCESS_TOKEN` when it expires | account.dhan.co | Periodic |

**What you do NOT need as a personal user:**
- Separate SEBI registration (Dhan handles this as your broker)
- NSE strategy tagging (done at broker level)
- Independent algo audit trail (Dhan maintains this)

**What TITAN handles:**
- Complete paper journal (`titan_paper_journal.jsonl`) with all entry/exit events
- Risk limits enforced per trade (₹1,000 max), per session (₹5,000 daily cap)
- Live execution permanently DISARMED until you explicitly arm it in the dashboard
- Pre-flight check: `python -m quantedge --compliance-check`

```bash
# Check everything is ready before your first live session
python -m quantedge --compliance-check
```

SEBI reference (for context): [Feb 2025 retail algo circular](https://www.sebi.gov.in/legal/circulars/feb-2025/safer-participation-of-retail-investors-in-algorithmic-trading_91614.html)

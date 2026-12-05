# QuantEdge Master System Audit
**Date**: 2026-12-06  
**Auditor**: Kiro AI Engineering Team  
**Repository**: /Users/manishkumar/Desktop/dhan-stocks-finder  
**Baseline Test Suite**: 556 passed, 1 skipped (22.62s)

---

## 1. Architecture Overview

### Module Dependency Map

```
config.py         ← all modules (Config dataclass, single source of truth for parameters)
states.py         ← live.py, signals.py, papertrader.py, scanner.py, ws_feed.py, reporter.py
universe.py       ← live.py, scanner.py, backtest.py
dhan_client.py    ← frames.py, mood.py, scanner.py, live.py, backtest.py
frames.py         ← live.py, scanner.py, backtest.py
signals.py        ← live.py, scanner.py, backtest.py, mood.py
mood.py           ← live.py, scanner.py, backtest.py
optionchain.py    ← live.py, scanner.py, option_plan.py
option_plan.py    ← live.py, scanner.py
papertrader.py    ← live.py (via run_live)
ws_feed.py        ← live.py (via run_live)
reporter.py       ← live.py (at session end)
tracker.py        ← scanner.py (candle-based tracking)
dashboard.py      ← standalone server, reads JSON/CSV files from out/
backtest.py       ← standalone CLI, reads from .cache/bt/
```

### Complete Execution Flow

**Signal detection (live path)**:
1. `run_live()` starts `DhanFeed` (WebSocket) + `LiveEngine`, calls `full_load()` to fetch 5m candle history for all instruments.
2. Poll loop (every 5s): `poll()` → WebSocket snapshot or REST quote API for all universe instruments.
3. `ingest()` → updates `quotes` dict, appends to 12-min rolling `snaps` deques, updates `option_ltp`/`option_vwap` for active signals.
4. `evaluate_all()` → for each (side, symbol): `evaluate()` computes live activity score (velocity, burst, RVOL, OI z-score, VWAP distance, book imbalance). Gates applied. Streak/miss counters updated.
5. `_update_active()` → signals confirmed on ≥2 consecutive polls promoted to `self.active`.
6. `attach_options()` → option chain called for top-ranked confirmed signals needing options (filtered by `stock_signals` flag). `pick_option()` selects best strike by delta proximity, spread, liquidity, buyer-trap filter, OI dynamics.

**Signal detection (5m candle scan path)**:
7. `scanner.scan()` → `analyze()` on each instrument: 7 engines (trend, momentum, liquidity, structure, volume, OI, VWAP), regime detection, UT Bot, composite score, gate checks. Top candidates ranked by `final_score`.

**Paper trade lifecycle**:
8. `paper.on_poll()` → `_rank_signals()` filters candidates (passes gates + opt quality), `_try_open_positions()` → `_open()`.
9. `_open()` applies 10+ entry gates: dedup, buyer-trap, opt quality, entry fill, quote age, lot sizing, capital, risk budget stop, viability, net risk, aggregate risk.
10. Position created → entry checkpoint written → signal consumed → capital deducted.
11. Each poll: `_update_open_positions()` → `check_exit()` for each position (stop, target, trailing, session end).
12. Exit: `_close_position()` → journal CSV append + `paper_trades.json` atomic write.
13. At 15:15: `close_all()` closes all open positions. `generate_daily_report()` writes `reports/daily/`.

**Backtesting path**:
14. `backtest.extract()` → replays `analyze()` at every 5m scan time for all sessions (cached as `feat_*.pkl`).
15. `run_variant()` → for each confirmed signal, calls `simulate()` on actual future candle bars (NOT option prices). R-based outcome.
16. `summarize()` → IS/OOS split performance metrics.

---

## 2. Verified Architecture Strengths

**What is working correctly** (verified against code):
- Signal deduplication via `ConsumedSignalRegistry` with disk persistence — crash-safe.
- Quote freshness tracking via `_last_valid_quote` and `_option_ltp_time` — timestamps recorded.
- Atomic file writes (tmp → rename) throughout — no partial file corruption.
- Reconciliation check on startup and session end — capital invariant verified.
- WebSocket feed with clean fallback to REST polling.
- 15m trend alignment filter with graceful degradation on insufficient history.
- Index-specific gate thresholds correctly separated from stock thresholds.
- Daily loss limit with session-date guard preventing prior-day P&L spillover.
- Buyer-trap filter in both `pick_option()` and `_open()` (defensive double check).
- Trailing stop with ratchet logic and multiple exit conditions.
- Entry checkpoints for crash-safe position recovery.
- Transaction cost model (brokerage, STT, exchange charge, SEBI fee, GST, stamp duty).
- Option quality gate (ABOVE_VWAP / SHORT_COVERING_BLAST) with configurable toggle.

---

## 3. Critical Defects Discovered

### DEFECT-1 (SEVERITY: CRITICAL) — Stale option quote does NOT block paper entry
**File**: `quantedge/papertrader.py`, `_open()`, quote freshness section  
**Status**: `EntryRejectionReason.STALE_QUOTE` exists in `states.py` but is **never called** anywhere.  
When `quote_age_s > paper_max_quote_age_s` (default 30s), `ExecutionQuality.LIVE_BOOK_STALE` is logged but entry **continues**. An entry can proceed using an option quote that is minutes old.  
Additionally, `opt["entry"]` (the ask price used as fill) is set once in `attach_options()` and **never refreshed**. If a signal is confirmed at 10:00 and the paper trade opens at 10:20, the entry fill = ask from 10:00, while `option_ltp` has been updated every 5s.

**Impact**: Paper trade enters at a stale ask price with no rejection. Inflates simulated performance if quotes move favorably, or understates costs if they move adversely.

### DEFECT-2 (SEVERITY: HIGH) — `Config.paper_max_positions` has no effect at runtime
**File**: `quantedge/live.py`, `run_live()` → `PaperTrader.load(cfg, out_dir)` — does NOT pass `max_positions=cfg.paper_max_positions`.  
`PaperTrader.__init__` defaults to `MAX_POSITIONS = 3` (hardcoded). Changing `Config.paper_max_positions` has no effect.

**Impact**: Configuration change to max positions is silently ignored. The system documents a configurable parameter that actually does nothing.

### DEFECT-3 (SEVERITY: HIGH) — Backtest feature cache not invalidated by Config changes
**File**: `quantedge/backtest.py`, `extract()` function  
**Cache key**: `feat_{first_session}_{last_session}_{len(uni)}.pkl`  
**Problem**: Key contains only date range + universe size. No Config parameter (atr_len, ema_fast, min_composite, zlema_len, er_len, etc.) is included. Changing any indicator parameter after a cache file exists silently returns stale features.

**Impact**: Backtests with parameter changes appear to run but use the old parameter values. Strategy research is unreliable. This is the most dangerous silent defect for quantitative validation.

### DEFECT-4 (SEVERITY: HIGH) — `walk_forward_validate()` / `_fvs()` has wrong column names
**File**: `quantedge/backtest.py`, `_fvs()` function  
`_fvs()` accesses `oos["net_r"]` and `oos["gross_r"]` but `run_variant()` returns columns `r` and `cost_r`. This raises `KeyError: 'net_r'` for any non-empty OOS period. The Champion/Challenger framework is broken.

**Impact**: The promotion/demotion system throws a KeyError in production. Walk-forward validation is non-functional.

### DEFECT-5 (SEVERITY: HIGH) — Paper trader profit target ignores option plan T1
**File**: `quantedge/papertrader.py`, `PaperPosition.__init__` creation in `_open()`  
`profit_target_px = entry_fill + profit_target_rs / total_qty` uses hardcoded `PROFIT_TARGET_RS = 1500`.  
The option plan's delta-projected T1 (`opt["t1"]`) is **completely ignored**.  
Example: option entry=50, lot=50, opt["t1"]=58 (8 point move). Paper trader targets 50 + 1500/50 = 80 (60% above entry). The signal's planned 16% T1 is never reached in the paper simulation.

**Impact**: Paper performance metrics are systematically disconnected from signal intent. Win rates and R-multiples from paper trading are not comparable to backtest R-metrics.

### DEFECT-6 (SEVERITY: MEDIUM) — `SESSION_MIN` hard-coded as integer in `live.py`
**File**: `quantedge/live.py`, line 8: `SESSION_MIN, LAST_BAR_MIN = 9 * 60 + 15, 15 * 60 + 25`  
Duplicates `Config.session_open` as an unconnected constant. `LAST_BAR_MIN` is not in Config at all.  
If `cfg.session_open` is changed, live.py's candle filtering and slot calculations remain at 9:15.

### DEFECT-7 (SEVERITY: MEDIUM) — Dead Config fields
**File**: `quantedge/config.py`, `quantedge/papertrader.py`  
`Config.paper_max_trades_per_signal = 1` and `Config.paper_allow_same_signal_reentry = False` are defined but **never referenced** in any module. These are unimplemented placeholders.

### DEFECT-8 (SEVERITY: MEDIUM) — Stop cooldown durations are hard-coded magic numbers
**File**: `quantedge/papertrader.py`, `_update_open_positions()` method  
Cooldown after STOP_HIT = `cfg.interval_min * 5 = 25 minutes`.  
Cooldown after TRAIL_STOP = `cfg.interval_min * 3 = 15 minutes`.  
Cooldown after TARGET_HIT / TRAIL_WEAK_EXIT = absolute 15 minutes.  
These should be Config parameters.

### DEFECT-9 (SEVERITY: MEDIUM) — VWAP proxy for SENSEX is arithmetic mean, not VWAP
**File**: `quantedge/live.py`, `build_ctx()`  
`vwap_proxy = float(((t.high + t.low + t.close) / 3).mean())` — simple arithmetic mean, not volume-weighted. Used in VWAP gate for SENSEX without documentation that it is an approximation.

### DEFECT-10 (SEVERITY: MEDIUM) — Daily loss limit session-date guard has incomplete cost offset
**File**: `quantedge/papertrader.py`, `load()` method  
When loading a prior-day JSON: `_session_start_total_pnl_rs = trader.total_pnl_rs` but `_session_start_total_costs_rs = 0.0`. Prior-day costs are incorrectly treated as today's costs in `_daily_net_pnl_rs`, potentially over-triggering the daily loss limit.

### DEFECT-11 (SEVERITY: MEDIUM) — `reporter.write_risk_event()` not called on `NO_EXECUTABLE_QUOTE` exits
**File**: `quantedge/papertrader.py`, `close_all()` method  
When no option LTP is available at session end, `execution_quality = NO_EXECUTABLE_QUOTE` and P&L = 0. But `reporter.write_risk_event()` is never called, leaving the risk audit trail incomplete.

### DEFECT-12 (SEVERITY: LOW) — Duplicate `max_risk_rs` and `execution_quality` column writes
**File**: `quantedge/papertrader.py`, `write()` method  
The `max_risk_rs` and `execution_quality` fields are written twice in the CSV row dict (identical values), which is harmless but indicates copy-paste error.

---

## 4. Strategy Weaknesses

### SW-1: Backtest simulates futures, not options
The backtest uses actual future candle bars (high/low/close/open) with flat option cost approximation. It does not simulate actual option price paths, IV expansion/contraction, theta drag, or bid/ask dynamics. All backtest R-metrics are **indicative only** and cannot be directly compared to paper P&L in rupees.

### SW-2: Paper trading uses fixed Rs profit target, not signal-based T1
As documented in DEFECT-5, the paper trader's `profit_target_px` is set by `PROFIT_TARGET_RS / qty`, not by the option plan's T1. This creates a disconnect between signal-level analysis and paper-level performance measurement.

### SW-3: Uncalibrated composite score
The 7-engine composite score (0–100) is treated as a quality rank but has no demonstrated calibration to win probability. The dashboard should display `UNCALIBRATED` rather than implying a probability.

### SW-4: OI interpretation is directional but not independently validated
The OI engine and option OI state use a traditional long-buildup/short-buildup model. These signals are plausible but have not been independently validated against actual outcomes in this dataset. The backtest does not separately measure OI state contribution.

### SW-5: Indices and stocks share the same paper performance pool
Paper trading mixes index and stock signals in the same journal without independent performance attribution. The backtester shows negative stock expectancy but positive index expectancy. These should be tracked and reported separately.

---

## 5. Data Gaps

### DG-1: No historical option price data
No actual option OHLC, bid/ask, or IV time series are stored. The backtest is entirely futures-based with estimated option costs. All option-level claims are approximations.

### DG-2: No option-chain snapshot history
Option chain snapshots are fetched live but not persisted. Historical OI changes (required for validating OI signal hypothesis) cannot be reconstructed.

### DG-3: Backtest cache has no Config fingerprint
The feature cache key does not include a Config hash, making parameter sensitivity analysis unreliable.

### DG-4: Underlying data only (no Greeks history)
Delta, gamma, theta values in the option plan come from the live option chain at detection time. No historical Greeks are stored.

---

## 6. Risk Issues

### RI-1: Stale entry fill (see DEFECT-1)
Paper trades can enter at a price that is 1–30 minutes stale.

### RI-2: Config.paper_max_positions has no effect (see DEFECT-2)
The hardcoded `MAX_POSITIONS = 3` cannot be changed via config without code modification.

### RI-3: No test covers stale-quote non-rejection
The fact that `LIVE_BOOK_STALE` entries proceed is undocumented and untested, meaning it cannot be detected as a regression.

### RI-4: Champion/Challenger system non-functional (see DEFECT-4)
The walk-forward validation system raises a KeyError, so strategy promotion decisions cannot be made programmatically.

---

## 7. Execution Discrepancies

### ED-1: Paper entry price ≠ live option ask at time of entry
`opt["entry"]` is set at `attach_options()` time and never updated. The paper fill is not the current market ask.

### ED-2: Paper target ≠ option plan T1
`profit_target_px` from `PROFIT_TARGET_RS/qty` ≠ `opt["t1"]` from delta projection.

### ED-3: Backtest R ≠ Paper Rs
The backtest outputs R-multiples on the underlying future. Paper trading outputs Rs on option premium. These are not directly comparable.

---

## 8. Backtesting Limitations

### BL-1: Underlying-only simulation presented as options backtest
The backtest simulates price movements of the underlying future with an estimated flat option cost. It is **not** an options backtest. The documentation acknowledges this, but the CLI output and dashboard show results without prominent `INDICATIVE_ONLY` labeling.

### BL-2: Feature cache not Config-keyed
Changing any strategy parameter silently reuses stale cached features.

### BL-3: walk_forward_validate() raises KeyError on non-empty OOS (see DEFECT-4)
The Champion/Challenger system is broken.

### BL-4: 60/40 split is the only walk-forward option by default
No rolling-window walk-forward or multiple embargo periods are implemented.

### BL-5: Index and stock performance not separately tracked in backtest output
The `report()` function shows combined results; index-only and stock-only variants must be explicitly requested.

---

## 9. Dashboard Limitations

### DL-1: No calibration disclaimer on composite scores
Scores (0–100) can be misread as win probabilities without explicit UNCALIBRATED labels.

### DL-2: Paper performance mixes index and stock signals without separation
No index-vs-stock performance breakdown in the dashboard.

### DL-3: Dashboard has no test coverage
No HTTP tests for any v1 API endpoint, SSE stream, or React frontend.

### DL-4: Backtest metrics on dashboard are futures-based
Dashboard shows backtest R-metrics without noting they are futures-only approximations.

---

## 10. Implementation Priorities (Phase 1)

Listed in order of implementation:

1. **DEFECT-1**: Wire `STALE_QUOTE` rejection into `_open()`. Add freshness validation at entry. Flag stale `opt["entry"]` with age.
2. **DEFECT-2**: Wire `cfg.paper_max_positions` → `PaperTrader` in `run_live()`.
3. **DEFECT-3**: Add Config hash to backtest feature cache key.
4. **DEFECT-4**: Fix `_fvs()` column name mismatch (`r` / `cost_r` → `net_r` computation).
5. **DEFECT-5**: Wire `opt["t1"]` into `PaperPosition.profit_target_px` as an option-plan-aware target.
6. **DEFECT-6**: Replace `SESSION_MIN` hard-code with `cfg.session_open` reference.
7. **DEFECT-7**: Remove dead Config fields or implement them.
8. **DEFECT-8**: Move cooldown durations to Config.
9. **DEFECT-10**: Fix session-date cost offset in `load()`.
10. **DEFECT-11**: Call `reporter.write_risk_event()` on `NO_EXECUTABLE_QUOTE`.
11. Add tests for stale-quote rejection, `paper_max_positions` wiring, cache invalidation, `_fvs()` correctness, and `opt["t1"]` target alignment.

---

## 11. Files Requiring Changes (Phase 1)

| File | Changes Required |
|---|---|
| `quantedge/papertrader.py` | DEFECT-1, 2, 5, 7, 8, 10, 11 |
| `quantedge/live.py` | DEFECT-2, 6 |
| `quantedge/backtest.py` | DEFECT-3, 4 |
| `quantedge/config.py` | DEFECT-7, 8 |
| `quantedge/states.py` | Add `STALE_QUOTE` rejection reason usage |
| `tests/` | New tests for each defect |

---

## 12. Outstanding Limitations (Deferred to Later Phases)

- No historical option price data: option-level backtesting requires a data collection strategy (Phase 4).
- Uncalibrated win probabilities: requires calibration dataset with ≥200 paper trades (Phase 3).
- OI wall and PCR analysis: not currently implemented (Phase 2).
- Regime-specific performance tracking: not in current backtest output (Phase 2).
- Time-of-day performance breakdown: partially in `explain_negative_expectancy()` but not persisted (Phase 2).
- Walk-forward rolling window: only fixed 60/40 split currently (Phase 4).
- Dashboard API test coverage: needs HTTP test harness (Phase 5).
- Live trading authorization gate: verified absent (correct for paper-only operation).

---

## 13. Disclaimer

All backtest R-metrics in `backtesting/runs/` are based on **underlying futures price movements with estimated flat option costs**. They are `INDICATIVE_ONLY` and do not represent actual option-level profitability. No claim is made about future performance. The paper trading system is for simulation only. Live trading is not enabled and must not be enabled without explicit separate authorization.

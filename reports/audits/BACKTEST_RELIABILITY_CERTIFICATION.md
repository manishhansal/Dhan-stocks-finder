# Backtest Reliability Certification
**Date**: 2026-12-06  
**Status**: INDICATIVE_ONLY — not certified as option-level performance evidence

---

## Certification Level

**CURRENT LEVEL**: `INDICATIVE_ONLY`

This backtest simulates underlying futures price movements with estimated flat option costs. It is **not** an options-buying backtest. It cannot be presented as evidence of option-level profitability.

Required for `CERTIFIED` status: actual historical option OHLCV data with bid/ask history. This data is not available. See Section 5 for the data collection strategy.

---

## 1. What the Backtest Actually Does (Verified)

**File**: `quantedge/backtest.py`, functions `simulate()` and `run_variant()`

1. `extract()` replays `signals.analyze()` at every 5-minute scan time for every trading session, using only data available at that timestamp (no look-ahead). Features are cached after the first run.

2. `run_variant()` iterates over confirmed signals (passing `gate_fails()`). For each signal:
   - Fill price = `bars.open.iloc[0]` — open of the NEXT bar after signal (simulating entry on confirmation bar's open, not the signal bar).
   - Stop, T1, T2 are on the **underlying future price**, not option premium.
   - R-multiple = `(exit_price - fill) / risk` where `risk = abs(fill - stop)`.
   - Option cost estimated via `trade_cost_r()` using hard-coded `COST` dict:
     - STOCK: fixed 0.00066R + theta 0.00020R/hour
     - INDEX: fixed 0.00030R + theta 0.00025R/hour

3. IS/OOS split is chronological by default (60% IS, 40% OOS).

---

## 2. What the Backtest Does NOT Do

| Missing | Impact | Severity |
|---|---|---|
| Uses futures OHLCV, not option prices | Cannot measure actual option P&L | CRITICAL |
| No bid/ask spread on underlying (fills at open) | Understates execution cost | HIGH |
| Flat option cost model ignores IV, moneyness, DTE | Errors can be 2-5× for far OTM options | HIGH |
| No option chain data for contract selection | Cannot replay which contract was selected | HIGH |
| No IV expansion/contraction modelling | Ignores volatility P&L component | MEDIUM |
| No gap-open modelling for stops | Understates stop-loss costs | MEDIUM |
| No liquidity modelling (assumes always fills) | Overstates execution quality | MEDIUM |
| Same-bar stop/target ambiguity (conservative) | May slightly understate wins | LOW |

---

## 3. Cache Integrity (Phase 1 Fix Applied)

### Before Phase 1
Cache key: `feat_{first_session}_{last_session}_{len(uni)}.pkl`  
**Problem**: Changing any Config parameter silently reused stale features.

### After Phase 1  
Cache key: `feat_{first_session}_{last_session}_{len(uni)}_{cfg_fingerprint}.pkl`  
**Fix**: 8-char MD5 of all signal-extraction Config fields added to key. Any indicator parameter change invalidates the cache.

**Verified by**: `tests/test_phase1_fixes.py::TestBacktestCacheInvalidation` (7 tests pass).

---

## 4. Walk-Forward Validation Status (Phase 1 Fix Applied)

### Before Phase 1
`walk_forward_validate()` and `_fvs()` had a KeyError bug: accessed non-existent columns `net_r` and `gross_r`. The Champion/Challenger system was **non-functional**.

### After Phase 1
Fixed to use `r` (gross R) and `cost_r` from `run_variant()` output. `net_r = r - cost_r × cost_multiplier` computed correctly. Walk-forward validation now works for the available futures-based simulation.

**Verified by**: `tests/test_phase1_fixes.py::TestWalkForwardValidate` (5 tests pass).

### Current walk-forward limitation
Only a fixed 60/40 IS/OOS split is implemented. Rolling walk-forward with multiple windows and embargo periods is deferred to Phase 4.

---

## 5. Data Collection Strategy (Deferred to Phase 4)

To achieve `CERTIFIED` status for option-level backtesting:

1. **Historical option OHLCV**: Collect via Dhan API intraday endpoint for option security IDs. Requires systematic daily collection going forward (not available historically).

2. **Option chain snapshots**: Modify `attach_options()` to persist timestamped snapshots to `backtesting/datasets/optionchain/`. Build a schema for `{symbol}/{expiry}/{date}/{time}/`.

3. **Minimum data requirement**: 60+ trading sessions × 3 indices + top-20 stocks = ~1,440 option contract histories.

4. **Data quality requirements**: Bid/ask present, IV present, OI present, volume > 0 at signal times.

5. **Timeline**: Data collection must run for at least 3 months before option-level certification is possible.

---

## 6. Existing Backtest Run Verification

The existing runs in `backtesting/runs/2026/12/2026-12-06/` are futures-based simulations. All manifests should be tagged `INDICATIVE_ONLY`.

**Current runs**:
- `20261206_001412_PROD_current_product_2ccb31d_c41456b5` — futures simulation, production variant
- `20261206_001740_PROD_current_product_2ccb31d_c41456b5` — futures simulation, production variant

Both runs: **status = INDICATIVE_ONLY**. Not certified for option-level performance claims.

---

## 7. Safeguards in Place

| Safeguard | Implementation | Status |
|---|---|---|
| No look-ahead in feature extraction | `analyze()` uses `(df.index + bar) <= now` filter | ✅ Verified |
| Chronological IS/OOS split | `days[int(len(days) × split)]` cut | ✅ Verified |
| No future option chain access | Backtest doesn't call option_chain | ✅ Verified |
| Same-bar conservative assumption | `simulate()` checks stop before target | ✅ Verified |
| Feature cache Config-keyed | Phase 1 fix applied | ✅ Fixed |
| walk_forward column names | Phase 1 fix applied | ✅ Fixed |
| Minimum bar check in simulate() | `len(bars) < 3 → NO_DATA` | ✅ Verified |
| Survivorship bias | Universe built daily from live master | ⚠️ Partially mitigated |
| Data leakage across instruments | Instruments processed independently | ✅ Verified |

---

## 8. Disclaimer

All results from `backtesting/` are `INDICATIVE_ONLY`. They represent underlying-futures price movements with estimated flat option costs. They do not represent actual option-buying performance. Past simulation results do not predict future real-money outcomes. No certification of profitability is made or implied.

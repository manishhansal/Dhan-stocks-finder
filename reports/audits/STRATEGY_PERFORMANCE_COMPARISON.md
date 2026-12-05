# Strategy Performance Comparison
**Date**: 2026-12-06  
**Status**: INDICATIVE_ONLY — futures-based simulation with estimated option costs

---

## Important Disclaimer

All statistics in this document are from the futures-based simulation (`backtesting/`). They represent underlying price movements with estimated flat option costs. They are **not** actual option-buying performance figures. No claim of future profitability is made.

---

## 1. Existing Backtest Run Summary

Two runs exist in `backtesting/runs/2026/12/2026-12-06/`:
- `20261206_001412_PROD_current_product_2ccb31d_c41456b5`
- `20261206_001740_PROD_current_product_2ccb31d_c41456b5`

Both runs use the PROD variant (production rules: 2× risk scale, T1=1.5R, T2=3R, 24-bar time stop).

---

## 2. What the Backtest Measured (from run manifests)

The metrics in `metrics.json` for each run represent:
- R-multiples on the underlying future
- IS (60%) and OOS (40%) chronological split
- Net R after estimated flat option costs (STOCK: 0.00066R fixed + 0.00020R/hr theta; INDEX: 0.00030R + 0.00025R/hr)
- Not separated by CE/PE direction within each run

---

## 3. Known Performance Disparities

Based on the system's own analysis (from `explain_negative_expectancy()` and existing backtest commentary):

**Index signals (NIFTY/BANKNIFTY/SENSEX)**:
- OOS net R estimated positive in recent runs.
- Lower composite thresholds (45.0 vs 55.0 for stocks) are specifically set for indices.
- 3/7 engine alignment vs 4/7 for stocks.
- Comment in `config.py`: "the only part with positive backtest evidence" for `stock_signals=False`.

**Stock signals**:
- OOS net R historically negative or marginally positive.
- The `stock_signals=False` config flag exists specifically to run index-only mode.
- Root causes identified in `explain_negative_expectancy()`: (1) flat option costs consume gross R, (2) signals enter after most of the move is already complete, (3) need for earlier detection.

---

## 4. Required Independent Analysis (Deferred)

The following are required for a credible strategy comparison and are deferred to Phase 4 when option data becomes available:

1. **Index CE vs Index PE**: Independent win rates, expectancy, and drawdown.
2. **Stock CE vs Stock PE**: Independent analysis.
3. **Regime-specific performance**: TREND vs EXPANSION vs RANGE (not COMPRESSION).
4. **Time-of-day analysis**: 09:15–10:00, 10:00–11:00, etc. for each instrument category.
5. **Walk-forward with multiple windows**: Not just one 60/40 split.
6. **Confidence intervals**: Bootstrap or block-permutation for all summary stats.

---

## 5. Champion/Challenger Framework Status

**Before Phase 1**: `walk_forward_validate()` raised `KeyError: 'net_r'`. Non-functional.

**After Phase 1**: Column names fixed. The Champion/Challenger system now runs without error.

**Current champion**: PROD (production variant with risk_scale=2.0, T1=1.5R, T2=3R, 24-bar stop).

**Challenger**: Not yet defined. Any challenger must:
- Run on the same feature dataset.
- Be evaluated with equal cost multiplier.
- Pass promotion criteria: ≥100 forward paper trades, ≥20 sessions, positive net expectancy, PF > 1.30, no risk breaches.

---

## 6. Paper Trading Performance (Session Data)

Paper trading performance from `out/paper_journal.csv` and `reports/daily/` provides forward-validation data. Each session's results should be tracked separately for:
- Index signals
- Stock signals (when enabled)
- CE (LONG side)
- PE (SHORT side)

No cross-session performance summary is currently automated. This is a Phase 5 dashboard improvement.

---

## 7. What Would Constitute Sufficient Evidence for Strategy Promotion

Per the system's own promotion criteria in `ForwardValidationStats.promotion_check()`:

| Criterion | Minimum |
|---|---|
| Forward paper trades | ≥ 100 |
| Independent trading sessions | ≥ 20 |
| Net P&L | Positive |
| Profit factor | > 1.30 |
| Maximum drawdown | Within acceptable bounds |
| Risk breaches | 0 |

**Current status**: Insufficient forward paper data exists for any certification. The system has been running for ≤1 session of observed data. Minimum of 20+ sessions required.

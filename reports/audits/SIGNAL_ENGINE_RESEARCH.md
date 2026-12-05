# Signal Engine Research Report
**Date**: 2026-12-06  
**Status**: PHASE 2 PENDING — this document captures the existing engine audit findings

---

## 1. Seven-Engine Architecture (Verified)

The signal engine (`quantedge/signals.py`) implements 7 engines via the `analyze()` function. All engines are verified against the source code.

### Engine 1: Trend (ZLEMA-34)
**Hypothesis**: Zero-Lag EMA slope and position above/below ZLEMA indicates trend direction and strength.  
**Input**: Close prices, full session history.  
**Calculation**: `zlema(close, 34)` → slope over 5 bars ÷ ATR. Score = `clip(35 × slope + 20 × sign(close - ZLEMA))`.  
**Expected contribution**: Primary trend direction filter. Prevents counter-trend entries.  
**Gate usage**: `gate_fails()` checks `s × zlema_slope > 0` (direction alignment).  
**Data quality**: Requires `zlema_len + zlema_slope_bars` bars minimum. Computed on full history (not today only) — includes prior sessions.

### Engine 2: Momentum (ROC + RSI + Acceleration)
**Hypothesis**: Price moved significantly in the last 6 and 3 bars with RSI confirming and acceleration positive.  
**Input**: Close prices.  
**Calculation**: ROC6 and ROC3 in ATR units, RSI(7) normalized to -100/+100, ROC6 acceleration.  
**Gate usage**: `s × roc6 >= min_roc_atr` (stock: 0.80 ATR, index: 0.55 ATR).

### Engine 3: Liquidity (Sweep and Structure Breaks)
**Hypothesis**: Sweep below the 20-bar low then reclaim = bullish stop-hunt. Breaking the 20-bar high = bullish structure break.  
**Input**: OHLC.  
**Calculation**: Bull sweep = `low < prior_20bar_low AND close > prior_20bar_low AND sweep_depth >= 0.10 ATR`. Score: ±85 for sweep, ±25 for clean break.  
**Note**: This is a binary/discrete score, not continuous. High conviction levels only.

### Engine 4: Structure (Opening Range, Day High/Low, Prior Day)
**Hypothesis**: Breaking the opening range (first 15 min) or making new session highs/lows indicates structural momentum.  
**Input**: OHLC, session context.  
**Calculation**: OR break (+35), session high/low break (+40), position within day range (+25), prior day high/low (+20).

### Engine 5: Volume (RVOL × Candle Pressure)
**Hypothesis**: Strong volume relative to the same time of day on prior sessions, combined with volume-weighted candle pressure (bullish close vs. open), confirms institutional participation.  
**Input**: Volume, OHLC.  
**Calculation**: `rvol = 0.6 × rvol_cum + 0.4 × rvol_burst`. Pressure = `mean(sign(close - open) × volume, last 6 bars) ÷ total_volume`. Score = `clip(pressure × (40 + 0.6 × rvol_component))`.  
**Gate usage**: `rvol >= min_rvol_cum` (default 1.2).

### Engine 6: OI (Price vs OI, Z-scored)
**Hypothesis**: OI change relative to its historical standard deviation, combined with price direction, identifies institutional positioning conviction.  
**Input**: OI from futures candles.  
**Calculation**: `oi_30 = oi / oi_6bars_ago - 1`. Z-score against rolling std of daily OI changes. `oi_score = clip(0.6 × _oi_component(px_30, z30) + 0.4 × _oi_component(px_day, zday))`.  
**Gate usage**: `s × oi_score >= min_oi_score` (stock: 10.0, index: 5.0).

### Engine 7: VWAP (Distance and Slope)
**Hypothesis**: Price above VWAP with VWAP sloping up = buyers in control. Distance from VWAP indicates room to run.  
**Input**: OHLC, volume, session cumulative.  
**Calculation**: `vwap_score = clip(25 × sign(dist) + 20 × dist_in_atr + 40 × vwap_slope_in_atr)`.  
**Gate usage**: `s × vwap_dist > 0` (must be on correct side of VWAP). `s × vwap_dist <= max_vwap_dist_atr` (not too extended).

---

## 2. Regime Detection (Verified)

Four states: COMPRESSION, EXPANSION, TREND, RANGE.

| State | ATR Ratio | ER | ZLEMA Slope | Weights shift toward |
|---|---|---|---|---|
| COMPRESSION | < 0.75 | any | any | Structure + Liquidity (consolidation) |
| EXPANSION | > 1.25 | any | any | Momentum + Trend |
| TREND | n/a | > 0.25 | > 0.20 ATR | Trend (highest weight) |
| RANGE | other | other | other | Balanced |

**Gate**: COMPRESSION regime blocks stock signals entirely (`use_regime_filter=True`). For indices, COMPRESSION is allowed if `composite > min_composite + 10.0`.

---

## 3. UT Bot ATR Trailing Stop (Verified)

Ratcheting ATR stop (`ut_multiplier=1.5 × ATR`). Computed on the full price series (not today only). Price above the UT Bot stop = BULL state; below = BEAR state.

**Gate**: For non-early session, requires `ut_state == BULL` for LONG, `ut_state == BEAR` for SHORT.

---

## 4. Engine Alignment (Verified)

`aligned_count = count(engines where sign(engine_score) == sign(composite))`.  
Gate: `aligned_count >= min_aligned` (stock: 4/7, index: 3/7).

---

## 5. Known Weaknesses

### W1: OI interpretation not independently validated
The OI engine z-scores OI changes against historical std. The directional interpretation (long_buildup = bullish) follows the conventional model but has not been independently validated against actual outcomes in this dataset. The backtest does not separately measure OI engine contribution.

### W2: Liquidity engine has discrete/discontinuous scoring
The ±85 (sweep) / ±25 (break) design means a small price change can flip the engine score from 0 to ±85, creating signal instability near the boundary conditions.

### W3: VWAP is session-only (no overnight gap awareness)
Session VWAP is reset daily. A large gap-up at open starts the session VWAP at the gap price, so early-session VWAP distance may not reflect intraday trend properly.

### W4: 15m trend uses EMA (not VWAP slope or ADX)
The 15m filter uses `fast_EMA > slow_EMA` as a trend proxy. No ADX or other trend-strength confirmation. The filter provides direction but not strength of the trend.

### W5: No cross-instrument breadth in candle engine
The 7 engines score individual instruments without reference to market breadth. Market mood is computed separately but only applied as a rank adjustment, not an engine gate.

---

## 6. Research Agenda (Phase 2)

The following improvements are deferred to Phase 2:

1. **Independent feature importance**: Measure each engine's marginal contribution using chronological out-of-sample holdout. Run the backtest with one engine disabled at a time.

2. **Rolling normalization**: Normalize composite scores against their rolling distribution to prevent threshold drift as market conditions change.

3. **Market regime performance breakdown**: Separate backtest results by regime state (COMPRESSION, EXPANSION, TREND, RANGE). Expected: COMPRESSION signals should show negative expectancy (the regime gate exists for this reason).

4. **CE vs PE independent validation**: Run the backtest separately for LONG and SHORT sides. Expected: asymmetry in win rates and expectancy between CE and PE buying.

5. **Time-of-day analysis**: Separate backtest results by entry hour. Expected: 09:15–10:00 and 14:00–15:00 windows may show different characteristics.

6. **OI wall and PCR analysis**: Not currently implemented. Add PCR and OI concentration features to the option quality assessment.

7. **IV regime detection**: India VIX is used in mood but not in signal scoring. High-IV environments (IV > percentile 70) may warrant different stop widths and target multipliers.

---

## 7. Data Availability Assessment

| Data type | Available | Quality | Used |
|---|---|---|---|
| Underlying 5m OHLCV | Yes | Good | Yes |
| Futures OI (5m) | Yes | Good | Yes |
| Index spot (5m) | Yes | Good | Yes |
| 15m OHLCV | Yes | Good | Yes |
| Option OHLCV (historical) | No | N/A | No |
| Option bid/ask (historical) | No | N/A | No |
| Option OI snapshots (historical) | No | N/A | No |
| IV time series | Live only | N/A | Live only |
| Greeks (historical) | No | N/A | No |

Conclusion: All backtest results are `INDICATIVE_ONLY` for option-level performance. R-metrics are on the underlying future.

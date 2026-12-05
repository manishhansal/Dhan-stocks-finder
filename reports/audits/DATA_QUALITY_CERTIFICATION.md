# Data Quality Certification
**Date**: 2026-12-06  
**Status**: UNDERLYING DATA — ADEQUATE | OPTION DATA — NOT AVAILABLE

---

## 1. Data Sources

| Source | Type | Coverage | Quality |
|---|---|---|---|
| Dhan API intraday | 5m futures OHLCV + OI | Live + ~60 days cache | ADEQUATE |
| Dhan API intraday | 15m futures OHLCV | Live + ~3 days cache | ADEQUATE |
| Dhan API option chain | Live snapshot | Live only | LIVE_ONLY |
| Dhan API option chain | Historical | NOT AVAILABLE | NOT_AVAILABLE |
| Dhan WebSocket | Live tick data | Live only | LIVE_ONLY |
| Dhan scrip master | Universe | Daily refresh | ADEQUATE |

---

## 2. Underlying Data Quality (5m Candles)

### Validation checks performed by `_data_quality_check()` (backtest.py)
- Missing instruments (no candle data)
- OI column entirely NaN
- Sparse data (< 5 bars/day average)

### Validation in `analyze()` (signals.py)
- Empty DataFrame → `None` (no signal)
- OI is NaN or ≤ 0 on the latest bar → `None`
- ATR ≤ 0 → `None`
- Close ≤ 0 → `None`
- Not enough bars for the lookback period → `None`
- Stale last bar (> `max_stale_bars` = 2 bars old) → `None`

### Timestamp normalization (dhan_client.py)
Dhan has shipped both Unix epoch and 1980-based epoch timestamps. `normalize_timestamps()` tries 6 combinations (2 bases × 3 IST shifts) and selects the interpretation with the most bars in 09:15–15:30 IST.

**Known limitation**: This heuristic may fail for instruments with very thin trading where most bars fall outside session hours. No unit test covers all edge cases.

---

## 3. Option Data Quality

### Live (session)
- LTP, bid, ask from `option_chain` REST call at signal detection time.
- VWAP from exchange `average_price` field.
- OI, volume, greeks from `option_chain`.
- LTP refreshed every poll (5s) via `marketfeed/quote`.

### Historical
**NOT AVAILABLE**. No historical option OHLCV, bid/ask, or IV time series are stored.

**Consequence**: All backtest option-cost estimates are theoretical. No historical option price validation is possible without a systematic data collection program.

---

## 4. Data Quality Gates in Signal Generation (Verified)

| Gate | Implementation | File |
|---|---|---|
| Stale candle bar | `(now - last_bar_time) > max_stale_bars × interval` | `signals.analyze()` |
| Missing OI | `df.oi.isna().all()` or `t.oi.iloc[-1] <= 0` | `signals.analyze()` |
| Thin liquidity | `turnover < min_turnover_12bars × (n/12)` | `signals.gate_fails()` |
| Low RVOL | `rvol < min_rvol_cum` | `signals.gate_fails()` |
| Stale option quote (entry) | `quote_age_s > paper_max_quote_age_s` | `papertrader._open()` |
| Feed health blocking | `feed_stale_block_s = 60s` | `config.py` |
| No recent trade | `last_trade_age > live_max_trade_age_s` | `live.evaluate()` |
| Thin intraday turnover | `dvol × ltp < live_min_window_turnover` | `live.evaluate()` |

---

## 5. Missing Data Handling Policy

| Condition | Response | Audit trail |
|---|---|---|
| No candle data for instrument | Skip instrument | `live.py` stderr warning |
| Missing OI in candles | Returns `None` from `analyze()` | Silent skip |
| No option quote at entry | LTP_ONLY execution quality | Logged in journal |
| Stale option quote at entry | REJECTED with STALE_QUOTE | Audit log entry |
| No LTP at session end | P&L=0, NO_EXECUTABLE_QUOTE | Risk event log (Phase 1 fix) |
| Feed silent > 60s | Block new signals | `feed_stale_block_s` gate |

---

## 6. Data Quality Manifests

The backtest system writes machine-readable manifests to `backtesting/runs/*/data-quality.json`. These include per-instrument coverage metrics.

The `--quality-check` flag for `quantedge.backtest` runs `_data_quality_check()` and reports:
- Instruments with no candle data
- Instruments with all-NaN OI
- Instruments with < 5 bars/day average

---

## 7. Limitations and Gaps

### GL-1: No OI continuity validation
OI values in futures candles from Dhan may have discontinuities (contract rolls, corporate actions). No cross-bar OI continuity check is implemented.

### GL-2: No expiry-adjusted OI normalization
During rollover week, the near-month contract has declining OI while the next month builds. The OI signal may be noisy during this period. `opt_min_dte = 2` skips expiry-week contracts for options, but the futures OI is still used for signal scoring.

### GL-3: Lot size changes not tracked
Corporate actions (splits, bonuses) can change lot sizes. The instrument master is refreshed daily, but historical lot sizes are not tracked. This could affect position sizing calculations in the backtest.

### GL-4: Exchange holiday coverage
The backtest uses sessions from the downloaded candle data. Exchange holidays should produce no data, but partial trading days (early closes) are not specifically handled.

### GL-5: 100% underlying coverage ≠ 100% option coverage
The data quality status `DATA_AVAILABLE` in daily reports refers to whether closed trades exist in the paper journal. It does NOT imply option data coverage. All reports include the disclaimer: "DATA_AVAILABLE" if closed else "NO_TRADES_THIS_SESSION".

---

## 8. Certification Summary

| Category | Status | Certification |
|---|---|---|
| Underlying 5m candle data | Passes all implemented checks | CONDITIONALLY ADEQUATE |
| Futures OI data | Present, not continuity-checked | CONDITIONALLY ADEQUATE |
| Index data (NIFTY/BANKNIFTY/SENSEX) | Adequate | ADEQUATE |
| 15m candle data for trend filter | Adequate | ADEQUATE |
| Live option LTP | Fresh with 30s staleness gate | ADEQUATE FOR PAPER TRADING |
| Historical option data | Not available | NOT CERTIFIED |
| Option-level backtest | Not available | NOT CERTIFIED |

**Overall**: CERTIFIED for underlying-data signal generation and paper trading. NOT CERTIFIED for option-level historical validation.

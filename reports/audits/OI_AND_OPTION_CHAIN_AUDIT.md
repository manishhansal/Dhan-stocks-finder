# OI and Option Chain Audit
**Date**: 2026-12-06  
**Status**: Phase 2 pending — this document records current state findings

---

## 1. Current OI Implementation (Verified)

### Futures OI (candle engine)
**File**: `quantedge/signals.py`, Engine 6

- OI from 5m futures candles (OI per bar from Dhan intraday API).
- 30-minute OI change: `oi_now / oi_6bars_ago - 1`.
- Day OI change: `oi_now / prior_session_close_oi - 1`.
- Both z-scored against rolling std of daily OI changes.
- OI state classification (LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING, LONG_UNWINDING) uses price direction × OI change direction.

**What's missing**:
- No multi-timeframe OI change tracking (1m, 3m, 5m, 15m separately).
- No OI acceleration computation.
- No persistence of OI snapshots for future backtesting.

### Option OI (option chain, live)
**File**: `quantedge/option_plan.py`, `pick_option()`

- Current OI from live option chain call.
- Previous session OI from `previous_oi` field.
- Session OI change = `(oi - prev_oi) / prev_oi`.
- OI direction: for CE (buying call): `oi_chg < 0` = SHORT_COVERING (preferred); `oi_chg >= 0` = NEW_SHORT_ENTRY (risky).

**What's missing**:
- No intraday OI change tracking (session snapshots).
- No OI acceleration.
- No historical OI data for backtesting.

---

## 2. OI State Classification Issues

### Traditional OI interpretation is probabilistic, not deterministic
The current implementation treats the OI state quadrant (price × OI direction) as a reliable indicator. In practice:
- Short covering (price up, OI down) = bullish. But delta hedging by MM can cause the same pattern.
- Long buildup (price up, OI up) = bullish. But new short positions also increase OI.

The system acknowledges this via `_oi_opt_state()` which returns `SHORT_COVERING` or `NEW_SHORT_ENTRY` for CE buying, and treats these as PREFERRED vs. RISKY rather than CERTAIN.

### No confidence or data quality flags on OI classification
OI state is reported as a definitive string (e.g. "LONG BUILDUP") with no confidence score or data quality note.

---

## 3. PCR and OI Walls — Not Implemented

The following are not currently in the system:
- Put/Call Ratio computation
- Maximum OI concentration tracking
- OI wall identification
- Distance from OI wall
- Price reaction around OI levels

These are deferred to Phase 2 signal intelligence improvements.

---

## 4. Option Chain Intelligence — Current State

**File**: `quantedge/optionchain.py`, `quantedge/option_plan.py`

### What's implemented
- Buyer-trap filter: skip strikes where `ltp < vwap_opt × (1 - opt_vwap_trap_thr)`.
- OI direction quality check: prefer `oi_chg < 0` for CE buying.
- VWAP premium bonus: strikes above their session VWAP are preferred.
- Quality note classification: SHORT_COVERING_BLAST / ABOVE_VWAP / warning.

### What's missing
- No bid/ask depth tracking beyond spread.
- No option-chain snapshot persistence.
- No IV change tracking.
- No premium momentum computation.
- No option-chain comparison across multiple scan times.

---

## 5. Phase 2 Research Agenda

1. **Timestamped option-chain snapshots**: Persist snapshots to `backtesting/datasets/optionchain/` with structure `{date}/{underlying}/{time}/`. Include: strike, CE/PE, LTP, bid, ask, OI, prev_OI, volume, IV, greeks, timestamp, source.

2. **Multi-timeframe OI changes**: Track 1m, 3m, 5m, 15m OI changes for both futures and option contracts. Only calculate when sufficient snapshots exist.

3. **PCR computation**: Compute Put/Call Ratio from option chain at each scan time. Use as a contextual filter (not a primary signal).

4. **OI wall identification**: Find strikes with the highest OI concentration as percentage of total. Track changes in concentration. Note distance from current spot.

5. **IV regime detection**: Track IV percentile rank relative to 30-day history. Use to adjust option target multipliers.

---

## 6. Data Limitations

| Required for Phase 2 | Available | Notes |
|---|---|---|
| Intraday OI snapshots (option) | No | Must start collecting |
| Intraday IV time series | No | Must start collecting |
| Historical bid/ask data | No | Critical for realistic backtesting |
| Greeks time series | No | Required for IV regime |

**Recommendation**: Begin systematic data collection immediately. Run `attach_options()` with snapshot persistence enabled in parallel with live session monitoring.

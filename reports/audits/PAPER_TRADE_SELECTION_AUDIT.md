# Paper Trade Selection Audit
**Date**: 2026-12-06  
**Status**: Phase 1 fixes applied — Phase 3 improvements pending

---

## 1. Current Selection Architecture (Verified)

### Pipeline
```
active signals (from LiveEngine)
  → _rank_signals() — quality gate + rank by ev.activity + composite + mood_adj
  → _try_open_positions() — position budget gate
  → _open() — 10+ entry gates
  → PaperPosition created
```

### Quality gates in `_rank_signals()`
1. `sig.option is not None` — option plan required
2. `ev.passes` — live gates passed
3. Not BUYER_TRAP (`opt_quality != BUYER_TRAP`)
4. `ev.rvol >= MIN_RVOL` (1.2)
5. `spread_pct <= MAX_SPREAD_PCT` (3%)
6. `opt["oi"] >= MIN_OI_LOTS × lot` (10 lots)
7. `sig.rank >= MIN_RANK` (55.0)
8. Option quality gate: ABOVE_VWAP or SHORT_COVERING_BLAST when VWAP is known

### Entry gates in `_open()`
0a. Signal deduplication (ConsumedSignalRegistry)
0a2. BUYER_TRAP defensive check
0b. Missing signal_id warning
0c. Option quality gate (ABOVE_VWAP or SC_BLAST required when VWAP known)
1. Entry fill with slippage
**2. Quote freshness — PHASE 1 FIX (now rejects stale quotes)**
3. Index position sizing
4. Capital check
5. Risk-budget stop calculation
6. Viability: MIN_ENTRY_PX (Rs 3), MIN_STOP_PCT (5%)
6b. Net risk gate
7. Aggregate risk gate
8. Create trade ID
9a-d. Crash-safe position creation

---

## 2. Ranking Logic (Current)

```python
sig.rank = ev.activity + 0.25 × max(0, s × base_composite) + mood_adj
```

Where:
- `ev.activity` = live 3-min activity score (0–100)
- `base_composite` = 5m candle composite (±100)
- `mood_adj` = mood bonus (±8 max at |mood|=100)

**Limitation**: Ranking is based on activity and composite score, not expected net R. The TradeOpportunityScorer with EV model is deferred to Phase 3.

---

## 3. Known Gaps (Deferred to Phase 3)

### Gap 1: No expected-value gate
Candidates are not filtered by estimated expected net R. A signal can proceed even if the estimated P(win) × avg_win < P(loss) × avg_loss after costs.

### Gap 2: No portfolio correlation check
Multiple signals for NIFTY, BANKNIFTY, and SENSEX may all be accepted simultaneously, creating highly correlated positions counted as independent.

### Gap 3: Paper profit target ignores option plan T1
`PaperPosition.profit_target_px = entry + PROFIT_TARGET_RS / qty` (fixed Rs target). The option plan's delta-projected T1 (`opt["t1"]`) is not used. This creates a systematic mismatch between signal intent and paper performance measurement.

**Example**: For option entry=50, lot=50, opt["t1"]=60 (20% move):
- Paper target = 50 + 1500/50 = 80 (60% above entry — rarely reached)
- Signal T1 = 60 (20% move — realistic)

This means paper trades almost always time out or hit the stop before reaching the fixed Rs target, underrepresenting what the signal actually expected to earn.

### Gap 4: Pending signal revalidation incomplete
When a pending signal (waiting for option) finally gets an option, `_update_pending()` calls `_open()` without rechecking market regime or signal freshness. The signal may be 90 seconds old.

### Gap 5: No sector/index exposure limit
Multiple NIFTY options and multiple large-cap tech stocks can all be in the book simultaneously without any cap.

---

## 4. Counterfactual Tracking — Not Implemented

The system does not track what would have happened to rejected signals. This prevents identification of:
- Overly restrictive filters
- Useful rejection conditions
- Missed profitable opportunities
- False-positive rejections

The rejected signal audit trail exists (`_signal_registry.add_audit()`), but outcome tracking of rejected signals is deferred to Phase 3.

---

## 5. Phase 3 Improvements Needed

1. **TradeOpportunityScorer**: Replace activity-based ranking with expected net R.
2. **Portfolio-aware selection**: Check open positions before accepting correlated signals.
3. **Paper target from option T1**: Wire `opt["t1"]` into `PaperPosition.profit_target_px`.
4. **Pending revalidation**: Recheck regime + freshness before entering a pending signal.
5. **Counterfactual tracking**: Persist rejected candidates with realistic paper outcomes.
6. **Cooldown awareness in ranking**: Skip signals in cooldown before they enter the pending queue.

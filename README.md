# TITAN 5m — NSE Stock Research & Paper Trading System

> **Branch: `feat/only-titan`** | Strategy: TITAN Order Flow Momentum Pro
> Status: **Research and paper only** · Live execution permanently DISARMED
> Current HEAD: `43639126` | Last audit: 21 December 2026

---

## Important: Research verdicts

The following table reproduces the independent one-year review results (Dec 2025 – Dec 2026,
NSE F&O-eligible stocks, Upstox 5-min cash-equity candles). All results are
**RESEARCH_ONLY**. No strategy has cleared the evidence threshold for manual review.
A valid, complete result may be that every strategy fails.

| ID | Rule | Observations | Gross bp | Net at 10 bp | Net at 15 bp | Delayed net at 10 bp |
|---|---|---:|---:|---:|---:|---:|
| T0 | Current TITAN, reference exits | 324 | −1.16 | −11.16 | −16.16 | −16.02 |
| T1 | TITAN with same-time volume | 188 | +4.45 | −5.55 | −10.55 | −13.87 |
| T2 | TITAN with initial stop and VWAP exit | 324 | −4.71 | −14.71 | −19.71 | −15.74 |
| T12 | Both changes | 188 | +0.82 | −9.18 | −14.18 | −11.14 |
| ORB | Opening-range breakout with relative volume | 3,401 | +4.31 | −5.69 | −10.69 | −6.59 |
| BAND | Intraday noise bands with VWAP | 29,336 | +3.45 | −6.55 | −11.55 | −7.37 |
| T_ORB | T0 with prior or simultaneous ORB confirmation | 47 | −3.35 | −13.35 | −18.35 | −22.67 |

**T1_30_PROTECTED (priority hypothesis):** T1 entries, initial D stop, 30-min exit.
Protected 95% interval at 10 bps: **−12.48 to +11.35 bps** (188 events, 10,000 cluster resamples).
This interval does not establish prospective performance. Treat the 30-minute horizon as a frozen
hypothesis requiring independent forward validation.

> No tested combination justifies automatic promotion. Keep all experiments selectable for
> review and preserve the losses. Never optimize until a green result appears.

---

## Corrections applied (Dec 2026 audit — repair 43639126)

Repairs from `TITAN_Readiness_43639126/TITAN_Readiness_43639126.md` applied on `feat/only-titan`.
All 12 identified failures are fixed; 3 controls are preserved; 17 tests added permanently to `tests/`.

### §1 — Time and capital

| # | File | Defect | Fix |
|---|------|--------|-----|
| 1 | `account_simulator.py` `try_enter` | Cash settled immediately in the same call — four ₹100 entries at 09:35 all due at 11:50 committed ₹1,99,000 against ₹50,000 | Advance simulation clock before every new entry: close all positions whose `exit_hhmm ≤ entry_hhmm`, freeing their reserved cash first |
| 2 | `account_simulator.py` `try_enter` | Position limit and duplicate-ISIN checks were dead code — `_open` was never populated, so `len(self._open)` was always 0 | Positions now added to `_open` and kept there until their exit time; limit and duplicate checks fire correctly |
| 3 | `account_simulator.py` `try_enter` | Future gross_bp immediately changed `_cash`, so a 09:40 order received different buying power depending on the 11:50 outcome of a prior 09:35 order | Reservation uses stop-exit cost (independent of gross_bp); `_cash` is only updated when `_close_position` is called at the actual exit time |
| 4 | `account_simulator.py` `try_enter` | `except (ValueError, Exception): pass` in the per-rule ledger loop silently discarded invalid paths | Replaced with `_log.warning(...)` — explicit reason logged, never swallowed |
| 5 | `research_strategies.py` `run_multi_strategy_backtest` | Single pooled `AccountBook()` mixed T0, T1, ORB and BAND paths into one capital curve | Per-rule ledgers: `{rule: AccountBook() for rule in strategies}`. Each rule gets its own independent ₹50,000; curves are never cross-contaminated. No-trade sessions recorded with flat equity |

### §2 — Valid inputs and frozen plan

| # | File | Defect | Fix |
|---|------|--------|-----|
| 6 | `scanner.py` offline path | Offline mode made two HTTP requests — `get_fo_universe_on_date` and `build_universe` both attempted network downloads | When `offline=True`, skip both calls; use `client.get_offline_symbols()` from local cache only. `_CachedClient` and `_EmptyClient` both expose this method |
| 7 | `scanner.py` offline path | 8-session / 600-bar cache passed as a 247-session annual backtest and returned success | Coverage check added: `sessions_with_data < max(1, len(sessions) // 10)` returns non-zero. 8/247 ≈ 3% < 10% → rejected |
| 8 | `scanner.py` online + offline paths | Explicit `--research-plan /path/missing.json` was silently created instead of rejected; `run_multi_strategy_backtest` was dispatched regardless | Plan file checked for existence before dispatch in both the offline (`if getattr(a, "titan_backtest") and getattr(a, "offline")`) and online backtest paths |
| 9 | `scanner.py` service loop | `--shadow-only --research-plan absent.json` launched `run_titan_service` without checking if the plan existed | Plan existence check added before the service loop starts; returns non-zero with a clear message if the plan is missing |
| 10 | `scanner.py` online + offline paths | Walk-forward used `run_dir_glob[-1]` (last CSV by filename) which could silently pick an older run if multiple match the glob | `run_multi_strategy_backtest` now accepts `out_dir_ref: list = None`; populates it with the precise run directory. Callers use `run_dir_ref[0]` directly |
| 11 | `scanner.py` offline path | `--walk-forward` flag was parsed but never applied in the offline dispatch path, which returned before reaching the walk-forward block | Walk-forward applied in the offline path after a successful backtest, using the precise run directory from `out_dir_ref` |

### §3 — Future information and rule drift

| # | File | Defect | Fix |
|---|------|--------|-----|
| 12 | `research_strategies.py` `_run_titan_rules` | T_ORB used `orb_hit <= conf_idx` — a 09:40 close (bar 4) confirmed a 09:35 entry (also bar 4), encoding look-ahead bias | Changed to strict `orb_hit < conf_idx`; the ORB break close must be fully known before the TITAN entry bar opens |
| 13 | `research_strategies.py` `_run_orb_paths` | No mean daily volume filter; a stock with 75,000 shares/day qualified for the ORB top-20 | Added: `mean_daily_vol >= 1,000,000` computed from prior `SLOT_HISTORY_SESSIONS` sessions |
| 14 | `research_strategies.py` `_run_orb_paths` | No normalized ATR filter; a stock with 0.8% daily range qualified | Added: `atr / today_open > 0.01` (> 1%). `today_open` and `mean_daily_vol` stored in `_orb_universes` by `_process_day` |
| 15 | `research_strategies.py` `_run_orb_paths` | ORB hard stop used full daily ATR (`unit_r = atr`) instead of one-tenth. Prior ATR of ₹2 gave ₹2 risk, test expected ₹0.20 | Changed to `unit_r = 0.10 * atr` per master prompt §3 |

---

## Corrections applied (Dec 2026 audit — repair 38247430)

Repairs from `TITAN_Kiro_Repair_38247430/TITAN_Kiro_Repair_38247430.md` applied on `feat/only-titan`:

| # | File | Defect | Fix |
|---|------|--------|-----|
| 1 | `nse_calendar.py` | Holi hard-coded as 2026-03-25; 10 extra dates and 9 absent dates vs NSE archive | Reconciled all 19 `calendar_diff.csv` entries; Holi corrected to 2026-03-03; 2026-11-08 special session added; 247 sessions confirmed |
| 2 | `research_strategies.py` `compute_rolling_features` | Mixed 72/75-bar histories failed with inhomogeneous NumPy array error | Replaced row-position alignment with clock-slot matrix (`slot_vol_matrix`); NaN-fills missing slots; ATR and noise bands computed slot-safely |
| 3 | `research_strategies.py` `_simulate_path_underlying` | flat30 exit style hit profit target early (no profit cap on T1_30_PROTECTED) | Added `exit_style != 'flat30'` guard before target-hit check; gap cap and trailing stop still apply |
| 4 | `research_strategies.py` `_run_titan_rules` | Entry set to `conf_idx + 1` (bar after confirmation), adding an extra 5-minute lag | Changed to `entry_idx = conf_idx`; entry is at the confirmation bar's open per master prompt §2 |
| 5 | `research_strategies.py` `_run_orb_paths` | ORB paths never created; `_run_orb_paths` and `_apply_orb_ranking` were stubs | Implemented `_run_orb_paths`: stores bars in `_orb_universes`, ranks by RVOL descending+ISIN ascending, selects top 20, creates paths at `orb_hit+1`; called from `finalize()` |
| 6 | `titan_backtest.py` `_run_one_symbol` | Missing `confirmation`, `label_bar`, `unit_r`, `confirmation_atr` exports; consumer received None for all | Added fields; `confirmation` = close time of stage-5 bar = `open_time + 5 min`; `unit_r` = `conf_fu.stop_distance`; `confirmation_atr` = `conf_fu.atr_now` |
| 7 | `account_simulator.py` `DhanEquityCostModel` | Brokerage fixed at ₹20/order × 2 = ₹40; Dhan tariff is min(₹20, 0.03%/order) | Changed to `min(_BROKERAGE_MAX_PER_ORDER, _BROKERAGE_PCT × turnover)` per leg; two ₹10,000 legs → ₹6 brokerage |
| 8 | `walk_forward.py` `_eval_window` | `day_grp.count` accessed pandas DataFrame `.count()` method instead of `"count"` column → `KeyError` | Changed to `day_grp["count"]` throughout (3 occurrences) |
| 9 | `walk_forward.py` `ResearchPlan.compute_version` | Hash excluded `embargo_days`, `train_months`, `valid_months`, `step_months`, `data_sha`; fingerprint unchanged on plan mutations | Added all window and data fields to the JSON payload |
| 10 | `dashboard.py` | `_handle_v1` routed `/api/v1/research` to missing `_handle_research` → `AttributeError` on every request | Implemented `_handle_research`: read-only scan of `BACKTEST_ROOT`, returns `{"RESEARCH_ONLY": True, "runs": [...]}` with per-run status |
| 11 | `scanner.py` `main` | `--titan-backtest --offline` path loaded dotenv and constructed `DhanClient` before the offline client stub | Offline backtest dispatched before `_load_dotenv` and before credential check; uses anonymous `_OfflineClient` |
| 12 | `tests/test_research_contract.py` | `test_holi_excluded` asserted 2026-03-25 as Holi (wrong date) | Updated to 2026-03-03 with documentation comment referencing NSE circular and `calendar_diff.csv` |

---

## Strategy implementations

### Modules

| Module | Purpose |
|--------|---------|
| `quantedge/nse_calendar.py` | NSE exchange calendar (holidays, special sessions, CAS boundaries) |
| `quantedge/research_strategies.py` | Multi-strategy runner: T0, T1, T2, T12, T1_30_PROTECTED, ORB, BAND, T_ORB |
| `quantedge/account_simulator.py` | ₹50,000 personal account simulator with Dhan brokerage cost model |
| `quantedge/walk_forward.py` | Rolling-window walk-forward validation framework |

### Strategy definitions

| Strategy | Entries | Exit | Key filter |
|---------|---------|------|-----------|
| T0 | TITAN confirmed Strong Buy/Sell | 2.5× stop target, 1D trailing | Full indicator state, 0.10 ATR buffer |
| T1 | T0 | T0 | + same-slot RVOL ≥ 1.50 on label candle |
| T2 | T0 | VWAP close-exit or time | — |
| T12 | T1 | T2 | Both filters together |
| T1_30_PROTECTED | T1 | 30-min timeout + initial D stop | Priority hypothesis for forward validation |
| ORB | First-bar breakout, top-20 by opening RVOL | 0.10 × prior ATR stop | Opening RVOL ≥ 1.0, mean vol ≥ 1 M/day, norm. ATR > 1%, 14 prior sessions |
| BAND | 30-min checkpoint above/below noise band + VWAP | Next failing checkpoint | 14-session average absolute return width |
| T_ORB | T0 with **prior** ORB break confirmed (strict `orb_hit < conf_idx`) | T0 | ORB close must be fully known before TITAN entry bar opens |

---

## CLI reference

### Single-strategy baseline (T0)

```bash
python -m quantedge --titan-backtest --stock-only --offline \
    --from 2025-12-19 --to 2026-12-18 \
    --strategy T0 --run-label baseline
```

### Multi-strategy comparison (all eight rules)

```bash
python -m quantedge --titan-backtest --stock-only --offline \
    --from 2025-12-19 --to 2026-12-18 \
    --strategy T0,T1,T2,T12,T1_30_PROTECTED,ORB,BAND,T_ORB \
    --run-label comparison
```

### Walk-forward validation — offline mode

Walk-forward now works in offline mode. The plan file must already exist (create it
on a first run, then pass it back with `--research-plan`).

```bash
# Step 1 — create the frozen plan on a first run (no --research-plan yet)
python -m quantedge --titan-backtest --stock-only --offline \
    --from 2024-01-01 --to 2026-12-18 \
    --strategy T0,T1_30_PROTECTED \
    --run-label wf_v1

# Step 2 — walk-forward with the precise run directory (never re-globbed by name)
python -m quantedge --titan-backtest --stock-only --offline \
    --from 2024-01-01 --to 2026-12-18 \
    --strategy T0,T1_30_PROTECTED \
    --research-plan research-plan.json --walk-forward \
    --run-label wf_v1
```

The walk-forward engine requires at least three complete 12/3-month folds.
One year of data yields zero complete folds: `INSUFFICIENT_DATA` is returned.
Target ≥ 3 years of entitled history.

### Shadow review — requires a frozen plan

```bash
# --research-plan must point to an existing file; missing plan is rejected before launch
python -m quantedge --auto --titan-mode review --shadow-only \
    --research-plan research-plan.json
```

### Offline replay (no credentials)

```bash
export KIT="$PWD/TITAN_Only_Kiro_Kit"
python -m quantedge --titan-replay $KIT/replay --asof "2026-12-18 10:15"
```

---

## Architecture

```
DhanClient (read-only data)
        │
        ├─→ TitanSymbolEngine     ← 5m bar → 6-stage setup progression
        │          │
        │          ▼
        │   run_live_titan_scan   ← one pass per bar close
        │          │
        │          ▼
        │   titan_service.py      ← 5-min loop (--titan-mode paper/review)
        │          │
        │          ▼
        │   TitanPaperBook        ← paper journal (titan_paper_journal.jsonl)
        │
        └─→ MultiStrategyRunner   ← research-only, no paper entries
                   │
                   ▼
            backtesting/<run_id>/  ← comparison.csv, candidate_paths.csv
            (run_dir returned via out_dir_ref — never re-globbed by filename)
                   │
                   ▼
            WalkForwardEngine      ← rolling 12/3-month windows
                   │
                   ▼
            Per-rule AccountBooks  ← one independent ₹50k ledger per strategy rule
            account_{rule}_equity.jsonl written per rule; curves never pooled
```

Dashboard reads `titan_state.json` via `/api/v1/titan`.
Research comparison is available at `/api/v1/research` (read-only, `RESEARCH_ONLY` tag).

---

## ₹50,000 personal account simulation

The account simulator (`account_simulator.py`) models a small personal account
with strict intraday capital controls.

| Parameter | Value |
|-----------|-------|
| Starting capital | ₹50,000 per rule (independent ledgers) |
| Max open positions | 3 (one per underlying per rule) |
| Max planned loss per trade | ₹1,000 |
| Max concurrent planned risk | ₹3,000 |
| Daily loss lock | ₹5,000 |
| Brokerage model | Dhan equity intraday: min(₹20, 0.03% of turnover) per order |

**Capital invariants enforced:**

- Cash is reserved at entry and only released when the position's scheduled exit time passes.
  A same-session entry at 09:40 cannot see the ₹ outcome of a 09:35 position still open at 11:50.
- Reservation uses stop-exit costs (outcome-neutral), so a future gross_bp value never
  changes the buying power visible to earlier entries.
- Position limit and duplicate-underlying checks operate on the live `_open` list, not a
  stale counter.
- P&L reconciled exactly once: at `_close_position` (advance-clock or `daily_close`).
- No-trade sessions appear in every rule's equity curve with flat equity.

> RESEARCH_ONLY: fills are 5-min OHLCV proxies. Validate against actual fills before use.

Cost sensitivities (round-trip basis points): 0, 10, 15, 20 bps plus broker-model.

---

## ORB eligibility specification

The ORB strategy (`_run_orb_paths`) applies the following eligibility gates in order,
recording an explicit skip reason for every excluded candidate:

| Gate | Threshold | Variable |
|------|-----------|---------|
| Opening RVOL | ≥ 1.0 (first bar vs 14-session mean) | `rvol_orb` |
| Mean daily volume | ≥ 1,000,000 shares (prior 14 sessions) | `mean_daily_vol` |
| Normalized ATR | > 1% (prior 14-session mean ATR / today's open) | `atr / today_open` |
| Warm-up | ≥ 14 complete prior sessions | `SLOT_HISTORY_SESSIONS` |
| Hard stop distance | 0.10 × prior daily ATR (₹2 ATR → ₹0.20 risk) | `unit_r = 0.10 * atr` |
| Universe cap | Top 20 by opening RVOL; stable ISIN tie-breaking | `top20_isins` |

T_ORB additionally requires `orb_hit < conf_idx` (strict): the ORB break bar's
close must be fully known before the TITAN entry bar opens.

---

## Calendar limitations

The NSE exchange calendar in `nse_calendar.py` is a best-effort implementation for
the study window (Dec 2025 – Dec 2026). It correctly handles:
- Republic Day exclusion (Jan 26, 2026)
- Budget Sunday inclusion (Feb 1, 2026)
- CAS transition boundaries (Aug 3, Dec 7, 2026)

The calendar produces **247 sessions** for the reviewed evidence window.
Verify against the official NSE circular
[CMTR71775.pdf](https://nsearchives.nseindia.com/content/circulars/CMTR71775.pdf)
for production use.

---

## Build prerequisites

```bash
pip install -r requirements.txt
```

Required extras for research module: `numpy>=1.24`, `pandas>=2.2`.

---

## Test matrix

| Suite | Command | Expected |
|-------|---------|----------|
| Readiness (17 cases) | `pytest -q tests/test_titan_readiness.py` | 17 passed |
| Repair kit (16 cases) | `pytest -q TITAN_Kiro_Repair_38247430/test_titan_research_flow.py` | 16 passed |
| Full offline suite | `pytest -q tests/ TITAN_Kiro_Repair_38247430/ TITAN_Strategy_Research_Kiro_Kit/checks/` | 568 passed, 24 skipped |
| Arithmetic reconcile | `python TITAN_Strategy_Research_Kiro_Kit/checks/reconcile.py` | PASS |

**Skipped tests** require the `KIT` environment variable pointing to `TITAN_Only_Kiro_Kit` replay
fixtures, or an open market session with valid Dhan credentials.

**Automatic test collection** (`pytest tests/`) picks up all 568 passing tests.
`TITAN_Readiness_43639126/` is excluded from auto-discovery via `norecursedirs` in `pytest.ini`
(it is the original reproduction kit; the permanent copy lives in `tests/test_titan_readiness.py`).

### What the 17 readiness tests verify

| Group | Tests | Verifies |
|-------|-------|---------|
| Capital | 6 | Reservation until exit, position limit, duplicate-ISIN block, outcome-neutral buying power, cash reuse after close, single-close accounting |
| Offline isolation | 3 | Zero HTTP calls, 8-session rejection, missing plan rejection |
| ORB/T_ORB | 5 | No look-ahead in T_ORB, simultaneous confirmation allowed, volume gate, ATR gate, 0.10× ATR stop |
| Shadow service | 1 | Plan checked before service launch |
| End-to-end controls | 2 | 30-session run completes with `rc=0`; decoy CSV from wrong run-label is never read |

---

## Limitations and verdicts

| Component | Verdict | Note |
|-----------|---------|------|
| Implementation | ✓ Correct | 568 offline tests pass; 15 simulator/engine defects repaired across two audits |
| Capital accounting | ✓ Correct | Per-rule independent ledgers; no cross-contamination; advance-clock settlement |
| ORB specification | ✓ Restored | 0.10 × ATR stop; 1 M vol/day and 1% norm. ATR gates; strict T_ORB timestamp |
| Indicator parity | ✓ Parity maintained | Frozen V2 reference preserved |
| History (1-year review) | ✓ Reproduced | 324 T0 events, −11.16 bps net at 10 bps cost |
| Research economics | ✗ REJECTED | All eight strategies show negative net at 10 bps round-trip |
| Account feasibility | RESEARCH_ONLY | ₹50k simulator implemented; proxy fills only |
| Walk-forward | INSUFFICIENT_DATA | 1-year window yields 0 complete folds; ≥ 3 years required |
| Forward validation | INSUFFICIENT_DATA | No prospective sample yet; shadow mode not yet started |

> **No strategy clears the evidence threshold.** The software is complete and all results are
> preserved. Automatic execution remains disabled. A negative result is a valid, complete result.

### What remains blocked

The following items require data or infrastructure not yet available:

| Requirement | Blocker |
|-------------|---------|
| Walk-forward with ≥ 3 years history | 1-year window yields 0 complete folds |
| 200+ out-of-sample fills across 100+ dates | Insufficient entitled history |
| 4 independent validation blocks with positive majority | Same |
| 60 prospective read-only sessions | No live freeze has been executed yet |
| BSE label → 09:35 decision reconciliation for 8 April 2026 | Needs BSE-membership candles for that specific date |
| `data_sha` bound to actual data | Needs the full entitled dataset to hash |

---

## Safety

- **Live trading disabled**: `execution_scope: RESEARCH_ONLY` on all backtest outputs.
- **Research isolated**: `research_strategies.py` has no access to broker clients or paper book.
- **No strategy promotion**: `RESEARCH_ONLY` / `REJECTED` / `INSUFFICIENT_DATA` states; manual review required.
- **No fabrication**: losses are preserved; never suppressed or selectively hidden.
- **No cross-contamination**: per-rule independent ledgers; pooled account curve removed.
- Credentials are never logged, committed or exposed.

---

## Rollback

```bash
git checkout 45affb9 -- quantedge/titan_backtest.py
```

Previous result (archived 15:15 schedule, 75-bar sessions): 311 confirmations, 306 evaluable paths,
−9.63 bps net. See `TITAN_Strategy_Research_Kiro_Kit/evidence/` for the corrected 15:10 comparison
with 324 T0 events.

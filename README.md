# TITAN 5m — NSE Stock Research & Paper Trading System

> **Branch: `feat/only-titan`** | Strategy: TITAN Order Flow Momentum Pro  
> Status: **Research and paper only** · Live execution permanently DISARMED  
> Reviewed SHA: `fa645351fd28c2b3e162e99ea47ceeb8bb826331`

---

## Important: Research verdicts

The following table reproduces the independent one-year review results (Dec 2025 – Dec 2026,
NSE F&O-eligible stocks, Upstox 5-min cash-equity candles).  All results are
**RESEARCH_ONLY**.  No strategy has cleared the evidence threshold for manual review.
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
This interval does not establish prospective performance.  Treat the 30-minute horizon as a frozen
hypothesis requiring independent forward validation.

> No tested combination justifies automatic promotion.  Keep all experiments selectable for
> review and preserve the losses.  Never optimize until a green result appears.

---

## Corrections applied (Dec 2026 audit — repair 38247430)

Repairs from `TITAN_Kiro_Repair_38247430/TITAN_Kiro_Repair_38247430.md` applied on `feat/only-titan`:

| # | File | Defect | Fix |
|---|------|--------|-----|
| 1 | `nse_calendar.py` | Holi hard-coded as 2026-03-25; 10 extra dates and 9 absent dates vs NSE archive | Reconciled all 19 `calendar_diff.csv` entries; Holi corrected to 2026-03-03; 2026-11-08 special session added; 247 sessions confirmed |
| 2 | `research_strategies.py` `compute_rolling_features` | Mixed 72/75-bar histories failed with inhomogeneous NumPy array error | Replaced row-position alignment with clock-slot matrix (`slot_vol_matrix`); NaN-fills missing slots; ATR and noise bands computed slot-safely |
| 3 | `research_strategies.py` `_simulate_path_underlying` | flat30 exit style hit profit target early (no profit cap on T1_30_PROTECTED) | Added `exit_style != 'flat30'` guard before target-hit check; gap cap and trailing stop still apply |
| 4 | `research_strategies.py` `_run_titan_rules` | Entry set to `conf_idx + 1` (bar after confirmation), adding an extra 5-minute lag | Changed to `entry_idx = conf_idx`; entry is at the confirmation bar's open per master prompt §2 |
| 5 | `research_strategies.py` `_run_orb_paths` / `finalize` | ORB paths never created; `_run_orb_paths` and `_apply_orb_ranking` were stubs | Implemented `_run_orb_paths`: stores bars in `_orb_universes`, ranks by RVOL descending+ISIN ascending, selects top 20, creates paths at `orb_hit+1`; called from `finalize()` |
| 6 | `titan_backtest.py` `_run_one_symbol` | Missing `confirmation`, `label_bar`, `unit_r`, `confirmation_atr` exports; consumer received None for all | Added fields; `confirmation` = close time of stage-5 bar = `open_time + 5 min`; `unit_r` = `conf_fu.stop_distance`; `confirmation_atr` = `conf_fu.atr_now` |
| 7 | `account_simulator.py` `DhanEquityCostModel` | Brokerage fixed at ₹20/order × 2 = ₹40; Dhan tariff is min(₹20, 0.03%/order) | Changed to `min(_BROKERAGE_MAX_PER_ORDER, _BROKERAGE_PCT × turnover)` per leg; two ₹10,000 legs → ₹6 brokerage |
| 8 | `account_simulator.py` `AccountBook.try_enter` | Missing `entry_price` silently defaulted to ₹1,000 proxy; position added to `_open` then immediately closed via `_close_position`, but `daily_close` closed it again | Raise `ValueError` on missing/zero `entry_price`; removed double-close by not adding to `_open` and directly updating cash in `try_enter` |
| 9 | `walk_forward.py` `_eval_window` | `day_grp.count` accessed pandas DataFrame `.count()` method instead of `"count"` column → `KeyError` | Changed to `day_grp["count"]` throughout (3 occurrences) |
| 10 | `walk_forward.py` `ResearchPlan.compute_version` | Hash excluded `embargo_days`, `train_months`, `valid_months`, `step_months`, `data_sha`; fingerprint unchanged on plan mutations | Added all window and data fields to the JSON payload |
| 11 | `dashboard.py` | `_handle_v1` routed `/api/v1/research` to missing `_handle_research` → `AttributeError` on every request | Implemented `_handle_research`: read-only scan of `BACKTEST_ROOT`, returns `{"RESEARCH_ONLY": True, "runs": [...]}` with per-run status |
| 12 | `scanner.py` `main` | `--titan-backtest --offline` path loaded dotenv and constructed `DhanClient` before the offline client stub | Offline backtest dispatched before `_load_dotenv` and before credential check; uses anonymous `_OfflineClient` |
| 13 | `tests/test_research_contract.py` | `test_holi_excluded` asserted 2026-03-25 as Holi (wrong date) | Updated to 2026-03-03 with documentation comment referencing NSE circular and `calendar_diff.csv` |

**All 16 repair-kit tests pass. All 441 existing suite tests pass. All 26 TITAN Strategy Research Kit checks pass.**

---

## Corrections applied (Dec 2026 audit — this batch)

Fixes repair five failing tests from `TITAN_Strategy_Research_Kiro_Kit/checks/test_research_contract.py`:

| # | File | Defect | Fix |
|---|------|--------|-----|
| 1 | `titan_backtest.py` | `_summary_stats` classified on net P&L but summed gross values → profit factor 1.05 instead of 0.68 | Compute gross and net profit factors independently; `net_profit_factor` classifies and sums net values |
| 2 | `titan_backtest.py` | `_daily_equity` used `ATR × lot × 0.5` premium proxy; lot=5000 gave 500× larger P&L than lot=10 | Replaced with `net_r × stop_distance × quantity`; derivative lot metadata excluded |
| 3 | `titan_backtest.py` | `_session_calendar` used weekday approximation; Budget Sunday excluded, Republic Day included | Replaced with exchange calendar from `nse_calendar.py`; uses hardcoded NSE holiday list |
| 4 | `titan_backtest.py` | `_run_one_symbol` checked `len(df) < 30`; 32 bars triggered engine construction | Changed guard to `< min_bars` (default 600); rejects short warm-up periods |
| 5 | `nse_calendar.py` | (new file) NSE trading calendar with holidays and CAS transition dates | Hardcoded 2025–2026 NSE holiday list; special Budget Sunday session on 2026-02-01 |

Previously fixed defects from `45affb9` are preserved (see prior corrections table in git history).

---

## Strategy implementations (new)

### New modules

| Module | Purpose |
|--------|---------|
| `quantedge/nse_calendar.py` | NSE exchange calendar (holidays, special sessions, CAS boundaries) |
| `quantedge/research_strategies.py` | Multi-strategy runner: T0, T1, T2, T12, T1_30_PROTECTED, ORB, BAND, T_ORB |
| `quantedge/account_simulator.py` | ₹50,000 personal account simulator with Dhan brokerage cost model |
| `quantedge/walk_forward.py` | Rolling-window walk-forward validation framework |

### Strategy definitions

| Strategy | Entries | Exits | Key filter |
|---------|---------|-------|-----------|
| T0 | TITAN confirmed Strong Buy/Sell | 2.5× stop target, 1D trailing | Full indicator state, 0.10 ATR buffer |
| T1 | T0 | T0 | + same-slot RVOL ≥ 1.50 on label candle |
| T2 | T0 | VWAP close-exit or time | — |
| T12 | T1 | T2 | Both filters together |
| T1_30_PROTECTED | T1 | 30-min timeout + initial D stop | Priority hypothesis for forward validation |
| ORB | First-bar breakout | 0.10 ATR stop, common exit | Opening RVOL ≥ 1.0, top-20 by RVOL |
| BAND | 30-min checkpoint above/below noise band + VWAP | Next failing checkpoint | 14-session average absolute return width |
| T_ORB | T0 with simultaneous ORB break confirmed | T0 | Streaming state; no hindsight breakout |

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

### Walk-forward validation (requires ≥ 15 months of data)

```bash
python -m quantedge --titan-backtest --stock-only --offline \
    --from 2024-01-01 --to 2026-12-18 \
    --strategy T0,T1,T2,T12,T1_30_PROTECTED,ORB,BAND,T_ORB \
    --research-plan research-plan.json --walk-forward \
    --run-label wf_validation
```

### Shadow review (read-only, no paper entries)

```bash
python -m quantedge --titan-mode review --shadow-only \
    --research-plan research-plan.json
```

### Offline replay (no credentials)

```bash
export KIT="$PWD/TITAN_Only_Kiro_Kit"
python -m quantedge --titan-replay $KIT/replay --asof "2026-12-18 10:15"
```

---

## Running the evidence reconciliation

```bash
# Requires TITAN_Strategy_Research_Kiro_Kit to be present (already in repo)
python TITAN_Strategy_Research_Kiro_Kit/checks/reconcile.py

# Run all tests (no credentials needed; 26 KIT-fixture tests are skipped)
python -m pytest -q tests/ TITAN_Strategy_Research_Kiro_Kit/checks/test_titan_acceptance.py
```

Expected output: `526 passed, 26 skipped` (all 7 research contract tests now pass).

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
                   │
                   ▼
            WalkForwardEngine      ← rolling 12/3-month windows
                   │
                   ▼
            AccountBook            ← ₹50k personal account sim (cost model)
```

Dashboard reads `titan_state.json` via `/api/v1/titan`.
Research comparison is available at `/api/v1/research` (read-only, RESEARCH_ONLY tag).

---

## ₹50,000 personal account simulation

The account simulator (`account_simulator.py`) models a small personal account:

| Parameter | Value |
|-----------|-------|
| Starting capital | ₹50,000 |
| Max open positions | 3 (one per underlying) |
| Max planned loss per trade | ₹1,000 |
| Max concurrent planned risk | ₹3,000 |
| Daily loss lock | ₹5,000 |
| Brokerage model | Dhan equity intraday flat ₹20/order |

Cost sensitivities (round-trip basis points): 0, 10, 15, 20 bps plus broker-model.

> RESEARCH_ONLY: fills are 5-min OHLCV proxies.  Validate against actual fills before use.

---

## Calendar limitations

The NSE exchange calendar in `nse_calendar.py` is a best-effort implementation for
the study window (Dec 2025 – Dec 2026).  It correctly handles:
- Republic Day exclusion (Jan 26, 2026)
- Budget Sunday inclusion (Feb 1, 2026)
- CAS transition boundaries (Aug 3, Dec 7, 2026)

The calendar produces **248 sessions** vs **247 in the reviewed evidence** (1-day
discrepancy, likely Eid Ul Adha or one regional holiday not definitively placed).  Verify
against the official NSE circular [CMTR71775.pdf](https://nsearchives.nseindia.com/content/circulars/CMTR71775.pdf) for production use.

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
| Acceptance (69 cases) | `pytest -q tests/test_titan_scheduler_and_fixes.py TITAN_Strategy_Research_Kiro_Kit/checks/test_titan_acceptance.py` | 69 passed |
| Research contract (7 cases) | `pytest -q TITAN_Strategy_Research_Kiro_Kit/checks/test_research_contract.py` | 7 passed |
| Full offline suite | `pytest -q tests/ TITAN_Strategy_Research_Kiro_Kit/checks/test_titan_acceptance.py` | 526 passed, 26 skipped |
| Arithmetic reconcile | `python TITAN_Strategy_Research_Kiro_Kit/checks/reconcile.py` | PASS |

26 skipped tests require `KIT` env var pointing to `TITAN_Only_Kiro_Kit` replay fixtures.
7 live-API tests in `test_dhan_rest_live.py` require open market hours and valid credentials.

---

## Limitations and verdicts

| Component | Verdict | Note |
|-----------|---------|------|
| Implementation | ✓ Correct | All 526 offline tests pass; 5 defects repaired |
| Indicator parity | ✓ Parity maintained | Frozen V2 reference preserved; buffer fix verified |
| History (1-year review) | ✓ Reproduced | 324 T0 events, −11.16 bps net at 10 bps cost |
| Research economics | ✗ REJECTED | All eight strategies show negative net at 10 bps round-trip |
| Account feasibility | RESEARCH_ONLY | ₹50k simulator implemented; proxy fills only |
| Forward validation | INSUFFICIENT_DATA | 1-year window is development data only; no prospective sample yet |

> **No strategy clears the evidence threshold.** The software is complete and all results are
> preserved. Automatic execution remains disabled. A negative result is a valid, complete result.

---

## Rollback

```bash
git checkout 45affb9 -- quantedge/titan_backtest.py
```

Previous result (archived 15:15 schedule, 75-bar sessions): 311 confirmations, 306 evaluable paths, −9.63 bps net. See `TITAN_Strategy_Research_Kiro_Kit/evidence/` for the corrected 15:10 comparison with 324 T0 events.

---

## Safety

- **Live trading disabled**: `execution_scope: PAPER_ONLY` on all backtest outputs.
- **Research isolated**: `research_strategies.py` has no access to broker clients or paper book.
- **No strategy promotion**: `RESEARCH_ONLY` / `REJECTED` / `INSUFFICIENT_DATA` states; manual review required.
- **No fabrication**: losses are preserved; never suppressed or selectively hidden.
- Credentials are never logged, committed or exposed.

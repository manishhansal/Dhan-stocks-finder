# TITAN • Repair the simulator before the next strategy decision

**Kiro task for [feat/only-titan](https://github.com/manishhansal/Dhan-stocks-finder/tree/feat/only-titan)**  
Reviewed [43639126](https://github.com/manishhansal/Dhan-stocks-finder/commit/43639126d8dcbabd3feeaac6aff81ac51673dc14) on 21 December 2026.

Stay on the existing branch. Check the actual HEAD and preserve unrelated work. If it has moved, recheck every observation against that revision. Implement and verify all unblocked repairs below. Keep this a small personal application. Use the existing engines. Freeze the strategy definitions and thresholds. Evaluate five-minute NSE cash equities that were F&O eligible on the date. Keep paper orders, broker orders, options, deployment, background jobs and pushes disabled. Use mocks or entitled local historical data only. Do not expose secrets or commit archives, generated ledgers or this whole kit.

## Reproduce before editing

Extract the ZIP outside the repo, set PACK to its absolute extracted directory, activate the project environment and run from the repository root.

```bash
export KIT="$PWD/TITAN_Only_Kiro_Kit"
python -m pytest -q "$PACK/test_titan_readiness.py" --tb=short
python -m pytest -q TITAN_Kiro_Repair_38247430/test_titan_research_flow.py --tb=short
python -m pytest -q tests/ TITAN_Strategy_Research_Kiro_Kit/checks/ TITAN_Kiro_Repair_38247430/ --tb=short
```

The 16 earlier repair checks passed. Preserve the calendar fix, signal handoff, fee cap, single close accounting and functioning empty research API. **The 15 new checks produced 12 failures and 3 passing controls.** See the included observed_checks.csv for each outcome. The shadow check uses a mocked broker and service. Preserve the intent of every assertion if a public API changes. Add permanent tests in the existing test tree and avoid duplicated test collection. Report skipped tests by reason.

## 1. Fix time and capital first

In [account_simulator.py](https://github.com/manishhansal/Dhan-stocks-finder/blob/43639126d8dcbabd3feeaac6aff81ac51673dc14/quantedge/account_simulator.py#L375-L430), try_enter settles each path immediately. Four synthetic ₹100 entries at 09:35, all due to close at 11:50, received 499, 498, 497 and 496 shares. That commits ₹1,99,000 on ₹50,000. Even with smaller orders four positions and overlapping orders on one underlying were accepted. Changing only an 11:50 outcome changed a 09:40 order from 494 to 503 shares.

- Replay timestamped events in IST. Separate decision inputs from later exits. Order same-time events by what was actually known. Process settled exits before reusing released cash. Never use a candle's eventual close, volume, high or low to decide if an order could fill at its open.
- Reserve entry notional, estimated costs and planned stop risk until the exit. Reconcile realized P&L exactly once. Include executed fees and adverse gap fills. Preserve ₹50,000 starting cash per alternative, whole shares, no leverage, one position per underlying, maximum three positions, ₹1,000 planned risk per trade, ₹3,000 open risk and the ₹5,000 daily lock. Log any gap breach. Enforce locks on new orders and preserve protective exits.
- In [research_strategies.py](https://github.com/manishhansal/Dhan-stocks-finder/blob/43639126d8dcbabd3feeaac6aff81ac51673dc14/quantedge/research_strategies.py#L1181-L1217) replace the pooled book with a separate ledger per rule. Never add alternative trades into one account curve. Hold the input and ranking fixed and prove identical T0 fills, skips and daily cash when run alone, with the candidate, or shuffled among all rules. Rank same-time picks using only known scores, relative volume and stable ID.
- Remove invented stop distances, missing-price omissions and swallowed exceptions. Emit explicit skip or error reasons. Every candidate must reconcile to its own ledger. Include BAND or mark it ineligible with a recorded reason. Keep the raw signal event study separate from executable account returns. Save daily cash, reserved risk, trade IDs, costs and no-trade sessions. Prove restart and duplicate safety.

## 2. Require valid inputs and a real frozen plan

- [scanner.py](https://github.com/manishhansal/Dhan-stocks-finder/blob/43639126d8dcbabd3feeaac6aff81ac51673dc14/quantedge/scanner.py#L466-L502) returns early in offline mode. A cold run attempted both the NSE lot file and Dhan instrument master. With the symbol lookup stubbed, a missing research plan and zero paths still returned success. The 218-symbol kit spans 8–18 December 2026 with 600 bars per stock. It is suitable for replay checks only.
- Use a common research dispatcher for online and offline. Offline must read only local bars, calendar, dated membership and instrument maps. Check declared and observed coverage per eligible stock and session. Track missing bars, warm-up, invalid sessions, duplicates, stale data and corporate actions. Use at least 600 prior bars where required. Never use one end-date universe for earlier dates. Refuse missing plans, hash mismatches or materially incomplete annual coverage with a clear reason and nonzero exit. A complete zero-signal run must be distinguishable from a failed feed.
- Bind the frozen plan to the actual data, universe, calendar, code, costs and time cuts. The tracked plan recomputes its version but data_sha is blank. Create a versioned plan before evaluating unseen data. Use the precise run directory returned by the runner. Never select the last CSV by filename. Implement --walk-forward in offline mode. Add positive end-to-end controls proving valid inputs can finish and a decoy CSV is ignored.

## 3. Eliminate future information and rule drift

- T_ORB approved a 09:35 entry using the close of the 09:35–09:40 bar. Compare the opening-range breakout's **close timestamp** to the TITAN decision timestamp. Retain the valid simultaneous 09:35 confirmation. Mutate all future bars and require earlier decisions to remain unchanged.
- Restore the original ORB specification. At 09:20 freeze eligible names before ranking. Require 14 earlier full sessions, mean daily volume at least 1 million shares, mean true range divided by today's open above 1%, opening relative volume at least 1 and a directional first candle. Freeze top 20 by relative volume with stable equity-ID ties. Use the next open after a confirmed break. The hard stop is 0.10 times prior daily ATR with the prescribed time exit. A prior ATR of ₹2 implies ₹0.20 risk. The current run used ₹2 and target logic. No optimization.
- Verify raw break, first qualified T+1/T+2 close, exact next open, protective stop and 30-minute exit on both sides. Keep missing confirmation records out of eligible paths while counting them explicitly. Prove 09:20 BSE label → 09:35 decision on 8 April 2026 when equivalent history is present. A one-symbol diagnostic with cached Upstox candles and fixed BSE membership over 19 December 2025 through 18 December 2026 produced six T0 and five protected paths. The older study contains four and three for BSE. This is a reconciliation lead because eligibility and warm-up may differ. Review differences by stock, date, eligibility and bar timestamp.

## 4. Make the next decision reproducible

1. Run T0 and T1_30_PROTECTED on the same frozen input first, then verify invariance with the full comparison. Use the earlier reviewed dates only for development. The saved horizon_paths.csv from the earlier study on revision fa645351 contains 188 protected paths over 122 active dates. The recheck found +9.34 bps gross per path, −0.66 at 10 bps assumed round-trip cost, −5.66 at 15 and −2.28 with a one-bar delay at 10. This earlier Upstox sample uses a membership proxy. Its net result does not establish profitability for the new account.
2. Use rolling 12-month development and three-month validation periods, a three-month step, five trading-session embargo and leakage checks. One year yields zero complete folds. Target three or more years of entitled history. When insufficient, produce INSUFFICIENT_DATA with the exact gaps. Never fabricate more dates. Compare matched daily account returns with T0 and idle cash. Include zero days and assess turnover, drawdown, cost stress, delay, adverse gaps and date-clustered uncertainty. Replace heuristic p-values with valid tests and account for all trials.
3. Wire --shadow-only to the validated plan and actual candidate, fail safely on missing plans and prove no order or paper-ledger calls. Store timestamped accepted and rejected signals before outcomes in a separate append-only research log. Test restart deduplication and verify API and dashboard against the same run IDs, counts and dates including partial and failed runs. Do not start a live process.
4. Preserve the earlier review thresholds. Seek at least 200 out-of-sample fills across 100 active dates, four independent validation blocks with a positive majority, improvement over T0, positive net returns and adjusted lower confidence bounds, net profit factor above 1 and positive expectancy under another 5 bps of costs. Seek at least 60 prospective read-only sessions after a valid freeze. These are project criteria for human review. Stock results cannot establish option profitability or authorize automatic activation.

Finish each unblocked repair and rerun the tests. Update existing documentation with working commands. Return a concise summary with HEAD, changed files, before/after test counts, coverage, protection against future leakage, reconciled per-rule results, unresolved blockers and one decision. Choose REPAIR_REQUIRED, INSUFFICIENT_DATA, REJECTED or READY_FOR_READ_ONLY_SHADOW. Stop strategy changes after the predeclared test even if performance is negative. Keep all trading disabled.

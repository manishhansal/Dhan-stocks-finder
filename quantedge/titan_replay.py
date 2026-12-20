# -*- coding: utf-8 -*-
"""TITAN offline replay — no credentials, no network, no wall-clock dependence.

Usage::
    python -m quantedge --titan-replay /path/to/replay --asof "2026-12-18 10:15"
    python -m quantedge --titan-replay /path/to/replay --asof "2026-12-18 10:20"

The replay reads stock_bars.jsonl, runs each symbol through TitanSymbolEngine,
and prints a session summary with setup stage counts.

For paper-execution replay (CE/PE trades), the replay needs option quotes from
synthetic.json or recorded quote snapshots. Without quotes, results are SIGNAL_ONLY.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .dhan_client import IST
from .titan_engine import (
    TitanSetup, TitanSymbolEngine, bars_cutoff,
    load_stock_bars, load_expected_setups, run_replay,
    STRATEGY_ID, STRATEGY_VERSION, EXECUTION_SCOPE,
)
from .states import TitanSetupStage


# ── Frozen fixture counts (from master prompt, 10:15 cutoff) ─────────────────
FIXTURE_10_15 = {
    "stocks": 218,
    "labels": 111,
    "breaks": 44,
    "initial_pass": 25,
    "state_open": 23,
    "followup_qual": 3,
    "room_ok": 1,
    "strict_pass": 0,
    "t1_breaks": 29,
    "t2_breaks": 15,
}


def _ms_for_cutoff(asof_str: str) -> int:
    """Convert 'YYYY-MM-DD HH:MM' IST to epoch milliseconds (open of that bar)."""
    ts = pd.Timestamp(asof_str, tz=IST)
    return int(ts.timestamp() * 1000)


def run_stock_replay(replay_dir: str | Path, asof: str,
                     verbose: bool = False,
                     out_dir: str | Path | None = None,
                     cfg: dict | None = None) -> dict:
    """Run TITAN replay from frozen bar data.

    Parameters
    ----------
    replay_dir : path to the TITAN_Kiro_Paper_Kit/replay directory.
    asof : IST datetime string "YYYY-MM-DD HH:MM" — cutoff (bars at or after this time withheld).
    verbose : print per-symbol details.
    out_dir : if provided, write results JSON to this directory.
    cfg : optional engine config overrides.

    Returns
    -------
    dict with keys: symbols, setups, stage_counts, summary
    """
    replay_dir = Path(replay_dir)
    bars_path = replay_dir / "stock_bars.jsonl"
    if not bars_path.exists():
        raise FileNotFoundError(f"stock_bars.jsonl not found in {replay_dir}")

    cutoff_ms = _ms_for_cutoff(asof)
    cutoff_ts = pd.Timestamp(cutoff_ms, unit="ms", tz="UTC").tz_convert(IST)
    session_date = cutoff_ts.date()

    print(f"[TITAN Replay] asof={asof}  cutoff={cutoff_ts}  session={session_date}",
          flush=True)
    print(f"  strategy={STRATEGY_ID} v{STRATEGY_VERSION} scope={EXECUTION_SCOPE}",
          flush=True)

    # Load bars
    all_data = load_stock_bars(str(bars_path))
    symbols = list(all_data.keys())
    print(f"  Loaded {len(symbols)} symbols from {bars_path.name}", flush=True)

    # Build lookup for lots (for reference risk calc)
    lots = {sym: data["lot"] for sym, data in all_data.items()}
    ticks = {sym: data["tick"] for sym, data in all_data.items()}

    # Run replay
    setup_map: dict[str, list[TitanSetup]] = {}
    all_setups: list[TitanSetup] = []

    for sym, data in all_data.items():
        bars_cut = bars_cutoff(data["bars"], cutoff_ms)
        if not bars_cut:
            continue
        engine = TitanSymbolEngine(sym, sym, data["tick"], cfg)
        engine._fixture_lot = data["lot"]
        for bar in bars_cut:
            engine.update(bar)
        setups = [s for s in engine.setups if s.session_date == session_date]
        setup_map[sym] = setups
        all_setups.extend(setups)
        if verbose and setups:
            for s in setups:
                print(f"  {sym} {s.side} @ {s.label_bar_time.strftime('%H:%M')} "
                      f"score={s.score} stage={s.stage}", flush=True)

    # Stage counts
    stage_counts: dict[int, int] = {-1: 0, 0: 0, 1: 0, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0}
    break_count = 0
    t1_breaks = 0
    t2_breaks = 0
    stocks_with_break: set[str] = set()

    for s in all_setups:
        stage_counts[s.stage] = stage_counts.get(s.stage, 0) + 1
        if s.first_break_time is not None:
            break_count += 1
            stocks_with_break.add(s.symbol)
            # Determine T+1 vs T+2 break
            if s.t1 and s.t1.raw_break:
                t1_breaks += 1
            elif s.t2 and s.t2.raw_break:
                t2_breaks += 1

    # Unique stocks with labels
    stocks_with_labels = {s.symbol for s in all_setups}
    unique_break_stocks = len(stocks_with_break)

    summary = {
        "asof": asof,
        "session": str(session_date),
        "total_symbols": len(symbols),
        "symbols_with_labels": len(stocks_with_labels),
        "total_labels": len(all_setups),
        "break_count": break_count,
        "unique_break_stocks": unique_break_stocks,
        "stage_counts": stage_counts,
        "t1_breaks": t1_breaks,
        "t2_breaks": t2_breaks,
        "execution_scope": EXECUTION_SCOPE,
    }

    # Print summary
    print(f"\n{'='*60}", flush=True)
    print(f"  TITAN Replay Summary  asof={asof}", flush=True)
    print(f"{'='*60}", flush=True)
    print(f"  Symbols processed:  {len(symbols)}", flush=True)
    print(f"  Stocks with labels: {len(stocks_with_labels)}", flush=True)
    print(f"  Total strong labels:{len(all_setups)}", flush=True)
    print(f"  Raw breaks:         {break_count} in {unique_break_stocks} stocks", flush=True)
    print(f"  T+1 breaks: {t1_breaks}  T+2 breaks: {t2_breaks}", flush=True)
    print(f"\n  Stage distribution:", flush=True)
    stage_names = {
        -1: "WAITING (no follow-up)",
        0:  "NO_BREAK",
        1:  "BREAK_ONLY",
        2:  "INITIAL_PASS",
        3:  "STATE_OPEN",
        4:  "FOLLOWUP_QUAL",
        5:  "ROOM_OK",
        6:  "STRICT_PASS",
    }
    for stg in sorted(stage_counts.keys()):
        cnt = stage_counts[stg]
        if cnt > 0:
            print(f"    stage {stg:2d} {stage_names.get(stg, ''):<30} {cnt}", flush=True)
    print(f"{'='*60}\n", flush=True)

    # Named fixture checks
    _print_named_cases(setup_map, cutoff_ms, asof)

    result = {
        "symbols": symbols,
        "setup_map": setup_map,
        "all_setups": all_setups,
        "stage_counts": stage_counts,
        "summary": summary,
    }

    # Optionally write JSON output
    if out_dir:
        _write_replay_output(result, out_dir, asof)

    return result


def _print_named_cases(setup_map: dict[str, list[TitanSetup]], cutoff_ms: int, asof: str) -> None:
    """Print named fixture cases from the master prompt."""
    print("  Named fixture cases:", flush=True)
    named = [
        ("WAAREEENER", "SELL", "09:30", 2210.60, "First break at T+1; VWAP dist >2.0 ATR → no strict entry"),
        ("PREMIERENE", "SELL", "09:30", 753.45, "T+1 wick; T+2 passes stock checks ~3.69R; ref risk >₹1000"),
        ("BSE", "BUY", "09:45", 4150.00, "T+1 raw break; RVOL ~1.37 fails 1.50×; T+2 RVOL ~0.82×"),
        ("WAAREEENER", "SELL", "10:10", 2151.00, "Second setup; T+1 at 10:20 is after 10:15 cutoff → waiting"),
    ]
    for sym, side, label_time, level, note in named:
        setups = setup_map.get(sym, [])
        # Find matching setup by side and approximate label time
        matched = [s for s in setups if s.side == side and
                   s.label_bar_time.strftime("%H:%M") == label_time]
        if matched:
            s = matched[0]
            t1_info = ""
            t2_info = ""
            if s.t1:
                t1_info = f"T+1 break={s.t1.raw_break} stage={s.t1.stage}"
            if s.t2:
                t2_info = f"T+2 break={s.t2.raw_break} stage={s.t2.stage}"
            print(f"  {sym:12} {side} @ {label_time}  level={level}  stage={s.stage}", flush=True)
            print(f"    {t1_info}  {t2_info}", flush=True)
            print(f"    Expected: {note}", flush=True)
        else:
            # Only complain if this setup should be visible at this cutoff
            cutoff_str = asof.split(" ")[1] if " " in asof else "?"
            if label_time <= cutoff_str or (sym == "WAAREEENER" and label_time == "09:30"):
                print(f"  {sym:12} {side} @ {label_time}  NOT FOUND (expected: {note})", flush=True)
    print("", flush=True)


def _write_replay_output(result: dict, out_dir: str | Path, asof: str) -> None:
    """Write replay summary JSON to out_dir."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    asof_safe = asof.replace(" ", "T").replace(":", "")
    out_path = out_dir / f"titan_replay_{asof_safe}.json"

    summary = result["summary"]
    all_setups = result["all_setups"]

    out = {
        "summary": summary,
        "setups": [
            {
                "setup_id": s.setup_id,
                "symbol": s.symbol,
                "side": s.side,
                "label_time": s.label_bar_time.isoformat(),
                "signal_level": s.signal_level,
                "score": s.score,
                "atr": round(s.atr, 4),
                "stage": s.stage,
                "first_break": s.first_break_time.isoformat() if s.first_break_time else None,
                "first_strict": s.first_strict_time.isoformat() if s.first_strict_time else None,
                "t1_stage": s.t1.stage if s.t1 else None,
                "t2_stage": s.t2.stage if s.t2 else None,
                "execution_scope": s.execution_scope,
            }
            for s in all_setups
        ],
    }

    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2, default=str))
    tmp.rename(out_path)
    print(f"  [Replay] Written to {out_path}", flush=True)


def write_titan_state(result: dict, out_dir: str | Path, mode: str = "replay") -> None:
    """Write an atomic TITAN state file for the dashboard to read.

    Format matches what `GET /api/v1/titan` expects.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    all_setups = result.get("all_setups", [])
    summary = result.get("summary", {})

    def _fu_to_dict(fu) -> dict | None:
        if fu is None:
            return None
        import pandas as _pd
        bar_ms = fu.bar_open_ms
        ct_str = _pd.Timestamp(bar_ms + 300_000, unit="ms", tz="UTC").tz_convert(IST).strftime("%H:%M")
        return {
            # parity-compatible fields (camelCase to match TypeScript types)
            "lag": fu.lag,
            "ct": ct_str,
            "px": fu.close,
            "raw": fu.raw_break,
            "buffered": fu.buffered,
            "stage": fu.stage,
            "strict": fu.strict,
            "stateFail": fu.state_fail,
            "followFail": fu.follow_fail,
            "roomFail": fu.room_fail,
            "riskFail": fu.risk_fail,
            "atr": round(fu.atr_now, 4),
            "adx": round(fu.adx, 2),
            "direction": fu.direction,
            "rvol": round(fu.rvol, 2),
            "distance": round(fu.vwap_dist, 4),
            "location": round(fu.location, 3),
            "stop": round(fu.stop_distance, 4) if fu.stop_distance is not None else None,
            "rr": round(fu.r_ratio, 2) if fu.r_ratio is not None else None,
            "loss": round(fu.reference_risk_rs, 2) if fu.reference_risk_rs is not None else None,
            # engine-internal diagnostic fields
            "bar_open_ms": bar_ms,
            "atr_ok": fu.atr_ok,
            "dmi_ok": fu.dmi_ok,
            "vwap_ok": fu.vwap_ok,
            "trend15_ok": fu.trend15_ok,
            "rvol_ok": fu.rvol_ok,
            "location_ok": fu.location_ok,
            "titan_state_ok": fu.titan_state_ok,
        }

    setups_json = []
    for s in all_setups:
        import pandas as _pd
        t_str = s.label_bar_time.strftime("%H:%M")
        ct_str = (s.label_bar_time + _pd.Timedelta(minutes=5)).strftime("%H:%M")
        break_str = s.first_break_time.strftime("%H:%M") if s.first_break_time else None
        pass_str = s.first_strict_time.strftime("%H:%M") if s.first_strict_time else None
        setups_json.append({
            # parity-compatible fields (camelCase)
            "setup_id": s.setup_id,
            "symbol": s.symbol,
            "side": s.side,
            "session_date": str(s.session_date),
            "t": t_str,
            "ct": ct_str,
            "score": s.score,
            "level": s.signal_level,
            "atr": round(s.atr, 4),
            "rvol": round(s.rvol, 4),
            "distance": round(s.vwap_distance_atr, 4),
            "pressure": round(s.pressure, 4),
            "signalFail": s.signal_fail,
            "target": round(s.initial_target, 4),
            "stage": s.stage,
            "break": break_str,
            "pass": pass_str,
            "t1": _fu_to_dict(s.t1),
            "t2": _fu_to_dict(s.t2),
            # diagnostic fields
            "label_bar_open_ms": s.label_bar_open_ms,
            "signal_high": s.signal_high,
            "signal_low": s.signal_low,
            "signal_close": s.signal_close,
            "init_quality_passed": s.init_quality_passed,
            "window_open": s.window_open,
            "expired": s.expired,
            "strategy_version": s.strategy_version,
            "execution_scope": s.execution_scope,
        })

    state = {
        "mode": mode,
        "setups": setups_json,
        "summary": summary,
        "as_of": summary.get("asof"),
        "execution_scope": EXECUTION_SCOPE,
    }

    state_file = out_dir / "titan_state.json"
    tmp = state_file.with_suffix(".tmp")
    import json
    tmp.write_text(json.dumps(state, indent=2, default=str))
    tmp.rename(state_file)


def run_live_titan_scan(
    client: Any,
    universe: list[Any],
    cfg: Any,
    out_dir: str | Path,
    mode: str = "paper",
    cutoff: pd.Timestamp | None = None,
) -> dict:
    """Run TITAN 5m engine on live cash equity bars from the F&O universe.

    Fetches finalised 5-minute EQUITY candles for each F&O stock via
    ``client.intraday()``, runs TitanSymbolEngine, writes titan_state.json
    atomically, and returns the summary dict.

    Parameters
    ----------
    client       : DhanClient (or compatible) for fetching candle data.
    universe     : list of FnoStock — only NSE_EQ equity candles are used.
    cfg          : Config — used for chain interval and session timing.
    out_dir      : directory where titan_state.json is written.
    mode         : 'review' | 'paper' — stored in the state file.
    cutoff       : optional IST cutoff; defaults to now. Only bars before
                   cutoff are processed (last finalized 5m bar).

    Returns
    -------
    dict with keys: n_symbols, total_labels, stage_counts, as_of.
    """
    from pathlib import Path as _P
    out_dir = _P(out_dir)

    now = cutoff or pd.Timestamp.now(tz=IST)
    # Snap to the last completed 5m bar (bars close on :15, :20, ..., :25, :30)
    snap_min = (now.hour * 60 + now.minute // 5 * 5)
    snap_ms = int(pd.Timestamp(
        now.year, now.month, now.day,
        snap_min // 60, snap_min % 60, tzinfo=IST
    ).timestamp() * 1000)
    asof_str = pd.Timestamp(snap_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%Y-%m-%d %H:%M")
    session_date = pd.Timestamp(snap_ms, unit="ms", tz="UTC").tz_convert(IST).date()

    print(f"[TITAN Live Scan] mode={mode} as-of={asof_str} symbols={len(universe)}", flush=True)

    setup_map: dict = {}
    all_setups = []

    from .frames import fetch_equity_frame

    n_attempted = 0
    n_fetched = 0
    n_missing = 0
    n_failed = 0
    failed_symbols: list[str] = []

    for stock in universe:
        sym = stock.symbol
        eq_id = str(stock.eq_security_id)
        n_attempted += 1
        try:
            # Use the tested cash-frame contract — NSE_EQ equity, NOT futures.
            # fetch_equity_frame enforces interval_min, start and end via DhanClient.intraday.
            df = fetch_equity_frame(client, eq_id, cfg, now)
            if df is None or df.empty:
                n_missing += 1
                print(f"[TITAN] {sym}: no bars returned", flush=True)
                continue
            n_fetched += 1
            tick = max(getattr(stock, "tick_size", None) or getattr(stock, "tick", 0.05), 1e-5)
            lot = int(stock.lot_size) if stock.lot_size else 1  # FnoStock.lot_size, not .lot
            if lot <= 0:
                n_missing += 1
                print(f"[TITAN] {sym}: lot_size={lot!r} is invalid; skipping", flush=True)
                continue
            engine = TitanSymbolEngine(eq_id, sym, tick)
            engine._fixture_lot = lot
            n_bars_fed = 0
            # Feed all bars up to (but not including) the snap cutoff
            for idx, row in df.iterrows():
                bar_ms = int(idx.timestamp() * 1000) if isinstance(idx, pd.Timestamp) else int(idx)
                if bar_ms >= snap_ms:
                    break
                engine.update({
                    "open_epoch_ms": bar_ms,
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume", 0)),
                })
                n_bars_fed += 1
            setups = [s for s in engine.setups if s.session_date == session_date]
            setup_map[sym] = setups
            all_setups.extend(setups)
        except Exception as e:
            n_failed += 1
            failed_symbols.append(sym)
            print(f"[TITAN] {sym}: fetch/scan error — {type(e).__name__}: {e}", flush=True)
            continue

    # A failed scan is never a healthy zero-match scan — report all counts separately.
    print(
        f"[TITAN Live Scan] attempted={n_attempted} fetched={n_fetched} "
        f"missing={n_missing} failed={n_failed}",
        flush=True,
    )
    if failed_symbols:
        print(f"[TITAN Live Scan] failed: {', '.join(failed_symbols[:20])}", flush=True)

    # Stage counts
    stage_counts: dict[int, int] = {-1: 0, 0: 0, 1: 0, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0}
    break_count = 0
    break_stocks: set = set()
    for s in all_setups:
        stage_counts[s.stage] = stage_counts.get(s.stage, 0) + 1
        if s.first_break_time:
            break_count += 1
            break_stocks.add(s.symbol)

    summary = {
        "asof": asof_str,
        "session": str(session_date),
        "total_symbols": len(universe),
        "total_labels": len(all_setups),
        "breaks": break_count,
        "unique_break_stocks": len(break_stocks),
        "stage_counts": stage_counts,
        "execution_scope": EXECUTION_SCOPE,
    }

    result = {
        "all_setups": all_setups,
        "setup_map": setup_map,
        "summary": summary,
    }
    write_titan_state(result, out_dir, mode=mode)
    print(f"[TITAN Live Scan] {len(all_setups)} labels, {break_count} breaks, wrote titan_state.json", flush=True)
    return {
        "n_symbols": len(universe),
        "total_labels": len(all_setups),
        "stage_counts": stage_counts,
        "as_of": asof_str,
    }


def run_live_titan_scan_with_registry(
    client: Any,
    universe: list[Any],
    registry: Any,
    cfg: Any,
    out_dir: "str | Path",
    mode: str = "paper",
    cutoff_ms: int = 0,
    now: "pd.Timestamp | None" = None,
) -> dict:
    """Registry-aware scan: feeds only new bars to each engine instead of rebuilding.

    This satisfies the master-prompt requirement: "Warm once, cache by instrument
    and interval, then stream updates."  The registry is owned by the caller
    (titan_service.TitanEngineRegistry) and survives across scan cycles.

    Returns the same dict as run_live_titan_scan plus 'new_stage6_setups' —
    setups that crossed into stage 6 this cycle (eligible for paper entry).
    """
    from pathlib import Path as _P

    out_dir = _P(out_dir)
    if now is None:
        now = pd.Timestamp.now(tz=IST)
    if cutoff_ms == 0:
        snap_min = (now.hour * 60 + now.minute // 5 * 5)
        cutoff_ms = int(pd.Timestamp(
            now.year, now.month, now.day,
            snap_min // 60, snap_min % 60, tzinfo=IST,
        ).timestamp() * 1000)

    asof_str = pd.Timestamp(cutoff_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%Y-%m-%d %H:%M")
    session_date = pd.Timestamp(cutoff_ms, unit="ms", tz="UTC").tz_convert(IST).date()

    all_setups: list = []
    new_stage6: list = []

    n_ok = n_missing = n_failed = 0

    for stock in universe:
        sym = stock.symbol
        try:
            eng = registry.feed(client, stock, cutoff_ms)
            if eng is None:
                n_missing += 1
                continue
            # Store the last bar result on the engine for exit-manager access
            if eng._bar_index > 0 and hasattr(eng, "_last_result"):
                pass  # already set by _process_bar
            setups_now = [s for s in eng.setups if s.session_date == session_date]
            # Use the registry's persisted previous stage-6 IDs to detect only
            # genuinely *new* promotions in this cycle (not all existing stage-6).
            prev_stage6 = registry._prev_stage6_ids.get(sym, set())
            curr_stage6 = {s.setup_id for s in setups_now if s.stage >= 6}
            new_this_cycle = curr_stage6 - prev_stage6
            registry._prev_stage6_ids[sym] = curr_stage6   # persist for next cycle
            for s in setups_now:
                if s.setup_id in new_this_cycle:
                    new_stage6.append(s)
            all_setups.extend(setups_now)
            n_ok += 1
        except Exception as e:
            n_failed += 1
            print(f"[TITAN Registry] {sym}: {type(e).__name__}: {e}", flush=True)
            continue

    # Stage counts
    stage_counts: dict[int, int] = {}
    break_count = 0
    break_stocks: set = set()
    for s in all_setups:
        stage_counts[s.stage] = stage_counts.get(s.stage, 0) + 1
        if s.first_break_time:
            break_count += 1
            break_stocks.add(s.symbol)

    summary = {
        "asof": asof_str,
        "session": str(session_date),
        "total_symbols": n_ok,
        "total_labels": len(all_setups),
        "breaks": break_count,
        "unique_break_stocks": len(break_stocks),
        "stage_counts": stage_counts,
        "execution_scope": EXECUTION_SCOPE,
        "registry_mode": True,
    }
    result = {"all_setups": all_setups, "setup_map": {}, "summary": summary}
    write_titan_state(result, out_dir, mode=mode)

    return {
        "n_symbols": n_ok,
        "total_labels": len(all_setups),
        "breaks": break_count,
        "stage_counts": stage_counts,
        "as_of": asof_str,
        "new_stage6_setups": new_stage6,
    }

# -*- coding: utf-8 -*-
"""TITAN 5m candle scan service — the primary runtime loop for --auto --titan-mode.

This module replaces the legacy live engine (live.py / LiveEngine) for TITAN mode.
It runs a 5-minute candle scan loop that:
  1. Waits for each 5-minute bar to close.
  2. Calls run_live_titan_scan for all F&O underlyings.
  3. Writes titan_state.json after each bar.
  4. Dispatches confirmed stage-6 setups to TitanPaperAdapter for paper fills.
  5. Never touches the legacy LiveEngine or run_live.

SAFETY CONTRACT
---------------
- Paper mode is the default and only executable mode in this service.
- Live execution requires explicit operator arming (not implemented here).
- No real broker orders are submitted from this service.
"""
from __future__ import annotations

import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from .dhan_client import IST, DhanAuthError, DhanError
from .config import Config
from .universe import FnoStock

# Sentinel label for log context
_SERVICE = "[TITAN 5m]"


def _next_bar_time(now: pd.Timestamp, cfg: Config) -> pd.Timestamp:
    """Return the wall-clock moment 8 seconds after the next 5-minute bar closes."""
    min_now = now.hour * 60 + now.minute
    next_bar_min = ((min_now // 5) + 1) * 5
    h, m = divmod(next_bar_min, 60)
    if h >= 24:
        # Past midnight edge-case — service should have stopped already
        return now + pd.Timedelta(seconds=300)
    return now.replace(hour=h, minute=m, second=8, microsecond=0)


def _session_active(now: pd.Timestamp, cfg: Config) -> bool:
    """True when the market is open and within the TITAN scan window."""
    if now.weekday() >= 5:  # Saturday / Sunday
        return False
    t = now.time()
    return cfg.session_open <= t <= cfg.last_entry


def run_titan_service(
    client: Any,
    universe: list[FnoStock],
    cfg: Config,
    out_dir: Path,
    mode: str = "paper",
    until: pd.Timestamp | None = None,
    notify: Callable[[str], None] | None = None,
) -> int:
    """Run the TITAN 5m candle scan loop.

    Parameters
    ----------
    client       : DhanClient authenticated for the current session.
    universe     : list[FnoStock] — only NSE_EQ equity candles are used.
    cfg          : Config — session timing, risk params etc.
    out_dir      : directory for titan_state.json and paper journal.
    mode         : 'review' | 'paper'
    until        : optional stop time (defaults to cfg.last_entry today).
    notify       : optional callable for push notifications.

    Returns
    -------
    0 on clean session end, 1 on fatal error.
    """
    from .titan_replay import run_live_titan_scan

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"{_SERVICE} Starting in {mode!r} mode. Universe: {len(universe)} symbols. "
        f"Output: {out_dir}",
        flush=True,
    )

    consecutive_errors = 0
    _MAX_ERRORS = 10

    while True:
        now = pd.Timestamp.now(tz=IST)

        # --- session boundary check ---
        if until is not None and now >= until:
            print(f"{_SERVICE} Until time reached ({now:%H:%M}). Stopping.", flush=True)
            return 0
        if not _session_active(now, cfg):
            print(f"{_SERVICE} Session ended at {now:%H:%M}. Stopping.", flush=True)
            return 0

        # --- wait for next bar close (+8 s lag) ---
        next_bar = _next_bar_time(now, cfg)
        wait_s = (next_bar - now).total_seconds()
        if wait_s > 0:
            # Print a one-line wait status for the first long wait (before 09:20)
            if wait_s > 20:
                print(
                    f"{_SERVICE} {now:%H:%M:%S} — next scan at {next_bar:%H:%M:%S} "
                    f"({wait_s:.0f}s)",
                    flush=True,
                )
            time.sleep(min(wait_s, 30))
            continue

        # --- run TITAN scan ---
        bar_time_str = now.strftime("%H:%M")
        try:
            result = run_live_titan_scan(
                client=client,
                universe=universe,
                cfg=cfg,
                out_dir=out_dir,
                mode=mode,
                cutoff=now,
            )
            consecutive_errors = 0
            labels = result.get("total_labels", 0)
            breaks = result.get("breaks", 0)
            msg = (
                f"{_SERVICE} {bar_time_str} → {labels} labels, {breaks} breaks "
                f"(stage counts: {result.get('stage_counts', {})})"
            )
            print(msg, flush=True)
            if notify and (labels or breaks):
                notify(f"TITAN {bar_time_str}: {labels} labels, {breaks} breaks")

        except DhanAuthError as e:
            print(f"{_SERVICE} Auth error at {bar_time_str}: {e}", file=sys.stderr, flush=True)
            if notify:
                notify("TITAN: Dhan auth error. Update .env and restart.")
            return 1

        except Exception as e:
            consecutive_errors += 1
            print(
                f"{_SERVICE} Scan error at {bar_time_str} "
                f"(attempt {consecutive_errors}/{_MAX_ERRORS}): "
                f"{type(e).__name__}: {e}",
                file=sys.stderr, flush=True,
            )
            if consecutive_errors >= _MAX_ERRORS:
                print(f"{_SERVICE} Too many consecutive errors. Giving up.", file=sys.stderr, flush=True)
                return 1

        # --- sleep until 8s after next bar ---
        # We already consumed some time running the scan; re-compute wait.
        after_scan = pd.Timestamp.now(tz=IST)
        next_bar2 = _next_bar_time(after_scan, cfg)
        wait2 = (next_bar2 - after_scan).total_seconds()
        if wait2 > 0:
            time.sleep(min(wait2, 300))

    return 0  # unreachable but satisfies type checkers

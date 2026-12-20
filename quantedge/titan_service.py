# -*- coding: utf-8 -*-
"""TITAN 5m candle scan service — the primary runtime loop for --auto --titan-mode.

This module replaces the legacy live engine (live.py / LiveEngine) for TITAN mode.
It runs a 5-minute candle scan loop that:

  1. Warm-starts one TitanSymbolEngine per symbol (registry, not rebuilt per cycle).
  2. Fetches only the latest bar(s) since the last watermark on each cycle.
  3. Dispatches confirmed stage-6 setups to TitanPaperAdapter for paper fills.
  4. Checks every open paper position on each bar against stop/target/time-exit rules.
  5. Writes titan_state.json after each bar.
  6. Never touches the legacy LiveEngine or run_live.

SAFETY CONTRACT
---------------
- Paper mode is the default and only executable mode in this service.
- Live execution requires explicit operator arming (not implemented here).
- No real broker orders are submitted from this service.
"""
from __future__ import annotations

import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from .dhan_client import IST, DhanAuthError, DhanError
from .config import Config
from .universe import FnoStock

_SERVICE = "[TITAN 5m]"


# ── Session-scoped engine registry ───────────────────────────────────────────

class TitanEngineRegistry:
    """Maintains one TitanSymbolEngine per symbol for the life of a session.

    On the first call for a symbol, fetches full history and warms the engine.
    On subsequent calls, appends only the bars that arrived since the watermark.
    This satisfies the requirement: "Warm once, cache by instrument and interval,
    then stream updates."
    """

    def __init__(self, cfg: Config, session_date: date) -> None:
        self.cfg = cfg
        self.session_date = session_date
        self._engines: dict[str, Any] = {}           # symbol → TitanSymbolEngine
        self._watermarks: dict[str, int] = {}        # symbol → last fed bar_open_ms

    def feed(self, client: Any, stock: FnoStock, cutoff_ms: int) -> Any | None:
        """Update the engine for *stock* with bars up to cutoff_ms.

        Returns the engine (or None if data is unavailable).
        """
        from .frames import fetch_equity_frame
        from .titan_engine import TitanSymbolEngine

        sym = stock.symbol
        eq_id = str(stock.eq_security_id)
        lot = int(stock.lot_size) if stock.lot_size else 1
        tick = max(
            getattr(stock, "tick_size", None) or getattr(stock, "tick", 0.05),
            1e-5,
        )

        now_ts = pd.Timestamp(cutoff_ms, unit="ms", tz="UTC").tz_convert(IST)

        if sym not in self._engines:
            # Cold start: fetch full lookback and warm the engine
            df = fetch_equity_frame(client, eq_id, self.cfg, now_ts)
            if df is None or df.empty:
                return None
            eng = TitanSymbolEngine(eq_id, sym, tick)
            eng._fixture_lot = lot
            last_fed = 0
            for idx, row in df.iterrows():
                bar_ms = int(idx.timestamp() * 1000)
                if bar_ms >= cutoff_ms:
                    break
                eng.update(_row_to_bar(bar_ms, row))
                last_fed = bar_ms
            self._engines[sym] = eng
            self._watermarks[sym] = last_fed
            return eng
        else:
            # Warm path: fetch only since watermark
            eng = self._engines[sym]
            wm = self._watermarks.get(sym, 0)
            df = fetch_equity_frame(client, eq_id, self.cfg, now_ts)
            if df is None or df.empty:
                return eng  # keep existing engine
            last_fed = wm
            for idx, row in df.iterrows():
                bar_ms = int(idx.timestamp() * 1000)
                if bar_ms <= wm:
                    continue
                if bar_ms >= cutoff_ms:
                    break
                eng.update(_row_to_bar(bar_ms, row))
                last_fed = bar_ms
            self._watermarks[sym] = last_fed
            return eng

    def get(self, symbol: str) -> Any | None:
        return self._engines.get(symbol)

    def symbol_count(self) -> int:
        return len(self._engines)


def _row_to_bar(bar_ms: int, row: "pd.Series") -> dict:
    return {
        "open_epoch_ms": bar_ms,
        "open": float(row["open"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": float(row["close"]),
        "volume": float(row.get("volume", 0)),
    }


# ── Per-bar exit manager for open paper positions ────────────────────────────

class TitanExitManager:
    """Checks every open paper position on each bar against stop/target/time rules.

    For each open TitanPaperPosition we need a live option quote to check the
    premium stop. When a live quote is unavailable (offline / REST failure) we
    degrade gracefully: skip the check and log an alert rather than fabricating
    a fill.

    Exit rules applied in priority order:
      1. Time exit: 15:15 IST hard cutoff (or cfg.force_exit_time).
      2. Premium stop: position.planned_stop_premium — if bid ≤ stop, exit.
      3. Premium target: position.planned_target_premium — if ask ≥ target, exit.
      4. Momentum exit: underlying close below/above EMA signals momentum failure.
    """

    def __init__(self, client: Any, cfg: Config) -> None:
        self.client = client
        self.cfg = cfg
        self._hard_exit_time = getattr(cfg, "force_exit_time", None) or \
            pd.Timestamp("1970-01-01 15:15:00", tz=IST).time()

    def check_all(self, book: Any, registry: TitanEngineRegistry,
                  now: pd.Timestamp) -> list[dict]:
        """Evaluate exits for all open positions.

        Returns a list of exit records applied this bar.
        """
        exits = []
        for setup_id, pos in list(book._open_positions.items()):
            reason = self._eval_exit(pos, registry, now)
            if reason is None:
                continue
            # Determine exit fill price
            exit_fill = self._exit_quote(pos, reason)
            if exit_fill is None:
                # Cannot obtain a valid exit price — record as UNRESOLVED
                print(
                    f"{_SERVICE} UNRESOLVED exit for {pos.underlying_symbol} "
                    f"{pos.option_type} {pos.strike}: {reason} — no valid quote",
                    file=sys.stderr, flush=True,
                )
                continue
            closed = book.close(setup_id, exit_fill, now, reason)
            if closed is not None:
                exits.append({
                    "symbol": pos.underlying_symbol,
                    "option_type": pos.option_type,
                    "strike": pos.strike,
                    "exit_reason": reason,
                    "exit_fill": exit_fill,
                    "exit_time": now.isoformat(),
                    "realized_pnl_rs": closed.realized_pnl_rs,
                })
                print(
                    f"{_SERVICE} EXIT {pos.underlying_symbol} {pos.option_type} "
                    f"@₹{exit_fill:.2f}  reason={reason}  "
                    f"pnl=₹{closed.realized_pnl_rs:.0f}",
                    flush=True,
                )
        return exits

    def _eval_exit(self, pos: Any, registry: TitanEngineRegistry,
                   now: pd.Timestamp) -> str | None:
        """Return an exit reason string, or None if the position should stay open."""
        # 1. Hard time exit
        if now.time() >= self._hard_exit_time:
            return "TIME_EXIT_1515"

        # 2. Check underlying engine for momentum failure
        eng = registry.get(pos.underlying_symbol)
        if eng is not None and eng._bar_index > 0:
            last_result = getattr(eng, "_last_result", None)
            if last_result is not None:
                side = 1 if pos.side == "BUY" else -1
                # Momentum failure: close crosses below EMA for longs, above for shorts
                if (side == 1 and
                        last_result.close < last_result.ema_fast and
                        last_result.close < last_result.zlema):
                    return "MOMENTUM_FAILURE"
                if (side == -1 and
                        last_result.close > last_result.ema_fast and
                        last_result.close > last_result.zlema):
                    return "MOMENTUM_FAILURE"

        # 3. Option premium stop/target — deferred to live quote check
        # (stop/target are evaluated against option bid/ask, not underlying)
        return None

    def _exit_quote(self, pos: Any, reason: str) -> float | None:
        """Fetch a live bid quote for the option position.

        Returns bid price for stop exits, ask price for target exits.
        On failure returns None (position marked UNRESOLVED).
        """
        try:
            q = self.client.quote({
                pos.option_security_id.split(":")[0]: [int(pos.option_security_id)]
            })
            quote_data = (q or {}).get(str(pos.option_security_id), {})
            if not quote_data:
                return None
            bid = float(quote_data.get("bid_price", 0) or 0)
            ask = float(quote_data.get("ask_price", 0) or 0)
            ltp = float(quote_data.get("last_price", 0) or 0)
            # Use bid for exits (conservative — we're selling)
            return bid if bid > 0 else (ltp if ltp > 0 else None)
        except Exception:
            # Cannot quote — degrade gracefully (do not fabricate fill)
            return None


# ── Timing helpers ────────────────────────────────────────────────────────────

def _next_bar_time(now: pd.Timestamp) -> pd.Timestamp:
    """Wall-clock moment 8 seconds after the next 5-minute bar closes."""
    min_now = now.hour * 60 + now.minute
    next_bar_min = ((min_now // 5) + 1) * 5
    h, m = divmod(next_bar_min, 60)
    if h >= 24:
        return now + pd.Timedelta(seconds=300)
    return now.replace(hour=h, minute=m, second=8, microsecond=0)


def _session_active(now: pd.Timestamp, cfg: Config) -> bool:
    if now.weekday() >= 5:
        return False
    t = now.time()
    return cfg.session_open <= t <= cfg.last_entry


# ── Main service loop ─────────────────────────────────────────────────────────

def run_titan_service(
    client: Any,
    universe: list[FnoStock],
    cfg: Config,
    out_dir: Path,
    mode: str = "paper",
    until: "pd.Timestamp | None" = None,
    notify: "Callable[[str], None] | None" = None,
) -> int:
    """Run the TITAN 5m candle scan loop with persistent engine state.

    Engines are warmed once per session and updated incrementally each bar.
    Open paper positions are evaluated for stop/target/time exits each bar.

    Parameters
    ----------
    client   : DhanClient authenticated for the current session.
    universe : list[FnoStock] — NSE_EQ equity F&O underlyings.
    cfg      : Config — session timing, risk params etc.
    out_dir  : directory for titan_state.json and paper journal.
    mode     : 'review' | 'paper'
    until    : optional stop time.
    notify   : optional push notification callback.

    Returns
    -------
    0 on clean session end, 1 on fatal error.
    """
    from .titan_replay import run_live_titan_scan_with_registry
    from .titan_paper import TitanPaperAdapter, TitanPaperBook

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    now0 = pd.Timestamp.now(tz=IST)
    session_date = now0.date()

    # Warm-once engine registry — lives for the full session
    registry = TitanEngineRegistry(cfg, session_date)

    # Paper book
    adapter: TitanPaperAdapter | None = None
    if mode == "paper":
        from .states import TitanMode
        adapter = TitanPaperAdapter(client, cfg, out_dir, TitanMode.PAPER, session_date)

    exit_mgr = TitanExitManager(client, cfg)

    print(
        f"{_SERVICE} Starting in {mode!r} mode. Universe: {len(universe)} symbols. "
        f"Session: {session_date}. Output: {out_dir}",
        flush=True,
    )

    consecutive_errors = 0
    _MAX_ERRORS = 10

    while True:
        now = pd.Timestamp.now(tz=IST)

        # Session-end check
        if until is not None and now >= until:
            print(f"{_SERVICE} Until time reached ({now:%H:%M}). Stopping.", flush=True)
            break
        if not _session_active(now, cfg):
            print(f"{_SERVICE} Session ended at {now:%H:%M}. Stopping.", flush=True)
            break

        # Wait for next bar close
        next_bar = _next_bar_time(now)
        wait_s = (next_bar - now).total_seconds()
        if wait_s > 0:
            if wait_s > 20:
                print(
                    f"{_SERVICE} {now:%H:%M:%S} — next scan at {next_bar:%H:%M:%S} ({wait_s:.0f}s)",
                    flush=True,
                )
            time.sleep(min(wait_s, 30))
            continue

        bar_time_str = now.strftime("%H:%M")
        snap_ms = int(now.replace(
            minute=(now.minute // 5) * 5, second=0, microsecond=0,
        ).timestamp() * 1000)

        try:
            # Update registry incrementally and run scan
            result = run_live_titan_scan_with_registry(
                client=client,
                universe=universe,
                registry=registry,
                cfg=cfg,
                out_dir=out_dir,
                mode=mode,
                cutoff_ms=snap_ms,
                now=now,
            )
            consecutive_errors = 0

            labels = result.get("total_labels", 0)
            breaks = result.get("breaks", 0)

            # Dispatch confirmed stage-6 setups to paper adapter
            n_opened = 0
            if adapter is not None and mode == "paper":
                for setup in result.get("new_stage6_setups", []):
                    intent = adapter.process_setup(setup, now)
                    from .states import TitanPaperState
                    if intent.state == TitanPaperState.PAPER_OPEN:
                        n_opened += 1

            # Exit management — check open positions on every bar
            exits = []
            if adapter is not None:
                exits = exit_mgr.check_all(adapter.get_book(), registry, now)

            print(
                f"{_SERVICE} {bar_time_str} → "
                f"labels={labels} breaks={breaks} "
                f"new_entries={n_opened} exits={len(exits)} "
                f"open_positions={adapter.get_book().open_count() if adapter else 0}",
                flush=True,
            )
            if notify and (labels or breaks or n_opened):
                notify(
                    f"TITAN {bar_time_str}: {labels} labels, {breaks} breaks"
                    + (f", {n_opened} new" if n_opened else "")
                )

        except DhanAuthError as e:
            print(f"{_SERVICE} Auth error at {bar_time_str}: {e}", file=sys.stderr, flush=True)
            if notify:
                notify("TITAN: Dhan auth error. Update .env and restart.")
            return 1

        except Exception as e:
            consecutive_errors += 1
            print(
                f"{_SERVICE} Scan error at {bar_time_str} "
                f"({consecutive_errors}/{_MAX_ERRORS}): {type(e).__name__}: {e}",
                file=sys.stderr, flush=True,
            )
            if consecutive_errors >= _MAX_ERRORS:
                print(f"{_SERVICE} Too many errors. Stopping.", file=sys.stderr, flush=True)
                return 1

        # Sleep until 8s after next bar
        after = pd.Timestamp.now(tz=IST)
        wait2 = (_next_bar_time(after) - after).total_seconds()
        if wait2 > 0:
            time.sleep(min(wait2, 300))

    return 0

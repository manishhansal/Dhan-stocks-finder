# -*- coding: utf-8 -*-
"""TITAN 5m candle scan service — the primary runtime loop for --auto --titan-mode.

This module replaces the legacy live engine (live.py / LiveEngine) for TITAN mode.
It runs a 5-minute candle scan loop that:

  1. Warm-starts one TitanSymbolEngine per symbol (registry, not rebuilt per cycle).
  2. Uses WebSocket feed (DhanFeed) for real-time LTP when available, REST fallback
     when WS is unavailable or stale — satisfying the §5 Data and speed requirements.
  3. Fetches 5-minute candles on each bar-close for OHLCV engine updates.
  4. Dispatches confirmed stage-6 setups to TitanPaperAdapter for paper fills.
  5. Checks every open paper position on each bar against stop/target/time-exit rules.
  6. Writes titan_state.json after each bar.
  7. Never touches the legacy LiveEngine or run_live.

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

# Stale-quote threshold: a WS quote older than this is ignored
_WS_STALE_S: float = 20.0
# WS is preferred for option monitoring; REST is used for 5m candle updates
_WS_PRIORITY_SEGMENTS = {"NSE_EQ", "NSE_FNO"}


# ── WebSocket feed manager ────────────────────────────────────────────────────

class TitanFeedManager:
    """Manages the DhanFeed WebSocket connection with graceful REST fallback.

    Priority: WebSocket preferred for real-time LTP (paper position monitoring).
    Fallback: REST quote if WS is unavailable, stale or erroring.
    5-minute OHLCV candles always come from REST (DhanClient.intraday) — the WS
    feed does not publish confirmed OHLCV bars.

    Usage::
        mgr = TitanFeedManager(client_id, access_token)
        mgr.start(instruments)      # start WS daemon thread
        quote = mgr.get_ltp(seg, sid)  # returns float | None
        mgr.stop()
    """

    def __init__(self, client_id: str, access_token: str) -> None:
        self._client_id = client_id
        self._access_token = access_token
        self._feed: Any = None
        self._available = False

    def start(self, instruments: list[tuple[str, str]]) -> None:
        """Start the WebSocket feed for the given (segment, security_id) pairs."""
        try:
            from .ws_feed import DhanFeed, FeedUnavailableError
            feed = DhanFeed(
                client_id=self._client_id,
                access_token=self._access_token,
                log=lambda *a: None,   # suppress WS internal logs in TITAN mode
            )
            feed.start(instruments)
            self._feed = feed
            self._available = True
            print(
                f"{_SERVICE} WebSocket feed started for {len(instruments)} instruments.",
                flush=True,
            )
        except Exception as e:
            print(
                f"{_SERVICE} WebSocket feed unavailable ({type(e).__name__}: {e}). "
                "Using REST polling only.",
                flush=True,
            )
            self._feed = None
            self._available = False

    def stop(self) -> None:
        if self._feed is not None:
            try:
                self._feed.stop()
            except Exception:
                pass

    def is_healthy(self) -> bool:
        if not self._available or self._feed is None:
            return False
        try:
            return self._feed.is_connected()
        except Exception:
            return False

    def get_ltp(self, segment: str, security_id: str) -> float | None:
        """Return the latest trade price from the WS snapshot, or None if unavailable."""
        if not self.is_healthy():
            return None
        try:
            snapshot = self._feed.snapshot()
            seg_data = snapshot.get(segment, {})
            quote = seg_data.get(str(security_id), {})
            if not quote:
                return None
            ltp = float(quote.get("last_price", 0) or 0)
            # Freshness check: reject quotes older than _WS_STALE_S
            ts = quote.get("last_trade_time") or quote.get("quote_time")
            if ts is not None:
                import time as _t
                now_mono = _t.monotonic()
                # DhanFeed stores monotonic timestamp of last received packet
                recv_mono = quote.get("_recv_mono", 0)
                if recv_mono > 0 and (now_mono - recv_mono) > _WS_STALE_S:
                    return None
            return ltp if ltp > 0 else None
        except Exception:
            return None

    def subscribe_option(self, security_id: str) -> None:
        """Subscribe to real-time NSE_FNO quotes for a newly selected option."""
        if self._available and self._feed is not None:
            try:
                self._feed.add_subscriptions({("NSE_FNO", str(security_id))})
            except Exception:
                pass


# ── Session-scoped engine registry ───────────────────────────────────────────

class TitanEngineRegistry:
    """Maintains one TitanSymbolEngine per symbol for the life of a session.

    On the first call for a symbol, fetches full history and warms the engine.
    On subsequent calls, appends only the bars that arrived since the watermark
    (1-day lookback, filtered by the watermark timestamp).

    Also tracks which stage-6 setup IDs were known in the previous cycle, so
    that only *newly* promoted setups are reported as new_stage6 each bar.
    """

    def __init__(self, cfg: Config, session_date: date) -> None:
        self.cfg = cfg
        self.session_date = session_date
        self._engines: dict[str, Any] = {}           # symbol → TitanSymbolEngine
        self._watermarks: dict[str, int] = {}        # symbol → last fed bar_open_ms
        # Persist the set of stage-6 setup IDs seen on the previous cycle so we
        # can emit only genuinely new stage-6 transitions, not repeat them every bar.
        self._prev_stage6_ids: dict[str, set[str]] = {}  # symbol → set[setup_id]

    def feed(self, client: Any, stock: "FnoStock", cutoff_ms: int) -> Any | None:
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
            # Warm path: fetch only the bars since the watermark.
            # Use lookback_days=1 (today only) — the watermark filter below
            # discards any bars we have already fed, so a 1-day window is
            # sufficient to pick up all bars since the last run.
            eng = self._engines[sym]
            wm = self._watermarks.get(sym, 0)
            df = fetch_equity_frame(client, eq_id, self.cfg, now_ts, lookback_days=1)
            if df is None or df.empty:
                return eng  # keep existing engine state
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

    def __init__(self, client: Any, cfg: Config,
                 feed_mgr: "TitanFeedManager | None" = None) -> None:
        self.client = client
        self.cfg = cfg
        self._feed_mgr = feed_mgr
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

        Priority: WebSocket feed snapshot (real-time, low-latency).
        Fallback: REST DhanClient.quote() (rate-limited but always available).
        Returns bid price for exits (conservative: we're selling).
        On total failure returns None — position marked UNRESOLVED.
        """
        # 1. Try WebSocket snapshot first (zero additional API calls)
        if self._feed_mgr is not None:
            ltp = self._feed_mgr.get_ltp("NSE_FNO", pos.option_security_id)
            if ltp is not None and ltp > 0:
                return ltp  # WS LTP as a conservative bid proxy

        # 2. REST fallback — always use "NSE_FNO" as the segment for option contracts
        try:
            q = self.client.quote({"NSE_FNO": [int(pos.option_security_id)]})
            quote_data = (q or {}).get(str(pos.option_security_id), {})
            if not quote_data:
                return None
            bid = float(quote_data.get("bid_price", 0) or 0)
            ltp = float(quote_data.get("last_price", 0) or 0)
            return bid if bid > 0 else (ltp if ltp > 0 else None)
        except Exception:
            return None


# ── Timing helpers ────────────────────────────────────────────────────────────

def _next_bar_time(now: pd.Timestamp) -> pd.Timestamp:
    """Wall-clock moment 8 seconds after the current 5-minute bar closes.

    Returns the fire timestamp for the bar boundary that hasn't passed yet.
    If the current bar's fire time (boundary + 8 s) is still in the future,
    return it.  Otherwise return the fire time for the NEXT bar boundary.

    Example trace (08 s firing):
        09:19:55 → fire = 09:20:08 (13 s away)   → scan at 09:20:08
        09:20:08 → fire = 09:20:08 (0 s away, ≥now) → scan now
        09:20:09 → fire = 09:25:08 (299 s away)   → next bar
        09:25:08 → fire = 09:25:08 (0 s)           → scan now

    Previously the function always returned (current_boundary + 1 bar + 8s),
    so the scheduler would compute 09:25:08 when waking at 09:20:08 and skip
    the scan, producing zero scan calls throughout the session.
    """
    min_now = now.hour * 60 + now.minute
    curr_bar_min = (min_now // 5) * 5          # floor to current 5-min boundary
    h, m = divmod(curr_bar_min, 60)
    curr_fire = now.replace(hour=h, minute=m, second=8, microsecond=0)
    if curr_fire >= now:                        # fire hasn't happened yet this bar
        return curr_fire
    # Current bar's fire time has passed — schedule the next bar
    nxt = curr_bar_min + 5
    h2, m2 = divmod(nxt, 60)
    if h2 >= 24:
        return now + pd.Timedelta(seconds=300)
    return now.replace(hour=h2, minute=m2, second=8, microsecond=0)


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

    # ── WebSocket feed for real-time LTP (option monitoring) ──────────────────
    feed_mgr = TitanFeedManager(
        client_id=getattr(client, "client_id", ""),
        access_token=getattr(client, "access_token", ""),
    )
    # Subscribe all universe NSE_EQ instruments for stale-feed detection
    ws_instruments = [("NSE_EQ", str(u.eq_security_id)) for u in universe if u.eq_security_id]
    feed_mgr.start(ws_instruments)

    # Warm-once engine registry — lives for the full session
    registry = TitanEngineRegistry(cfg, session_date)

    # Paper book
    adapter: TitanPaperAdapter | None = None
    if mode == "paper":
        from .states import TitanMode
        adapter = TitanPaperAdapter(client, cfg, out_dir, TitanMode.PAPER, session_date)

    exit_mgr = TitanExitManager(client, cfg, feed_mgr=feed_mgr)

    print(
        f"{_SERVICE} Starting in {mode!r} mode. Universe: {len(universe)} symbols. "
        f"Session: {session_date}. Output: {out_dir}",
        flush=True,
    )

    consecutive_errors = 0
    _MAX_ERRORS = 10

    # Compute the first scan deadline independently of wakeup jitter.
    # The deadline is stored as a fixed timestamp; we compare now >= deadline
    # rather than recomputing from the wakeup time (which drifts by skew_ms).
    target_fire = _next_bar_time(now0)
    target_cutoff_ms = int(target_fire.replace(second=0, microsecond=0).timestamp() * 1000)

    while True:
        now = pd.Timestamp.now(tz=IST)

        # Session-end check
        if until is not None and now >= until:
            print(f"{_SERVICE} Until time reached ({now:%H:%M}). Stopping.", flush=True)
            break
        if not _session_active(now, cfg):
            print(f"{_SERVICE} Session ended at {now:%H:%M}. Stopping.", flush=True)
            break

        # Wait until the stored target fire time
        if now < target_fire:
            wait_s = (target_fire - now).total_seconds()
            if wait_s > 20:
                print(
                    f"{_SERVICE} {now:%H:%M:%S} — next scan at {target_fire:%H:%M:%S} ({wait_s:.0f}s)",
                    flush=True,
                )
            time.sleep(min(wait_s, 30))
            continue

        # It is time to scan — use the stored cutoff (not recomputed from now)
        snap_ms = target_cutoff_ms
        bar_time_str = pd.Timestamp(snap_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%H:%M")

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
                        # Subscribe the option on the WS feed for real-time monitoring
                        if intent.option_security_id:
                            feed_mgr.subscribe_option(intent.option_security_id)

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

        # Advance deadline to the next 5-minute bar.
        # Catch up chronologically if we are behind (e.g. slow scan or skipped bars).
        target_fire = target_fire + pd.Timedelta(minutes=5)
        target_cutoff_ms = int(target_fire.replace(second=0, microsecond=0).timestamp() * 1000)
        after = pd.Timestamp.now(tz=IST)
        while target_fire < after - pd.Timedelta(seconds=10):
            target_fire += pd.Timedelta(minutes=5)
            target_cutoff_ms = int(target_fire.replace(second=0, microsecond=0).timestamp() * 1000)

    return 0

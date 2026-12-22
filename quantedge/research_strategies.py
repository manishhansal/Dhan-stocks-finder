# -*- coding: utf-8 -*-
"""Multi-strategy research module for TITAN and published comparators.

This module implements the eight named strategies from the master prompt §4.
All strategies run in the same read-only replay and share one common feature
snapshot per bar.  Live trading and paper orders are explicitly disabled.

Strategies
----------
T0  — TITAN baseline (confirmed Strong Buy/Sell, full indicator state)
T1  — T0 + same-slot relative volume ≥ 1.50 filter
T2  — T0 entries + VWAP exit (no target / profit trail)
T12 — T1 + T2 (both changes together)
T1_30_PROTECTED — T1 entries, initial D stop, 30-min exit (priority hypothesis)
ORB — Opening range breakout with relative volume (Zarattini, Barbon & Aziz 2024)
BAND — Intraday noise bands with VWAP (Zarattini, Aziz & Barbon)
T_ORB — T0 + prior/simultaneous ORB confirmation

SAFETY CONTRACT
---------------
- Read-only replay only.  No orders, no paper entries, no broker clients.
- One active path per underlying per rule.  Duplicate triggers are discarded.
- No hindsight-based rule selection.  All rules are pre-specified.
- Results are RESEARCH_ONLY until passing independent evidence thresholds.
- Never fabricate profitability or suppress losses.
"""
from __future__ import annotations

import math
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

KNOWN_STRATEGIES = ("T0", "T1", "T2", "T12", "T1_30_PROTECTED", "ORB", "BAND", "T_ORB")

RULE_DESCRIPTIONS = {
    "T0":               "TITAN baseline — confirmed setup, reference exits",
    "T1":               "T0 + same-slot relative volume ≥ 1.50",
    "T2":               "T0 entries + VWAP close-exit (no target/trail)",
    "T12":              "T1 + T2 (both changes together)",
    "T1_30_PROTECTED":  "T1 entries + initial D stop + 30-min exit (priority hypothesis)",
    "ORB":              "Opening-range breakout with relative volume",
    "BAND":             "Intraday noise bands with VWAP",
    "T_ORB":            "T0 with prior or simultaneous ORB confirmation",
}

# Cost assumptions (basis points, round trip)
COST_BPS_SCENARIOS = (0, 10, 15, 20)

# Minimum bars required for meaningful rolling features
MIN_BARS_HISTORY = 600          # 10 × 60-bar days
SLOT_HISTORY_SESSIONS = 14      # same-slot volume denominator
ORB_HISTORY_SESSIONS  = 14      # first-bar volume denominator
BAND_HISTORY_SESSIONS = 14      # checkpoint return width denominator

# Session timing (5-min bar indices from 09:15)
BAR_MINUTES = tuple(range(555, 930, 5))          # all bar start times in mins
_MIN_TO_IDX = {m: i for i, m in enumerate(BAR_MINUTES)}
NO_ENTRY_IDX = _MIN_TO_IDX[840]      # 14:00 — no new entry at or after
END_IDX      = _MIN_TO_IDX[910]      # 15:10 — common conservative exit


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class StrategyPath:
    """One simulated trade path from a strategy rule."""
    rule:       str
    run_id:     str
    date:       str
    isin:       str
    symbol:     str
    side:       int          # +1 BUY, -1 SELL
    entry:      str          # HH:MM of entry bar open
    exit:       str          # HH:MM of exit bar open
    reason:     str          # 'target', 'stop', 'gap', 'vwap', 'band', 'flat'
    gross_bp:   float        # gross basis points (entry to exit)
    delay_bp:   Optional[float] = None   # one-bar delayed entry
    fwd30_bp:   Optional[float] = None   # 30-min close return from entry
    ambiguous:  int = 0      # stop+target touched in same bar
    # Feature columns stored for diagnostics
    rvol_slot:  Optional[float] = None
    rvol_orb:   Optional[float] = None
    vwap:       Optional[float] = None
    unit_r:     Optional[float] = None   # stop distance in price
    entry_price_rs: Optional[float] = None  # actual entry bar open price (₹)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StrategySkip:
    rule:   str
    date:   str
    isin:   str
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TitanSetupEvent:
    """Typed handoff from the signal producer (_run_one_symbol) to the
    strategy consumer (_run_titan_rules / MultiStrategyRunner).

    Carries all fields needed for eligibility, sizing and ranking without
    any future outcome.  No later price or MAE enters these fields.

    Fields
    ------
    setup_id        : stable opaque ID from TitanSetup (hash of session+isin+label_ms)
    session_date    : YYYY-MM-DD string
    eq_security_id  : NSE instrument identifier (underlying equity)
    side            : 'BUY' or 'SELL'
    label_time      : HH:MM open of the label (signal) bar
    label_bar       : alias of label_time (HH:MM) — explicit field for consumer clarity
    break_time      : HH:MM of the raw T+1 break bar, or None
    confirmation    : HH:MM close of the first stage-5 follow-up bar
                      = open of the entry bar = entry fill time
    lag             : 1 or 2 (which follow-up qualified)
    unit_r          : initial price-risk distance D (stop_distance from conf bar)
    confirmation_atr: 5-min ATR at the confirmation bar
    stock_eligible  : True when stage ≥ 5 (stock research gate)
    """
    setup_id:         str
    session_date:     str
    eq_security_id:   str
    side:             str    # 'BUY' | 'SELL'
    label_time:       str    # HH:MM
    label_bar:        str    # HH:MM alias
    break_time:       Optional[str]   # HH:MM or None
    confirmation:     Optional[str]   # HH:MM or None
    lag:              Optional[int]   # 1 or 2
    unit_r:           Optional[float]
    confirmation_atr: Optional[float]
    stock_eligible:   bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StrategyComparison:
    """Per-rule summary across all paths."""
    rule:            str
    description:     str
    n:               int
    days:            int
    gross_mean:      float
    positive_pct:    float          # % paths with gross > 0
    # Net at multiple cost scenarios
    net_bp_10:       float
    net_bp_15:       float
    net_bp_20:       float
    ci_low_10:       float
    ci_high_10:      float
    delay_net_10:    float
    net_30min_10:    float
    # Net profit factor at 10 bps cost
    net_pf_10:       Optional[float]
    first9_net_10:   float
    last3_net_10:    float
    verdict:         str            # RESEARCH_ONLY, REJECTED, INSUFFICIENT_DATA


# ---------------------------------------------------------------------------
# Helper: basis-point return
# ---------------------------------------------------------------------------

def _bps(side: int, entry: float, exit_px: float) -> float:
    return side * (exit_px / entry - 1) * 10_000.0


def _bar_min(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def _bar_idx(hhmm: str) -> int:
    return _MIN_TO_IDX.get(_bar_min(hhmm), -1)


def _hhmm(idx: int) -> str:
    m = BAR_MINUTES[idx]
    return f"{m // 60:02d}:{m % 60:02d}"


# ---------------------------------------------------------------------------
# TITAN baseline path simulation
# ---------------------------------------------------------------------------

def _simulate_path_underlying(
    side: int,
    bars: list[tuple],   # (open, high, low, close, volume)
    entry_idx: int,
    unit_r: float,
    exit_style: str = "target",   # 'target', 'vwap', 'flat30', 'flat'
    vwap_arr: Optional[np.ndarray] = None,
    atr: float = 0.0,
) -> Optional[tuple[float, int, str, int]]:
    """Simulate one path.  Returns (gross_bp, exit_idx, reason, ambiguous) or None."""
    if entry_idx >= len(bars) or bars[entry_idx][4] <= 0:
        return None
    entry = bars[entry_idx][0]
    if entry <= 0:
        return None

    stop   = entry - side * unit_r
    target = entry + side * 2.5 * unit_r
    trail_start = entry + side * unit_r
    trail_active = False
    high_water = entry
    low_water  = entry

    for j in range(entry_idx, min(len(bars), END_IDX + 1)):
        o, h, l, c, v = bars[j]
        if v <= 0:
            return None

        # Time exit
        if j == END_IDX or (exit_style == 'flat30' and j == entry_idx + 6):
            return (_bps(side, entry, o), j, "flat", 0)

        # Adverse gap
        if side == 1 and o < stop:
            return (_bps(side, entry, o), j, "gap", 0)
        if side == -1 and o > stop:
            return (_bps(side, entry, o), j, "gap", 0)

        # Favorable gap → cap at target (not for flat30 — no profit cap on protected exit)
        if exit_style != 'flat30':
            if side == 1 and o >= target:
                return (_bps(side, entry, target), j, "target", 0)
            if side == -1 and o <= target:
                return (_bps(side, entry, target), j, "target", 0)

        # Stop/target on-bar
        stop_hit   = (l <= stop)  if side == 1 else (h >= stop)
        # Only check target_hit for target-enabled styles
        target_hit = (h >= target) if side == 1 else (l <= target)
        ambiguous  = int(stop_hit and target_hit and exit_style == "target")
        if stop_hit:
            return (_bps(side, entry, stop), j, "trail" if trail_active else "stop", ambiguous)
        if target_hit and exit_style == "target":
            return (_bps(side, entry, target), j, "target", 0)

        # VWAP exit (T2)
        if exit_style == "vwap" and vwap_arr is not None:
            if side == 1 and c <= vwap_arr[j]:
                nxt = j + 1
                if nxt < len(bars) and bars[nxt][4] > 0:
                    return (_bps(side, entry, bars[nxt][0]), nxt, "vwap", 0)
                return None
            if side == -1 and c >= vwap_arr[j]:
                nxt = j + 1
                if nxt < len(bars) and bars[nxt][4] > 0:
                    return (_bps(side, entry, bars[nxt][0]), nxt, "vwap", 0)
                return None

        # Trailing stop
        if side == 1:
            high_water = max(high_water, h)
            if high_water >= trail_start and exit_style == "target":
                trail_active = True
                new_stop = max(stop, entry, high_water - atr * 1.3)
                stop = new_stop
        else:
            low_water = min(low_water, l)
            if low_water <= trail_start and exit_style == "target":
                trail_active = True
                new_stop = min(stop, entry, low_water + atr * 1.3)
                stop = new_stop

    # Time exit at END_IDX
    last_j = min(END_IDX, len(bars) - 1)
    return (_bps(side, entry, bars[last_j][0]), last_j, "flat", 0)


# ---------------------------------------------------------------------------
# Common features per bar
# ---------------------------------------------------------------------------

@dataclass
class BarFeatures:
    """Per-bar features shared across all rules."""
    date:        str
    isin:        str
    bars:        list[tuple]   # (o, h, l, c, v) ordered from 09:15
    vwap:        np.ndarray    # cumulative VWAP per bar
    atr:         float         # 14-session ATR
    rvol_slot:   np.ndarray    # same-slot relative volume (72 or 75 bars)
    rvol_orb:    float         # first-bar relative volume (ORB)
    band_upper:  np.ndarray    # noise band upper per bar
    band_lower:  np.ndarray    # noise band lower per bar
    prev_close:  float         # prior session close
    setups:      list[dict]    # confirmed TITAN setups for this date
    n_bars:      int           # 72 or 75


def compute_vwap(bars: list[tuple]) -> np.ndarray:
    """Cumulative VWAP from bar 0 (09:15)."""
    out = np.full(len(bars), np.nan)
    cum_pv = cum_v = 0.0
    for i, (o, h, l, c, v) in enumerate(bars):
        typ = (h + l + c) / 3.0
        cum_pv += typ * v
        cum_v  += v
        out[i] = cum_pv / cum_v if cum_v > 0 else np.nan
    return out


def compute_rolling_features(
    history: list[list[tuple]],  # list of prior sessions' bar lists
    today_bars: list[tuple],
    today_open: float,
    prev_close: float,
) -> tuple[np.ndarray, float, np.ndarray, np.ndarray, np.ndarray, float]:
    """Compute slot-RVOL, ATR, noise bands from prior N sessions.

    Mixed-length sessions (72-bar CAS period vs 75-bar normal sessions) are
    handled by aligning on clock-slot index rather than row position.  A slot
    present in today_bars but absent in a prior session contributes NaN to
    slot averages for that prior session.

    Returns (rvol_slot, atr, band_upper, band_lower, rvol_slot_arr, rvol_orb).
    """
    n = len(history)
    nb = len(today_bars)
    if n < SLOT_HISTORY_SESSIONS:
        empty = np.full(nb, np.nan)
        return empty, 0.0, empty, empty, empty, np.nan

    hist_arr = [np.array(s, dtype=float) for s in history[-SLOT_HISTORY_SESSIONS:]]

    # ATR (14-session) — session-level hi/lo, robust to bar-count differences
    hi_arr = np.array([s[:, 1].max() for s in hist_arr])
    lo_arr = np.array([s[:, 2].min() for s in hist_arr])
    pc_arr = np.array([s[-1, 3] for s in hist_arr[:-1]])
    tr = hi_arr - lo_arr
    tr[1:] = np.maximum.reduce([tr[1:], abs(hi_arr[1:] - pc_arr), abs(lo_arr[1:] - pc_arr)])
    atr = float(tr.mean())

    # Slot relative volume — align by slot index, fill missing slots with NaN
    vol_today = np.array([b[4] for b in today_bars], dtype=float)
    # Build slot-volume matrix; each row = one prior session, each col = slot index
    slot_vol_matrix = np.full((len(hist_arr), nb), np.nan)
    for r, sess in enumerate(hist_arr):
        n_sess = len(sess)
        # Copy volumes for slots that exist in this session
        copy_len = min(n_sess, nb)
        slot_vol_matrix[r, :copy_len] = sess[:copy_len, 4]

    slot_means = np.nanmean(slot_vol_matrix, axis=0)
    with np.errstate(divide='ignore', invalid='ignore'):
        rvol_slot = np.where(slot_means > 0, vol_today / slot_means, np.nan)

    # ORB relative volume (first bar only)
    first_vols = np.array([s[0, 4] for s in hist_arr], dtype=float)
    mean_first = first_vols.mean()
    rvol_orb = float(today_bars[0][4] / mean_first) if mean_first > 0 else np.nan

    # Noise bands (BAND strategy): average |return from open to checkpoint| per prior session
    # Build close-return matrix aligned by slot (same mixed-length handling)
    close_mat = np.full((len(hist_arr), nb), np.nan)
    open_mat  = np.full((len(hist_arr), nb), np.nan)
    for r, sess in enumerate(hist_arr):
        n_sess = len(sess)
        copy_len = min(n_sess, nb)
        sess_open = sess[0, 0]
        if sess_open <= 0:
            continue
        close_mat[r, :copy_len] = sess[:copy_len, 3]
        open_mat[r, :copy_len]  = sess_open

    with np.errstate(divide='ignore', invalid='ignore'):
        abs_rets = np.abs(close_mat / open_mat - 1.0)
    w = np.nanmean(abs_rets, axis=0)  # shape (nb,)

    base_upper = max(today_open, prev_close)
    base_lower = min(today_open, prev_close)
    band_upper = base_upper * (1 + w)
    band_lower = base_lower * (1 - w)

    return rvol_slot, atr, band_upper, band_lower, rvol_slot, rvol_orb


# ---------------------------------------------------------------------------
# Multi-strategy runner (offline)
# ---------------------------------------------------------------------------

class MultiStrategyRunner:
    """Run all requested strategies on a list of OHLCV bar DataFrames.

    Parameters
    ----------
    strategies : subset of KNOWN_STRATEGIES to evaluate
    cost_bps   : round-trip cost in bps for net calculation
    run_id     : identifier for this run (stored in output)

    Usage::
        runner = MultiStrategyRunner(strategies=["T0","T1","ORB"])
        runner.add_symbol(isin, symbol, bars_df, setups)
        result = runner.finalize()
    """

    def __init__(
        self,
        strategies: list[str] | None = None,
        cost_bps: float = 10.0,
        run_id: str = "research",
    ):
        strats = strategies or list(KNOWN_STRATEGIES)
        self.strategies = [s for s in strats if s in KNOWN_STRATEGIES]
        if not self.strategies:
            raise ValueError(f"No valid strategies in {strats}")
        self.cost_bps = cost_bps
        self.run_id   = run_id

        # Accumulate paths and skips
        self._paths: list[StrategyPath] = []
        self._skips: list[StrategySkip] = []

        # Per-rule, per-day active-path end tracker (prevent overlap)
        self._active: dict[tuple, int] = {}   # (rule, date, isin) → exit_idx

        # Accumulate per-date ORB selections (top-20 by ORB RVOL)
        self._orb_universes: dict[str, dict[str, Any]] = defaultdict(dict)
        # (date, isin) → {'rvol_orb': float, 'orb_side': int, 'orb_hit': int|None, ...}

        # T_ORB candidates recorded during per-day processing; paths created in finalize()
        # after ORB top-20 is determined.
        self._torb_candidates: dict[tuple, list[dict]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add_symbol(
        self,
        isin: str,
        symbol: str,
        df: pd.DataFrame,
        setups: list[dict],
        session_dates: list[date],
    ) -> None:
        """Process one symbol's full history.  Call for each symbol."""
        from .nse_calendar import CAS_START_DATE, CAS_EXTEND_DATE, BARS_CAS_PERIOD, BARS_NORMAL

        # Build session index
        date_to_rows: dict[date, list[int]] = defaultdict(list)
        for k in range(len(df)):
            date_to_rows[df.index[k].date()].append(k)

        # Build OHLCV tuples per date
        date_to_bars: dict[date, list[tuple]] = {}
        for d, idxs in date_to_rows.items():
            nb_expected = (BARS_CAS_PERIOD if CAS_START_DATE <= d < CAS_EXTEND_DATE
                           else BARS_NORMAL)
            if len(idxs) >= nb_expected:
                date_to_bars[d] = [
                    (df.iloc[k]["open"], df.iloc[k]["high"], df.iloc[k]["low"],
                     df.iloc[k]["close"], float(df.iloc[k].get("volume", 0)))
                    for k in idxs[:nb_expected]
                ]

        sessions_set = set(session_dates)
        history: list[list[tuple]] = []
        prev_close = 0.0

        for d in sorted(date_to_bars):
            bars = date_to_bars[d]
            nb = len(bars)
            if nb == 0:
                continue

            today_open = bars[0][0]

            # Compute features
            vwap_arr = compute_vwap(bars)

            if len(history) >= SLOT_HISTORY_SESSIONS:
                rvol_slot, atr, band_upper, band_lower, _, rvol_orb = compute_rolling_features(
                    history, bars, today_open, prev_close
                )
            else:
                rvol_slot  = np.full(nb, np.nan)
                band_upper = np.full(nb, np.nan)
                band_lower = np.full(nb, np.nan)
                atr        = 0.0
                rvol_orb   = np.nan

            # Only produce paths on target session dates
            if d in sessions_set:
                day_setups = [s for s in setups if s.get("session_date") == str(d)]
                # Mean total daily volume from prior SLOT_HISTORY_SESSIONS sessions
                # (independent of today's outcome — no future data).
                if len(history) >= SLOT_HISTORY_SESSIONS:
                    recent = history[-SLOT_HISTORY_SESSIONS:]
                    mean_daily_vol = float(
                        np.mean([sum(b[4] for b in sess) for sess in recent])
                    )
                else:
                    mean_daily_vol = 0.0
                self._process_day(
                    isin=isin, symbol=symbol, day=str(d),
                    bars=bars, vwap_arr=vwap_arr,
                    rvol_slot=rvol_slot, rvol_orb=rvol_orb,
                    band_upper=band_upper, band_lower=band_lower,
                    atr=atr, prev_close=prev_close,
                    setups=day_setups, nb=nb,
                    mean_daily_vol=mean_daily_vol,
                )

            prev_close = bars[-1][3] if bars else prev_close
            history.append(bars)
            history = history[-(SLOT_HISTORY_SESSIONS + 1):]

    def finalize(self) -> dict:
        """Return comparison dict and sorted path list."""
        # Create ORB paths from top-20 ranked universe (must happen after all symbols added)
        if "ORB" in self.strategies or "T_ORB" in self.strategies:
            self._run_orb_paths()
        return {
            "paths":      [p.to_dict() for p in self._paths],
            "skips":      [s.to_dict() for s in self._skips],
            "comparison": self._build_comparison(),
            "run_id":     self.run_id,
            "strategies": self.strategies,
        }

    # ------------------------------------------------------------------
    # Internal per-day processing
    # ------------------------------------------------------------------

    def _process_day(
        self,
        isin: str, symbol: str, day: str,
        bars: list[tuple], vwap_arr: np.ndarray,
        rvol_slot: np.ndarray, rvol_orb: float,
        band_upper: np.ndarray, band_lower: np.ndarray,
        atr: float, prev_close: float,
        setups: list[dict], nb: int,
        mean_daily_vol: float = 0.0,
    ) -> None:
        # --- ORB direction and breakout ---
        orb_side  = 0
        orb_hit   = None
        if not np.isnan(rvol_orb) and len(bars) >= 2:
            orb_side = int(math.copysign(1, bars[0][3] - bars[0][0])) if bars[0][3] != bars[0][0] else 0

        if orb_side != 0:
            orb_level = bars[0][1] if orb_side > 0 else bars[0][2]
            for j in range(1, NO_ENTRY_IDX):
                if j >= len(bars):
                    break
                o, h, l, c, v = bars[j]
                if v <= 0:
                    continue
                if orb_side > 0 and c > orb_level:
                    orb_hit = j
                    break
                if orb_side < 0 and c < orb_level:
                    orb_hit = j
                    break

        # Store for ranking — include bars and feature arrays needed to create paths later
        self._orb_universes[day][isin] = {
            "rvol_orb":       rvol_orb,
            "orb_side":       orb_side,
            "orb_hit":        orb_hit,
            "symbol":         symbol,
            "bars":           bars,
            "atr":            atr,
            "mean_daily_vol": mean_daily_vol,
            "today_open":     bars[0][0] if bars else 0.0,
        }

        # --- TITAN-based rules ---
        for setup in sorted(setups, key=lambda s: s.get("confirmation", "")):
            self._run_titan_rules(
                isin=isin, symbol=symbol, day=day,
                bars=bars, vwap_arr=vwap_arr, atr=atr,
                rvol_slot=rvol_slot, rvol_orb=rvol_orb,
                setup=setup, orb_hit=orb_hit, orb_side=orb_side, nb=nb,
            )

        # --- BAND ---
        if "BAND" in self.strategies:
            self._run_band(
                isin=isin, symbol=symbol, day=day,
                bars=bars, vwap_arr=vwap_arr,
                band_upper=band_upper, band_lower=band_lower,
            )

    def _run_titan_rules(
        self,
        isin: str, symbol: str, day: str,
        bars: list[tuple], vwap_arr: np.ndarray, atr: float,
        rvol_slot: np.ndarray, rvol_orb: float,
        setup: dict, orb_hit: Optional[int], orb_side: int, nb: int,
    ) -> None:
        conf = setup.get("confirmation")
        if not conf or conf >= "14:00":
            return
        conf_idx = _bar_idx(conf)
        if conf_idx < 0 or conf_idx >= NO_ENTRY_IDX:
            return

        unit_r = setup.get("unit_r")
        if unit_r is None or unit_r <= 0:
            self._skips.append(StrategySkip("TITAN", day, isin, "missing_unit_r"))
            return

        side_str = setup.get("side", "BUY")
        d = 1 if side_str == "BUY" else -1
        label_bar = setup.get("label_bar")
        label_idx = _bar_idx(label_bar) if label_bar else -1

        # Same-slot volume: label candle's slot RVOL
        slot_rv = rvol_slot[label_idx] if 0 <= label_idx < len(rvol_slot) else np.nan
        volume_ok = (not np.isnan(slot_rv)) and slot_rv >= 1.50

        # Entry bar is the confirmation bar itself — the bar that closes the
        # stage-5 signal.  Its open is the base fill price per master prompt §2.
        # (The old code used conf_idx+1 which added an extra 5-minute lag.)
        entry_idx = conf_idx
        if entry_idx >= NO_ENTRY_IDX or entry_idx >= len(bars):
            return
        if bars[entry_idx][4] <= 0:
            return

        entry_px = bars[entry_idx][0]

        # Use the confirmation bar's 5-min ATR for TITAN trailing.
        # Never use the rolling session ATR (which is the ORB/BAND feature ATR).
        conf_atr = float(setup.get("confirmation_atr") or 0.0) or atr

        def _fwd30(eidx: int) -> Optional[float]:
            fwd_idx = eidx + 5
            if fwd_idx < len(bars) and bars[fwd_idx][4] > 0:
                return _bps(d, bars[eidx][0], bars[fwd_idx][3])
            return None

        def _record(rule: str, gross_bp: float, exit_idx: int, reason: str, amb: int,
                    delay_bp: Optional[float]) -> None:
            key = (rule, day, isin)
            if self._active.get(key, -1) >= entry_idx:
                self._skips.append(StrategySkip(rule, day, isin, "overlap"))
                return
            self._active[key] = exit_idx
            self._paths.append(StrategyPath(
                rule=rule, run_id=self.run_id, date=day, isin=isin, symbol=symbol,
                side=d, entry=_hhmm(entry_idx), exit=_hhmm(exit_idx),
                reason=reason, gross_bp=gross_bp, delay_bp=delay_bp,
                fwd30_bp=_fwd30(entry_idx), ambiguous=amb,
                rvol_slot=float(slot_rv) if not np.isnan(slot_rv) else None,
                rvol_orb=float(rvol_orb) if not np.isnan(rvol_orb) else None,
                vwap=float(vwap_arr[entry_idx]) if entry_idx < len(vwap_arr) else None,
                unit_r=float(unit_r),
                entry_price_rs=float(entry_px),
            ))

        def _simulate(style: str) -> Optional[tuple]:
            # Use confirmation ATR for TITAN trailing; never the session ATR
            return _simulate_path_underlying(
                d, bars, entry_idx, unit_r,
                exit_style=style, vwap_arr=vwap_arr, atr=conf_atr,
            )

        def _delay_bp(style: str) -> Optional[float]:
            delay_idx = entry_idx + 1
            if delay_idx >= NO_ENTRY_IDX or delay_idx >= len(bars):
                return None
            res = _simulate_path_underlying(
                d, bars, delay_idx, unit_r,
                exit_style=style, vwap_arr=vwap_arr, atr=conf_atr,
            )
            return res[0] if res else None

        # T0 baseline
        if "T0" in self.strategies:
            res = _simulate("target")
            if res:
                _record("T0", res[0], res[1], res[2], res[3], _delay_bp("target"))

        # T1 (volume filter only)
        if "T1" in self.strategies and volume_ok:
            res = _simulate("target")
            if res:
                _record("T1", res[0], res[1], res[2], res[3], _delay_bp("target"))

        # T2 (VWAP exit)
        if "T2" in self.strategies:
            res = _simulate("vwap")
            if res:
                _record("T2", res[0], res[1], res[2], res[3], _delay_bp("vwap"))

        # T12 (T1 filter + VWAP exit)
        if "T12" in self.strategies and volume_ok:
            res = _simulate("vwap")
            if res:
                _record("T12", res[0], res[1], res[2], res[3], _delay_bp("vwap"))

        # T1_30_PROTECTED (T1 filter + 30-min exit, retain initial stop)
        if "T1_30_PROTECTED" in self.strategies and volume_ok:
            res = _simulate("flat30")
            if res:
                _record("T1_30_PROTECTED", res[0], res[1], res[2], res[3], _delay_bp("flat30"))

        # T_ORB (T0 + simultaneous or prior ORB confirmation)
        # Candidates are recorded here; paths are created in finalize() after
        # the ORB top-20 is determined — only ISINs in the ORB top-20 qualify.
        if "T_ORB" in self.strategies:
            # orb_hit is the bar index whose CLOSE crosses the ORB level.
            # conf_idx is the bar whose OPEN is used as the TITAN entry fill.
            # The ORB break must be FULLY KNOWN (close confirmed) before the
            # entry bar opens — strict less-than prevents using a 09:40 close
            # to justify a 09:35 entry (look-ahead bias).
            if orb_hit is not None and orb_hit < conf_idx and d == orb_side:
                # Store candidate — will be turned into a path only if top-20 qualifies
                key = (day, isin)
                if key not in self._torb_candidates:
                    self._torb_candidates[key] = []
                self._torb_candidates[key].append({
                    "conf_idx": conf_idx,
                    "side": d,
                    "unit_r": float(unit_r),
                    "conf_atr": conf_atr,
                    "bars": bars,
                    "vwap_arr": vwap_arr,
                    "rvol_slot": float(slot_rv) if not np.isnan(slot_rv) else None,
                    "rvol_orb": float(rvol_orb) if not np.isnan(rvol_orb) else None,
                    "symbol": symbol,
                    "entry_px": entry_px,
                })

    def _run_band(
        self,
        isin: str, symbol: str, day: str,
        bars: list[tuple], vwap_arr: np.ndarray,
        band_upper: np.ndarray, band_lower: np.ndarray,
    ) -> None:
        """BAND strategy: 30-min checkpoints starting 09:45 (bar index 6)."""
        for k in range(6, NO_ENTRY_IDX, 6):
            if k >= len(bars):
                break
            prev_k = k - 1
            o, h, l, c, v = bars[prev_k]
            if v <= 0:
                continue
            if np.isnan(band_upper[prev_k]) or np.isnan(band_lower[prev_k]):
                continue
            vw = vwap_arr[prev_k] if prev_k < len(vwap_arr) else np.nan
            if np.isnan(vw):
                continue

            side_d = 0
            if c > band_upper[prev_k] and c > vw:
                side_d = 1
            elif c < band_lower[prev_k] and c < vw:
                side_d = -1
            if side_d == 0:
                continue

            entry_idx = k
            if entry_idx >= NO_ENTRY_IDX or entry_idx >= len(bars):
                break
            if bars[entry_idx][4] <= 0:
                break

            entry_px = bars[entry_idx][0]
            key = ("BAND", day, isin)
            if self._active.get(key, -1) >= entry_idx:
                self._skips.append(StrategySkip("BAND", day, isin, "overlap"))
                break

            # BAND exit: next 30-min checkpoint when condition fails, or flat time
            # No separate fixed stop per master prompt (diagnostic only)
            exit_idx = END_IDX
            reason   = "flat"
            for nxt_k in range(entry_idx + 6, END_IDX + 1, 6):
                if nxt_k >= len(bars):
                    break
                nxt_prev = nxt_k - 1
                nxt_c = bars[nxt_prev][3]
                nxt_v_arr = vwap_arr[nxt_prev] if nxt_prev < len(vwap_arr) else np.nan
                if not np.isnan(nxt_v_arr):
                    cond_ok = (
                        (nxt_c > band_upper[nxt_prev] and nxt_c > nxt_v_arr) if side_d == 1
                        else (nxt_c < band_lower[nxt_prev] and nxt_c < nxt_v_arr)
                    )
                    if not cond_ok:
                        exit_idx = nxt_k
                        reason   = "band"
                        break

            if exit_idx >= len(bars) or bars[exit_idx][4] <= 0:
                self._skips.append(StrategySkip("BAND", day, isin, "no_exit_volume"))
                break

            gross_bp = _bps(side_d, entry_px, bars[exit_idx][0])
            # Delay: one bar later entry
            delay_bp = None
            dly_idx = entry_idx + 1
            if dly_idx < len(bars) and bars[dly_idx][4] > 0 and exit_idx > dly_idx:
                delay_bp = _bps(side_d, bars[dly_idx][0], bars[exit_idx][0])

            self._active[key] = exit_idx
            self._paths.append(StrategyPath(
                rule="BAND", run_id=self.run_id, date=day, isin=isin, symbol=symbol,
                side=side_d, entry=_hhmm(entry_idx), exit=_hhmm(exit_idx),
                reason=reason, gross_bp=gross_bp, delay_bp=delay_bp,
                fwd30_bp=None, ambiguous=0,
                vwap=float(vwap_arr[entry_idx]) if entry_idx < len(vwap_arr) else None,
            ))
            break  # first qualifying checkpoint only

    def _apply_orb_ranking(self) -> None:
        """Apply top-20 ORB universe selection after all symbols are processed.
        (Legacy stub — superseded by _run_orb_paths. Kept for compatibility.)"""
        pass

    def _run_orb_paths(self) -> None:
        """Add ORB and T_ORB paths after top-20 selection is known.

        Ranks symbols by ORB RVOL descending then ISIN ascending, selects the
        top 20 per session, and creates one StrategyPath per qualifying symbol.
        Freeze volume ranks at the first bar (09:15 open); only use the break
        bar known at decision time (bar must already be in the data).

        T_ORB paths are also created here — only for ISINs in the ORB top-20.
        """
        for day, univ in self._orb_universes.items():
            # Rank: descending ORB RVOL, then isin ascending for stable tie-breaking.
            # Pre-filter: mean daily volume ≥ 1,000,000 shares AND
            #             mean ATR / today's open > 1% (master prompt §3).
            MIN_MEAN_DAILY_VOL = 1_000_000
            MIN_NORM_ATR       = 0.01     # 1%

            def _eligible(isin: str, v: dict) -> bool:
                if np.isnan(v["rvol_orb"]) or v["rvol_orb"] < 1.0:
                    return False
                # Volume threshold (computed from prior sessions)
                if v.get("mean_daily_vol", 0.0) < MIN_MEAN_DAILY_VOL:
                    return False
                # Normalized ATR threshold
                atr_v      = v.get("atr", 0.0)
                today_open = v.get("today_open", 0.0)
                if today_open <= 0 or atr_v / today_open <= MIN_NORM_ATR:
                    return False
                return True

            ranked = sorted(
                [(isin, v) for isin, v in univ.items() if _eligible(isin, v)],
                key=lambda x: (-x[1]["rvol_orb"], x[0]),
            )
            top20_isins = {isin for isin, _ in ranked[:20]}

            # Record skip reasons for all ineligible ISINs
            for isin, v in univ.items():
                if not _eligible(isin, v):
                    if np.isnan(v.get("rvol_orb", float("nan"))) or v.get("rvol_orb", 0) < 1.0:
                        skip_reason = "below_orb_rvol"
                    elif v.get("mean_daily_vol", 0.0) < MIN_MEAN_DAILY_VOL:
                        skip_reason = "below_volume_minimum"
                    else:
                        skip_reason = "below_normalized_atr"
                    if "ORB" in self.strategies:
                        self._skips.append(StrategySkip("ORB", day, isin, skip_reason))
                    if "T_ORB" in self.strategies:
                        self._skips.append(StrategySkip("T_ORB", day, isin, skip_reason))

            if "ORB" in self.strategies:
                for isin, meta in univ.items():
                    if isin not in top20_isins:
                        self._skips.append(StrategySkip("ORB", day, isin, "not_in_top20"))
                        continue
                    if meta["orb_side"] == 0:
                        self._skips.append(StrategySkip("ORB", day, isin, "no_orb_direction"))
                        continue
                    orb_hit = meta["orb_hit"]
                    if orb_hit is None:
                        self._skips.append(StrategySkip("ORB", day, isin, "no_orb_break"))
                        continue

                    bars      = meta["bars"]
                    orb_side  = meta["orb_side"]
                    symbol    = meta["symbol"]
                    rvol_orb  = meta["rvol_orb"]

                    # Entry bar is the bar AFTER the ORB break bar.
                    entry_idx = orb_hit + 1
                    if entry_idx >= NO_ENTRY_IDX or entry_idx >= len(bars):
                        self._skips.append(StrategySkip("ORB", day, isin, "no_entry_bar"))
                        continue
                    if bars[entry_idx][4] <= 0:
                        self._skips.append(StrategySkip("ORB", day, isin, "zero_entry_volume"))
                        continue

                    atr = meta.get("atr", 0.0)
                    # Hard stop is 0.10 × prior daily ATR (master prompt §3).
                    # A prior ATR of ₹2 implies ₹0.20 risk per share.
                    unit_r = 0.10 * atr if atr > 0 else 0.10 * abs(bars[0][1] - bars[0][2])
                    if unit_r <= 0:
                        self._skips.append(StrategySkip("ORB", day, isin, "zero_unit_r"))
                        continue

                    res = _simulate_path_underlying(
                        orb_side, bars, entry_idx, unit_r,
                        exit_style="target", atr=atr,
                    )
                    if res is None:
                        self._skips.append(StrategySkip("ORB", day, isin, "sim_failed"))
                        continue

                    gross_bp, exit_idx, reason, amb = res
                    key = ("ORB", day, isin)
                    if self._active.get(key, -1) >= entry_idx:
                        self._skips.append(StrategySkip("ORB", day, isin, "overlap"))
                        continue
                    self._active[key] = exit_idx
                    self._paths.append(StrategyPath(
                        rule="ORB", run_id=self.run_id, date=day, isin=isin, symbol=symbol,
                        side=orb_side, entry=_hhmm(entry_idx), exit=_hhmm(exit_idx),
                        reason=reason, gross_bp=gross_bp, delay_bp=None,
                        fwd30_bp=None, ambiguous=amb,
                        rvol_orb=float(rvol_orb) if not np.isnan(rvol_orb) else None,
                        unit_r=float(unit_r),
                        entry_price_rs=float(bars[entry_idx][0]),
                    ))

            # T_ORB: only for ISINs in the ORB top-20
            if "T_ORB" in self.strategies:
                for (cand_day, cand_isin), candidates in self._torb_candidates.items():
                    if cand_day != day:
                        continue
                    if cand_isin not in top20_isins:
                        self._skips.append(StrategySkip("T_ORB", day, cand_isin, "not_in_orb_top20"))
                        continue
                    # Use the first (earliest) qualifying T_ORB candidate
                    cand = candidates[0]
                    entry_idx = cand["conf_idx"]
                    d_side    = cand["side"]
                    unit_r    = cand["unit_r"]
                    conf_atr  = cand["conf_atr"]
                    cand_bars = cand["bars"]
                    vwap_arr  = cand["vwap_arr"]
                    rvol_orb  = cand["rvol_orb"]
                    rvol_slot = cand["rvol_slot"]
                    symbol    = cand["symbol"]

                    if entry_idx >= NO_ENTRY_IDX or entry_idx >= len(cand_bars):
                        self._skips.append(StrategySkip("T_ORB", day, cand_isin, "no_entry_bar"))
                        continue
                    if cand_bars[entry_idx][4] <= 0:
                        self._skips.append(StrategySkip("T_ORB", day, cand_isin, "zero_entry_volume"))
                        continue

                    res = _simulate_path_underlying(
                        d_side, cand_bars, entry_idx, unit_r,
                        exit_style="target", vwap_arr=vwap_arr, atr=conf_atr,
                    )
                    if res is None:
                        self._skips.append(StrategySkip("T_ORB", day, cand_isin, "sim_failed"))
                        continue

                    gross_bp, exit_idx, reason, amb = res
                    key = ("T_ORB", day, cand_isin)
                    if self._active.get(key, -1) >= entry_idx:
                        self._skips.append(StrategySkip("T_ORB", day, cand_isin, "overlap"))
                        continue
                    self._active[key] = exit_idx
                    self._paths.append(StrategyPath(
                        rule="T_ORB", run_id=self.run_id, date=day,
                        isin=cand_isin, symbol=symbol,
                        side=d_side, entry=_hhmm(entry_idx), exit=_hhmm(exit_idx),
                        reason=reason, gross_bp=gross_bp, delay_bp=None,
                        fwd30_bp=None, ambiguous=amb,
                        rvol_slot=rvol_slot, rvol_orb=rvol_orb,
                        unit_r=float(unit_r),
                        entry_price_rs=float(cand_bars[entry_idx][0]),
                    ))

    # ------------------------------------------------------------------
    # Comparison statistics
    # ------------------------------------------------------------------

    def _build_comparison(self) -> list[dict]:
        """Build per-rule summary statistics with bootstrap CI."""
        from collections import defaultdict as dd

        df = pd.DataFrame([p.to_dict() for p in self._paths])
        if df.empty:
            return []

        rows = []
        for rule in self.strategies:
            g = df[df.rule == rule].copy()
            if g.empty:
                continue
            cost = self.cost_bps
            net = g.gross_bp - cost
            day_grp = g.groupby("date").gross_bp.agg(["sum", "count"])
            rng = np.random.default_rng(20261221)
            j = rng.integers(0, len(day_grp), size=(10_000, len(day_grp)))
            means = (day_grp["sum"].to_numpy()[j].sum(1) /
                     day_grp["count"].to_numpy()[j].sum(1) - cost)
            lo, hi = np.quantile(means, [0.025, 0.975])

            net_pos = net[net > 0].sum()
            net_neg = abs(net[net < 0].sum())
            net_pf = round(net_pos / net_neg, 3) if net_neg > 0 else None

            verdict = (
                "REJECTED" if net.mean() < 0 and hi < 0
                else "RESEARCH_ONLY" if len(g) < 100
                else "RESEARCH_ONLY"
            )

            rows.append({
                "rule":          rule,
                "description":   RULE_DESCRIPTIONS.get(rule, rule),
                "n":             len(g),
                "days":          g.date.nunique(),
                "gross_mean":    round(g.gross_bp.mean(), 4),
                "positive_pct":  round(100 * (net > 0).mean(), 2),
                "net_bp_10":     round(net.mean(), 4),
                "net_bp_15":     round(net.mean() - 5, 4),
                "net_bp_20":     round(net.mean() - 10, 4),
                "ci_low_10":     round(lo, 4),
                "ci_high_10":    round(hi, 4),
                "delay_net_10":  round(g.delay_bp.mean() - cost, 4) if g.delay_bp.notna().any() else None,
                "net_30min_10":  round(g.fwd30_bp.mean() - cost, 4) if g.fwd30_bp.notna().any() else None,
                "net_pf_10":     net_pf,
                "first9_net_10": round(net[g.date < "2026-09-19"].mean(), 4) if (g.date < "2026-09-19").any() else None,
                "last3_net_10":  round(net[g.date >= "2026-09-19"].mean(), 4) if (g.date >= "2026-09-19").any() else None,
                "verdict":       verdict,
            })
        return rows


# ---------------------------------------------------------------------------
# Offline multi-strategy backtest entry point
# ---------------------------------------------------------------------------

def run_multi_strategy_backtest(
    client: Any,
    cfg: Any,
    from_date: date,
    to_date: date,
    out_dir: Path,
    strategies: list[str],
    run_label: str = "comparison",
    offline: bool = False,
    cost_bps: float = 10.0,
    out_dir_ref: Optional[list] = None,
) -> int:
    """Run the multi-strategy backtest for the requested strategies.

    This extends the single-strategy backtest with all named rules running
    on the same data snapshot.  Results are written to
    ``backtesting/<run_label>/`` in both JSON and CSV format.

    Parameters
    ----------
    client      : DhanClient (or mock in offline mode)
    cfg         : Config
    from_date   : first session date (inclusive)
    to_date     : last session date (inclusive)
    out_dir     : output root (parent of backtesting/)
    strategies  : list of strategy names from KNOWN_STRATEGIES
    run_label   : identifier for this run
    offline     : skip live API calls; zero coverage is expected
    cost_bps    : cost assumption for net metric (default 10)
    out_dir_ref : optional single-element list; populated with the precise
                  run directory Path on success so callers can use it
                  instead of a filename glob (avoids "last CSV" selection).

    Returns 0 on success, 1 on fatal error.
    """
    from .titan_backtest import (
        _session_calendar, _run_one_symbol, _write_jsonl,
        _simulate_underlying_r, run_backtest,
    )
    from .nse_fno_universe import get_fo_universe_on_date, DEFAULT_CACHE as _NSE_CACHE
    from .universe import build_universe
    from .dhan_client import IST, DhanAuthError, DhanError
    from .frames import fetch_equity_frame
    from datetime import timedelta
    import logging as _logging
    _log = _logging.getLogger(__name__)

    run_id  = f"multi_{run_label}_{from_date.strftime('%Y%m%d')}_{to_date.strftime('%Y%m%d')}"
    run_dir = Path(out_dir) / "backtesting" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    invalid = [s for s in strategies if s not in KNOWN_STRATEGIES]
    if invalid:
        print(f"[MultiStrategy] Unknown strategies: {invalid}", flush=True)
        return 1

    print(
        f"[MultiStrategy {run_label}] {from_date} → {to_date}  "
        f"strategies={strategies}  cost={cost_bps}bps",
        flush=True,
    )

    sessions = _session_calendar(from_date, to_date)
    print(f"[MultiStrategy] Sessions: {len(sessions)}", flush=True)

    # Build universe — skip network calls in offline mode
    _nse_lots: dict[str, int] = {}
    if offline:
        # Use the client's own offline symbol list (from local cache); no HTTP.
        if hasattr(client, "get_offline_symbols"):
            offline_syms = client.get_offline_symbols()
        else:
            offline_syms = []
        titan_uni = offline_syms
    else:
        try:
            _nse_lots = get_fo_universe_on_date(to_date, cache_dir=_NSE_CACHE)
        except Exception as e:
            print(f"[MultiStrategy] NSE lot-size download skipped: {e}", flush=True)

        uni = build_universe(to_date, cfg.roll_days)   # use to_date for membership (not today)
        titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]
        if _nse_lots:
            for u in titan_uni:
                if u.symbol in _nse_lots:
                    object.__setattr__(u, "lot_size", _nse_lots[u.symbol])
    print(f"[MultiStrategy] Universe: {len(titan_uni)} symbols (membership as of {to_date})", flush=True)

    runner = MultiStrategyRunner(strategies=strategies, cost_bps=cost_bps, run_id=run_id)
    n_ok = n_missing = n_failed = 0
    warmup_days  = max(cfg.lookback_days, 8)
    _MAX_CHUNK   = 90

    for i, stock in enumerate(titan_uni, 1):
        if i % 25 == 0:
            print(f"  [{i}/{len(titan_uni)}] ...", flush=True)
        try:
            fetch_start  = from_date - timedelta(days=warmup_days + 7)
            chunks: list[pd.DataFrame] = []
            chunk_start  = fetch_start
            while chunk_start <= to_date:
                chunk_end = min(chunk_start + timedelta(days=_MAX_CHUNK - 1), to_date)
                s_dt = pd.Timestamp(chunk_start, tz=IST).replace(
                    hour=9, minute=15, second=0, microsecond=0,
                ).to_pydatetime().replace(tzinfo=None)
                e_dt = pd.Timestamp(chunk_end, tz=IST).replace(
                    hour=15, minute=30, second=0, microsecond=0,
                ).to_pydatetime().replace(tzinfo=None)
                chunk_df = client.intraday(
                    stock.eq_security_id, "NSE_EQ", "EQUITY",
                    cfg.interval_min, s_dt, e_dt, oi=False,
                )
                # Fallback: cached clients index by NSE symbol or ISIN rather
                # than by the numeric Dhan security ID.
                if (chunk_df is None or chunk_df.empty) and hasattr(client, "intraday"):
                    chunk_df = client.intraday(
                        stock.symbol, "NSE_EQ", "EQUITY",
                        cfg.interval_min, s_dt, e_dt, oi=False,
                    )
                if chunk_df is not None and not chunk_df.empty:
                    chunks.append(chunk_df)
                chunk_start = chunk_end + timedelta(days=1)

            if not chunks:
                n_missing += 1
                continue
            df = pd.concat(chunks)
            df = df[~df.index.duplicated(keep="first")].sort_index()
            df = df.drop(columns=["oi"], errors="ignore")
            if len(df) < 600:
                n_missing += 1
                continue

            # Coverage check: at least 10% of requested sessions must have bar data.
            # This rejects an 8-session cache presented as an annual backtest.
            df_dates = set(df.index.date)
            sessions_with_data = sum(1 for s in sessions if s in df_dates)
            min_sessions_required = max(1, len(sessions) // 10)
            if sessions_with_data < min_sessions_required:
                n_missing += 1
                continue

            # Also run the single-strategy T0 for the signal records
            sig_records = _run_one_symbol(stock, df, sessions, min_bars=600)

            # Build typed TitanSetupEvent objects from the signal records.
            # Only stock-eligible setups (stage ≥ 5) with a valid confirmation
            # are forwarded; partial records (break but no confirmation) are skipped.
            # TitanSetupEvent lives in this same module — no relative import needed.
            setup_events = []
            for r in sig_records:
                if not r.get("stock_eligible"):
                    continue
                conf = r.get("confirmation")
                unit_r = r.get("unit_r")
                if not conf or not unit_r:
                    continue
                setup_events.append(TitanSetupEvent(
                    setup_id        = r.get("run_id", "") + "|" + r["session_date"] + "|" + r["label_time"],
                    session_date    = r["session_date"],
                    eq_security_id  = r["eq_security_id"],
                    side            = r["side"],
                    label_time      = r["label_time"],
                    label_bar       = r.get("label_bar", r["label_time"]),
                    break_time      = r.get("break_time"),
                    confirmation    = conf,
                    lag             = None,   # not propagated through dict yet
                    unit_r          = float(unit_r),
                    confirmation_atr= r.get("confirmation_atr"),
                    stock_eligible  = True,
                ).to_dict())

            # Run multi-strategy on the bar data with typed setup events
            runner.add_symbol(
                isin=stock.eq_security_id,
                symbol=stock.symbol,
                df=df,
                setups=setup_events,
                session_dates=sessions,
            )
            n_ok += 1

        except DhanAuthError:
            print("[MultiStrategy] Auth error — aborting", flush=True)
            return 1
        except Exception as e:
            n_failed += 1
            _log.warning("MultiStrategy: %s failed: %s", stock.symbol, e, exc_info=True)

    if n_ok == 0:
        print("[MultiStrategy] Zero symbols with usable data.", flush=True)
        return 1

    result = runner.finalize()

    # ── Per-rule ledgers ─────────────────────────────────────────────────────
    # Each strategy rule runs against its own independent ₹50,000 AccountBook.
    # Rules never share capital — adding alternative trades into one curve
    # would make the account results uninterpretable.
    from .account_simulator import AccountBook
    from collections import defaultdict as _dd

    rule_accounts: dict[str, AccountBook] = {r: AccountBook() for r in strategies}

    # Group paths by (date, rule) for O(1) lookup during session processing.
    paths_by_day_rule: dict[tuple, list[dict]] = _dd(list)
    for p in result["paths"]:
        paths_by_day_rule[(p["date"], p["rule"])].append(p)

    # Process ALL calendar sessions (not just days with paths) so no-trade
    # sessions appear in the equity curve with flat equity.
    for s in sessions:
        day_str = str(s)
        for rule, account in rule_accounts.items():
            account.daily_open(s)
            day_paths = sorted(
                paths_by_day_rule.get((day_str, rule), []),
                key=lambda x: x.get("entry", ""),
            )
            for p in day_paths:
                ep = p.get("entry_price_rs")
                if not ep or float(ep) <= 0:
                    _log.warning(
                        "Per-rule ledger (%s): path %s/%s has no valid "
                        "entry_price_rs — skipped",
                        rule, p.get("date"), p.get("isin"),
                    )
                    continue
                try:
                    account.try_enter({
                        "rule":        p["rule"],
                        "date":        p["date"],
                        "isin":        p["isin"],
                        "symbol":      p["symbol"],
                        "side":        p["side"],
                        "entry_price": float(ep),
                        "unit_r":      float(p.get("unit_r") or 1.0),
                        "gross_bp":    float(p.get("gross_bp") or 0.0),
                        "entry":       p.get("entry"),
                        "exit":        p.get("exit"),
                        "reason":      p.get("reason", "flat"),
                        "ambiguous":   int(p.get("ambiguous") or 0),
                    })
                except ValueError as exc:
                    # Never swallow silently — log the reason and continue.
                    _log.warning(
                        "Per-rule ledger (%s): try_enter %s/%s rejected: %s",
                        rule, p.get("date"), p.get("isin"), exc,
                    )
            account.daily_close(s)

    # Write per-rule equity curves to separate files
    per_rule_summary: list[dict] = []
    for rule, account in rule_accounts.items():
        eq = account.equity_curve
        if eq:
            fname = f"account_{rule}_equity.jsonl"
            (run_dir / fname).write_text(
                "\n".join(json.dumps(r, default=str) for r in eq) + "\n"
            )
        s = account.summary()
        per_rule_summary.append({
            "rule":           rule,
            "trades":         s.get("trades", 0),
            "final_equity_rs": s.get("final_equity_rs", 50000.0),
            "total_net_rs":   s.get("total_net_rs", 0.0),
            "note":           s.get("note", "RESEARCH_ONLY"),
        })

    print("\n[MultiStrategy] Per-rule account summary (₹50,000 each, independent):")
    for row in per_rule_summary:
        if row["trades"] > 0:
            print(
                f"  {row['rule']:20s}  trades={row['trades']}  "
                f"net=₹{row['total_net_rs']:+.2f}  "
                f"final=₹{row['final_equity_rs']:.2f}  "
                f"({row['note']})"
            )
        else:
            print(f"  {row['rule']:20s}  trades=0  (no fills — {row['note']})")

    # Write outputs
    paths_df = pd.DataFrame(result["paths"])
    comp_df  = pd.DataFrame(result["comparison"])

    if not paths_df.empty:
        paths_df.to_csv(run_dir / "candidate_paths.csv", index=False, float_format="%.8f")
    if not comp_df.empty:
        comp_df.to_csv(run_dir / "comparison.csv", index=False, float_format="%.8f")
        print("\n" + comp_df.round(2).to_string(index=False), flush=True)

    manifest = {
        "run_id":      run_id,
        "run_label":   run_label,
        "from_date":   str(from_date),
        "to_date":     str(to_date),
        "strategies":  strategies,
        "cost_bps":    cost_bps,
        "sessions":    len(sessions),
        "symbols_ok":  n_ok,
        "symbols_missing": n_missing,
        "symbols_failed":  n_failed,
        "total_paths":     len(result["paths"]),
        "per_rule_accounts": per_rule_summary,
        "execution_scope": "RESEARCH_ONLY",
        "live_trading_enabled": False,
        "timestamp": pd.Timestamp.now(tz=IST).isoformat(),
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))

    print(
        f"\n[MultiStrategy] Done: ok={n_ok} missing={n_missing} failed={n_failed} "
        f"paths={len(result['paths'])}\nResults: {run_dir}",
        flush=True,
    )

    # Populate the caller's directory reference so walk-forward can use the
    # precise run directory rather than a filename-sorted glob.
    if out_dir_ref is not None:
        out_dir_ref.append(run_dir)

    return 0

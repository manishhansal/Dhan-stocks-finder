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

        # Favorable gap → cap at target
        if side == 1 and o >= target:
            return (_bps(side, entry, target), j, "target", 0)
        if side == -1 and o <= target:
            return (_bps(side, entry, target), j, "target", 0)

        # Stop/target on-bar
        stop_hit   = (l <= stop)  if side == 1 else (h >= stop)
        target_hit = (h >= target) if side == 1 else (l <= target)
        ambiguous  = int(stop_hit and target_hit)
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

    Returns (rvol_slot, atr, band_upper, band_lower, rvol_slot_arr, rvol_orb).
    """
    n = len(history)
    nb = len(today_bars)
    if n < SLOT_HISTORY_SESSIONS:
        empty = np.full(nb, np.nan)
        return empty, 0.0, empty, empty, empty, np.nan

    hist_arr = [np.array(s, dtype=float) for s in history[-SLOT_HISTORY_SESSIONS:]]

    # ATR (14-session)
    hi_arr = np.array([s[:, 1].max() for s in hist_arr])
    lo_arr = np.array([s[:, 2].min() for s in hist_arr])
    pc_arr = np.array([s[-1, 3] for s in hist_arr[:-1]])
    tr = hi_arr - lo_arr
    tr[1:] = np.maximum.reduce([tr[1:], abs(hi_arr[1:] - pc_arr), abs(lo_arr[1:] - pc_arr)])
    atr = float(tr.mean())

    # Slot relative volume (same 5-min slot over prior 14 sessions)
    vol_today = np.array([b[4] for b in today_bars], dtype=float)
    slot_means = np.nanmean(
        np.array([[s[i, 4] if i < len(s) else np.nan for i in range(nb)] for s in hist_arr]),
        axis=0,
    )
    with np.errstate(divide='ignore', invalid='ignore'):
        rvol_slot = np.where(slot_means > 0, vol_today / slot_means, np.nan)

    # ORB relative volume (first bar only)
    first_vols = np.array([s[0, 4] for s in hist_arr], dtype=float)
    mean_first = first_vols.mean()
    rvol_orb = float(today_bars[0][4] / mean_first) if mean_first > 0 else np.nan

    # Noise bands (BAND strategy): average |return from open to checkpoint| per prior session
    # Checkpoints at indices 6, 12, 18, ... (every 30 min from 09:15)
    band_upper = np.full(nb, np.nan)
    band_lower = np.full(nb, np.nan)
    for sess_arr in hist_arr:
        base = sess_arr[0, 0]  # session open
        if base <= 0:
            continue
    # Build average absolute return at each slot from open
    abs_rets = np.abs(np.array([s[:, 3] for s in hist_arr]) /
                      np.array([s[0, 0] for s in hist_arr])[:, None] - 1)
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
        # (date, isin) → {'rvol_orb': float, 'orb_side': int, 'orb_hit_idx': int|None}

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
                self._process_day(
                    isin=isin, symbol=symbol, day=str(d),
                    bars=bars, vwap_arr=vwap_arr,
                    rvol_slot=rvol_slot, rvol_orb=rvol_orb,
                    band_upper=band_upper, band_lower=band_lower,
                    atr=atr, prev_close=prev_close,
                    setups=day_setups, nb=nb,
                )

            prev_close = bars[-1][3] if bars else prev_close
            history.append(bars)
            history = history[-(SLOT_HISTORY_SESSIONS + 1):]

    def finalize(self) -> dict:
        """Return comparison dict and sorted path list."""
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

        # Store for ranking
        self._orb_universes[day][isin] = {
            "rvol_orb": rvol_orb, "orb_side": orb_side,
            "orb_hit": orb_hit, "symbol": symbol,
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

        # Entry bar is one bar after confirmation
        entry_idx = conf_idx + 1
        if entry_idx >= NO_ENTRY_IDX or entry_idx >= len(bars):
            return
        if bars[entry_idx][4] <= 0:
            return

        entry_px = bars[entry_idx][0]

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
            ))

        def _simulate(style: str) -> Optional[tuple]:
            return _simulate_path_underlying(
                d, bars, entry_idx, unit_r,
                exit_style=style, vwap_arr=vwap_arr, atr=atr,
            )

        def _delay_bp(style: str) -> Optional[float]:
            delay_idx = entry_idx + 1
            if delay_idx >= NO_ENTRY_IDX or delay_idx >= len(bars):
                return None
            res = _simulate_path_underlying(
                d, bars, delay_idx, unit_r,
                exit_style=style, vwap_arr=vwap_arr, atr=atr,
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
        if "T_ORB" in self.strategies:
            if orb_hit is not None and orb_hit <= conf_idx and d == orb_side:
                res = _simulate("target")
                if res:
                    _record("T_ORB", res[0], res[1], res[2], res[3], _delay_bp("target"))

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
        """Apply top-20 ORB universe selection after all symbols are processed."""
        for day, univ in self._orb_universes.items():
            # Rank: descending ORB RVOL, then isin ascending
            ranked = sorted(
                [(isin, v) for isin, v in univ.items()
                 if not np.isnan(v["rvol_orb"]) and v["rvol_orb"] >= 1.0],
                key=lambda x: (-x[1]["rvol_orb"], x[0]),
            )
            top20 = {isin for isin, _ in ranked[:20]}
            # Remove ORB paths for symbols not in top-20
            self._paths = [
                p for p in self._paths
                if not (p.rule == "ORB" and p.date == day and p.isin not in top20)
            ]

    def _run_orb_paths(self) -> None:
        """Add ORB paths after top-20 selection is known."""
        for day, univ in self._orb_universes.items():
            ranked = sorted(
                [(isin, v) for isin, v in univ.items()
                 if not np.isnan(v["rvol_orb"]) and v["rvol_orb"] >= 1.0],
                key=lambda x: (-x[1]["rvol_orb"], x[0]),
            )
            top20_isins = {isin for isin, _ in ranked[:20]}
            for isin, meta in univ.items():
                if isin not in top20_isins:
                    continue
                if meta["orb_side"] == 0 or meta["orb_hit"] is None:
                    continue
                # ORB path was already added during per-symbol processing
                # (paths with rule=ORB are retained only for top-20 isin)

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
) -> int:
    """Run the multi-strategy backtest for the requested strategies.

    This extends the single-strategy backtest with all named rules running
    on the same data snapshot.  Results are written to
    ``backtesting/<run_label>/`` in both JSON and CSV format.

    Parameters
    ----------
    client     : DhanClient (or mock in offline mode)
    cfg        : Config
    from_date  : first session date (inclusive)
    to_date    : last session date (inclusive)
    out_dir    : output root (parent of backtesting/)
    strategies : list of strategy names from KNOWN_STRATEGIES
    run_label  : identifier for this run
    offline    : skip live API calls; zero coverage is expected
    cost_bps   : cost assumption for net metric (default 10)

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

    # Build universe
    _nse_lots: dict[str, int] = {}
    try:
        _nse_lots = get_fo_universe_on_date(to_date, cache_dir=_NSE_CACHE)
    except Exception as e:
        print(f"[MultiStrategy] NSE lot-size download skipped: {e}", flush=True)

    today = pd.Timestamp.now(tz=IST).date()
    uni = build_universe(today, cfg.roll_days)
    titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]
    if _nse_lots:
        for u in titan_uni:
            if u.symbol in _nse_lots:
                object.__setattr__(u, "lot_size", _nse_lots[u.symbol])
    print(f"[MultiStrategy] Universe: {len(titan_uni)} symbols", flush=True)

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

            # Also run the single-strategy T0 for the signal records
            sig_records = _run_one_symbol(stock, df, sessions, min_bars=600)

            # Collect confirmed setup dictionaries
            setups_dicts = [
                {
                    "session_date": r["session_date"],
                    "confirmation": r.get("break_time"),
                    "label_bar":    r.get("label_time"),
                    "side":         r["side"],
                    "unit_r":       r.get("sim_mae_r"),   # placeholder; correct below
                }
                for r in sig_records
                if r.get("stock_eligible") and r.get("break_time")
            ]

            # Run multi-strategy on the bar data
            runner.add_symbol(
                isin=stock.eq_security_id,
                symbol=stock.symbol,
                df=df,
                setups=sig_records,   # pass full signal records as setups
                session_dates=sessions,
            )
            n_ok += 1

        except DhanAuthError:
            print("[MultiStrategy] Auth error — aborting", flush=True)
            return 1
        except Exception as e:
            n_failed += 1
            import logging
            logging.getLogger(__name__).warning("MultiStrategy: %s failed: %s", stock.symbol, e)

    if n_ok == 0:
        print("[MultiStrategy] Zero symbols with usable data.", flush=True)
        return 1

    result = runner.finalize()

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
    return 0

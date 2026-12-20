# -*- coding: utf-8 -*-
"""TITAN Order Flow Momentum Pro — stateful bar-by-bar engine for NSE 5-min cash equity.

Port of TITAN_V2.pine (strict confirmations, T+1/T+2 follow-up, V2 quality filters).
One TitanSymbolEngine per symbol; processes closed bars in chronological order.

Design constraints:
- Deterministic: same bars + state → same output every time.
- Side-effect-free per bar: each update() call returns a snapshot; original state unchanged.
- No future-bar leakage: indicators use only past or same-bar data.
- Paper-only: execution_scope=PAPER_ONLY on every output record.

Setup ID derivation (stable across process restarts / mode changes):
    TITAN_FO_5M|{YYYYMMDD}|NSE_EQ|{eq_security_id}|{BUY|SELL}|{bar_open_epoch_ms}
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

from .dhan_client import IST

# ── Strategy identity ─────────────────────────────────────────────────────────
STRATEGY_ID = "TITAN_FO_5M"
STRATEGY_VERSION = "2.0"
EXECUTION_SCOPE = "PAPER_ONLY"

# ── Default parameters (match TITAN V2 Pine defaults) ─────────────────────────
_DEFAULTS: dict = dict(
    # TITAN signal engine
    fast_len=8, slow_len=21, zl_len=13,
    atr_len=14, rsi_len=7, vol_len=20, break_len=3,
    min_rvol=1.2, min_pressure=0.20,
    sl_mult=1.2, max_risk_atr=2.5, target_rr=2.5,
    trail_start=1.0, trail_atr=1.3,
    max_extension=3.5, cooldown_bars=2,
    use_vwap=True, use_orb=True, use_volume=True, use_chop=True,
    signal_mode="Balanced",  # Balanced → score >= 75, strong >= 90

    # V2 confirmation filter
    buffer_atr=0.10,          # breakout buffer as fraction of signal ATR
    quality_vol=1.50,         # minimum signal RVOL
    follow_vol=1.50,          # minimum confirmation RVOL
    pressure_floor=0.30,      # minimum |pressure| on signal bar
    min_location=0.667,       # close location in trade direction
    adx_len=14,               # DMI/ADX length
    adx_floor=25.0,           # ADX threshold
    adx_established=30.0,     # ADX needed for stable ATR acceptance
    stable_pct=2.0,           # ATR stability tolerance %
    vwap_cap=2.0,             # max VWAP distance in ATR
    min_room=2.0,             # minimum room in R
    pivot_depth=50,           # swing pivot lookback bars

    # Signal level basis
    basis="High / Low",       # "High / Low" | "Close"
)

_MODE_REQ = {"Aggressive": 65, "Balanced": 75, "Conservative": 85}
_MODE_EARLY = {"Aggressive": 45, "Balanced": 55, "Conservative": 65}


# ── Low-level indicator helpers ───────────────────────────────────────────────

def _rma(prev: float | None, value: float, n: int) -> float:
    """Wilder's Relative Moving Average (Pine: ta.rma)."""
    alpha = 1.0 / n
    if prev is None or math.isnan(prev):
        return value
    return prev * (1.0 - alpha) + value * alpha


def _ema_update(prev: float | None, value: float, n: int) -> float:
    """Standard EMA with alpha = 2/(n+1)."""
    alpha = 2.0 / (n + 1.0)
    if prev is None or math.isnan(prev):
        return value
    return prev * (1.0 - alpha) + value * alpha


def _safe(x: float | None, default: float = 0.0) -> float:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return default
    return x


# ── Setup ID ─────────────────────────────────────────────────────────────────

def make_setup_id(session_date: date, eq_security_id: str, side: str,
                  bar_open_ms: int) -> str:
    """Deterministic setup ID independent of strike, process or mode."""
    raw = f"{STRATEGY_ID}|{session_date.strftime('%Y%m%d')}|NSE_EQ|{eq_security_id}|{side}|{bar_open_ms}"
    return raw


# ── Immutable bar snapshot types ──────────────────────────────────────────────

@dataclass
class TitanBarResult:
    """What the engine computed for one closed bar."""
    bar_open_ms: int
    bar_time: pd.Timestamp      # bar open time (IST)
    close: float
    high: float
    low: float
    open: float
    volume: float

    # Indicators
    atr: float
    rsi: float
    rvol: float
    vwap: float | None
    adx: float
    plus_di: float
    minus_di: float
    ema_fast: float | None
    ema_slow: float | None
    zlema: float | None
    flow_pressure: float
    cum_delta: float

    # Signals
    bull_score: int
    bear_score: int
    buy_signal: bool          # score >= required AND all entry filters
    sell_signal: bool
    strong_buy: bool          # buy AND score >= 90
    strong_sell: bool         # sell AND score >= 90

    # Position state at END of bar (after exits + potential new entry)
    trade_side: int           # 0=flat, 1=long, -1=short
    entry_price: float | None
    stop_price: float | None
    target_price: float | None
    initial_risk: float | None
    entry_bar_index: int      # -1 if flat

    # Session state
    is_session: bool
    market_minute: int
    session_date: date

    # Initial quality flags (for setup tracking)
    initial_quality: bool     # rvol>=1.5 and |pressure|>=0.3 and vwap_dist<=2.0 ATR
    direction: int            # 0 | 1 | -1 from initial_quality filtered strong signal

    # 15m bias
    bias15: int               # 1 | -1 | 0
    bias15_valid: bool

    # ── Parity-export fields (bar trace for check_parity.py) ─────────────────
    # Risk gate booleans — symmetric for bull and bear
    bull_risk_pass: bool = False
    bear_risk_pass: bool = False
    bull_risk: float = 0.0        # close - bull_stop (long risk in price units)
    bear_risk: float = 0.0        # bear_stop - close (short risk in price units)
    risk_cap: float = 0.0         # atr * max_risk_atr (maximum allowed risk)
    # VWAP distance (abs(close - vwap) / atr)
    vwap_dist: float = 0.0
    # Individual signal gates (all needed for bar trace)
    vwap_bull: bool = False
    vwap_bear: bool = False
    vol_exp: bool = False         # relativeVolume >= min_rvol
    early_bull: bool = False
    early_bear: bool = False
    bull_pres: bool = False
    bear_pres: bool = False
    bull_trig: bool = False
    bear_trig: bool = False
    flat_position: bool = True
    cooldown_ok: bool = True
    common_pass: bool = False
    volume_pass: bool = False
    flip_count: int = 0


@dataclass
class TitanFollowUp:
    """T+1 or T+2 follow-up result for one setup."""
    lag: int                  # 1 or 2
    bar_time: pd.Timestamp
    close: float
    high: float
    low: float
    open_time: pd.Timestamp   # bar open time
    bar_open_ms: int

    # Stage progression
    raw_break: bool           # C strictly beyond signal level + buffer
    stage: int                # -1=no follow yet, 0=no break, 1=break only, 2..6=progressively passing

    # V2 gate results
    atr_ok: bool
    dmi_ok: bool
    vwap_ok: bool
    trend15_ok: bool
    rvol_ok: bool
    location_ok: bool
    titan_state_ok: bool      # original TITAN position still open with same entry

    # Numeric evidence
    atr_now: float
    atr_before: float
    adx: float
    adx_prev: float
    plus_di: float
    minus_di: float
    vwap: float | None
    rvol: float
    location: float

    # Risk calculation (for stage 5+)
    stop_distance: float | None
    room: float | None
    r_ratio: float | None
    reference_risk_rs: float | None   # Pine V2 estimate: stopDist * 0.5 * lot + 100

    # Gate failure lists (for display / debug)
    state_fail: list[str]
    follow_fail: list[str]
    room_fail: list[str]
    risk_fail: list[str]

    strict: bool              # True = all stage gates passed through strict V2

    # ── Parity-export fields ──────────────────────────────────────────────────
    # vwap_dist = abs(close - vwap) / atr at follow-up bar (matches 'distance' field)
    vwap_dist: float = 0.0
    # signal direction (+1 = BUY, -1 = SELL)
    direction: int = 0
    # buffered field (whether break meets buffer threshold)
    buffered: bool = False


@dataclass
class TitanSetup:
    """One strong signal and its follow-up tracking."""
    setup_id: str
    session_date: date
    eq_security_id: str
    symbol: str
    side: str                 # "BUY" | "SELL"
    side_int: int             # +1 | -1

    # Label bar data
    label_bar_open_ms: int
    label_bar_time: pd.Timestamp
    signal_high: float        # label bar high
    signal_low: float         # label bar low
    signal_close: float
    signal_level: float       # high for BUY, low for SELL (or close if basis=Close)
    score: int
    atr: float
    pressure: float
    rvol: float
    vwap_distance_atr: float  # |close - vwap| / atr at signal bar
    initial_target: float     # entryPrice + initialRisk * targetRR

    # Strategy version and config snapshot
    strategy_version: str = STRATEGY_VERSION
    execution_scope: str = EXECUTION_SCOPE

    # Initial quality passed (rvol >= 1.5, pressure >= 0.3, vwap_dist <= 2.0)
    # If False, only stage 0/1 (raw break) are reachable; stages 2+ require this.
    init_quality_passed: bool = True

    # Follow-up results (populated as follow-up bars are processed)
    t1: TitanFollowUp | None = None
    t2: TitanFollowUp | None = None

    # First raw break info
    first_break_time: pd.Timestamp | None = None
    first_break_close: float | None = None

    # First strict pass info
    first_strict_time: pd.Timestamp | None = None
    first_strict_close: float | None = None

    # Window still open flags
    window_open: bool = True  # True until both T+1 and T+2 have been processed
    expired: bool = False     # True if window closed without a strict pass

    # Highest stage reached
    stage: int = -1

    # Additional rejection/diagnostic info
    signal_fail: list[str] = field(default_factory=list)  # initial quality failures


# ── TITAN Bar Processor State ─────────────────────────────────────────────────

class TitanSymbolEngine:
    """Stateful bar-by-bar TITAN processor for one stock symbol.

    Usage::
        engine = TitanSymbolEngine(eq_security_id, symbol, tick)
        for bar in bars:
            result = engine.update(bar)
        setups = engine.setups   # list of TitanSetup
    """

    def __init__(self, eq_security_id: str, symbol: str, tick: float = 0.05,
                 cfg: dict | None = None) -> None:
        self.eq_security_id = eq_security_id
        self.symbol = symbol
        self.tick = max(tick, 1e-9)
        self.cfg = {**_DEFAULTS, **(cfg or {})}

        # ── Pine "var" state variables ────────────────────────────────────────
        # EMA state (seeded across sessions — reset only on cold start)
        self._ema_fast: float | None = None
        self._ema_slow: float | None = None
        self._zlema: float | None = None
        self._vel_ema: float | None = None   # EMA(velocity, 3)
        self._delta_ema: float | None = None # EMA(estimatedDelta, 3)
        self._cvd_ema: float | None = None   # EMA(cumulativeDelta, 5)

        # Wilder RMA state for ATR, DMI
        self._atr_rma: float | None = None
        self._plus_dm_rma: float | None = None
        self._minus_dm_rma: float | None = None
        self._adx_rma: float | None = None
        self._adx_last: float | None = None   # ADX from the previous bar (for follow-up dmi_ok check)
        self._rsi_ag: float | None = None   # Wilder avg gain
        self._rsi_al: float | None = None   # Wilder avg loss

        # Session accumulators (reset each new session)
        self._session_pv: float = 0.0
        self._session_vol: float = 0.0
        self._cum_delta: float = 0.0
        self._flip_count: int = 0
        self._last_vwap_side: int = 0
        self._opening_high: float | None = None
        self._opening_low: float | None = None
        self._today_high: float | None = None
        self._today_low: float | None = None
        self._prior_day_high: float | None = None
        self._prior_day_low: float | None = None
        # Rolling flip count buffer (5 entries for Pine's 5-bar rolling window)
        self._flip_count_history: list[int] = []  # cumulative flip counts per session bar

        # 15-minute bias state (seeded across sessions)
        self._fast15: float | None = None
        self._slow15: float | None = None
        self._samples15: int = 0
        self._last_bucket15: int | None = None  # epoch_ms of last completed bucket
        self._bias15: int = 0

        # TITAN position state (session-scoped via manual session reset)
        self._trade_side: int = 0
        self._entry_price: float | None = None
        self._stop_price: float | None = None
        self._target_price: float | None = None
        self._initial_risk: float | None = None
        self._high_water: float | None = None
        self._low_water: float | None = None
        self._entry_bar: int = -1
        self._last_exit_bar: int = -100000

        # Tracking
        self._bar_index: int = 0
        self._last_session: date | None = None
        self._session_date: date | None = None

        # Rolling buffers for lookbacks
        self._close_buf: list[float] = []  # most recent closes (oldest first)
        self._high_buf: list[float] = []
        self._low_buf: list[float] = []
        self._vol_buf: list[float] = []    # for SMA(vol, vol_len)
        self._atr_buf: list[float] = []    # recent ATR values for DMI
        self._vwap_buf: list[float] = []   # recent VWAPs for slope check

        # Volume SMA state
        self._vol_sma: float | None = None
        self._vol_sma_prev: float | None = None  # SMA[1] for rvol calc

        # Setup tracking
        self.setups: list[TitanSetup] = []
        self._pending_setups: list[TitanSetup] = []  # setups still awaiting T+1 or T+2

        # State tracking variables for follow-up (Pine "var" in f_titan)
        self._last_side: int = 0
        self._last_slot: int = 0
        self._last_lag: int = 1
        self._last_score: int = 90
        self._signal_bar: int = -1
        self._last_level: float | None = None
        self._last_fill: float | None = None
        self._last_rr: float = 0.0
        self._last_loss: float = 0.0

    # ── Public interface ──────────────────────────────────────────────────────

    def update(self, bar: dict) -> TitanBarResult:
        """Process one closed 5-minute bar.

        Parameters
        ----------
        bar : dict
            Keys: open_epoch_ms (int), open, high, low, close, volume (all float).
        """
        return self._process_bar(bar)

    def reset_session(self) -> None:
        """Force a session reset (used for testing)."""
        self._do_session_reset()

    # ── Core bar processing ───────────────────────────────────────────────────

    def _process_bar(self, bar: dict) -> TitanBarResult:
        cfg = self.cfg
        ms = int(bar["open_epoch_ms"])
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        c = float(bar["close"])
        v = max(0.0, float(bar.get("volume") or 0.0))
        tick = self.tick

        # Derive bar time (IST) and session info
        bar_ts = pd.Timestamp(ms, unit="ms", tz="UTC").tz_convert(IST)
        bar_date = bar_ts.date()
        mmin = bar_ts.hour * 60 + bar_ts.minute

        in_session = 555 <= mmin < 930
        entry_session = 560 <= mmin < 900
        force_exit = 915 <= mmin < 930
        opening_period = 555 <= mmin < 560   # 09:15–09:20

        # Session detection
        new_session = False
        if in_session:
            if self._last_session is None or bar_date != self._last_session:
                new_session = True

        if new_session:
            self._do_session_reset()
            self._last_session = bar_date
            self._session_date = bar_date

        # Update rolling buffers BEFORE computing indicators (buffer uses all bars)
        self._close_buf.append(c)
        self._high_buf.append(h)
        self._low_buf.append(l)
        self._vol_buf.append(v)
        # Keep buffers bounded (600 bars is plenty, keep the last 650)
        _MAX = 650
        if len(self._close_buf) > _MAX:
            self._close_buf.pop(0)
            self._high_buf.pop(0)
            self._low_buf.pop(0)
            self._vol_buf.pop(0)

        bar_idx = self._bar_index
        self._bar_index += 1

        # ── Basic price metrics ───────────────────────────────────────────────
        bar_span = max(h - l, tick)
        upper_wick = h - max(o, c)
        lower_wick = min(o, c) - l
        upper_ratio = upper_wick / bar_span
        lower_ratio = lower_wick / bar_span
        bull_candle = c > o
        bear_candle = c < o

        # ── True Range ───────────────────────────────────────────────────────
        prev_c = self._close_buf[-2] if len(self._close_buf) >= 2 else c
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))

        # ── Wilder ATR ───────────────────────────────────────────────────────
        atr_len = cfg["atr_len"]
        self._atr_rma = _rma(self._atr_rma, tr, atr_len)
        atr = max(_safe(self._atr_rma, tr), tick)
        self._atr_buf.append(atr)
        if len(self._atr_buf) > 20:
            self._atr_buf.pop(0)

        # ── EMA fast/slow ─────────────────────────────────────────────────────
        self._ema_fast = _ema_update(self._ema_fast, c, cfg["fast_len"])
        self._ema_slow = _ema_update(self._ema_slow, c, cfg["slow_len"])
        ema_fast = _safe(self._ema_fast, c)
        ema_slow = _safe(self._ema_slow, c)

        # ── Zero-lag EMA ──────────────────────────────────────────────────────
        zl_len = cfg["zl_len"]
        lag_len = int(math.floor((zl_len - 1) / 2))
        c_lagged = self._close_buf[-lag_len - 1] if len(self._close_buf) > lag_len else c
        adj_price = c + (c - c_lagged)
        self._zlema = _ema_update(self._zlema, adj_price, zl_len)
        zlema = _safe(self._zlema, c)
        zl_prev = self._close_buf[-2] if len(self._close_buf) >= 2 else c
        # zlSlope = zlema - zlema[1]: track previous zlema
        # We store a previous zlema via a small buffer trick
        if not hasattr(self, "_zlema_prev"):
            self._zlema_prev = zlema
        zl_slope = zlema - self._zlema_prev
        self._zlema_prev = zlema

        # ── Wilder RSI ────────────────────────────────────────────────────────
        rsi_len = cfg["rsi_len"]
        d = c - prev_c
        up_m = max(d, 0.0)
        dn_m = max(-d, 0.0)
        self._rsi_ag = _rma(self._rsi_ag, up_m, rsi_len)
        self._rsi_al = _rma(self._rsi_al, dn_m, rsi_len)
        ag = _safe(self._rsi_ag, up_m)
        al = _safe(self._rsi_al, dn_m)
        rsi = 50.0 if al == 0 else (100.0 - 100.0 / (1.0 + ag / al))

        # ── Session VWAP ──────────────────────────────────────────────────────
        safe_v = max(v, 0.0)
        if in_session:
            hlc3 = (h + l + c) / 3.0
            self._session_pv += hlc3 * safe_v
            self._session_vol += safe_v
        vwap = (self._session_pv / self._session_vol) if self._session_vol > 0 else None
        vwap_bull = vwap is not None and c > vwap
        vwap_bear = vwap is not None and c < vwap
        vwap_dist = abs(c - vwap) / atr if vwap is not None else 0.0

        # Track VWAP for slope check
        self._vwap_buf.append(vwap)
        if len(self._vwap_buf) > 10:
            self._vwap_buf.pop(0)
        prev_vwap = self._vwap_buf[-2] if len(self._vwap_buf) >= 2 else vwap

        # VWAP flip tracking (for the flips < 2 check)
        if in_session:
            now_side = 1 if vwap_bull else (-1 if vwap_bear else 0)
            if now_side != 0:
                if self._last_vwap_side != 0 and self._last_vwap_side != now_side:
                    self._flip_count += 1
                self._last_vwap_side = now_side

        # Approximate the Pine "flips = marketMinute >= 580 and ..." check
        # Pine: flips = mmin >= 580 and contiguous_5m ? flipCount - flipCount[5] : flipCount
        # Store current bar flip count before computing rolling
        if in_session:
            self._flip_count_history.append(self._flip_count)
            if len(self._flip_count_history) > 7:
                self._flip_count_history.pop(0)
        # Rolling 5-bar window active from 09:40 IST (mmin >= 580) with contiguous bars
        if mmin >= 580 and in_session and len(self._flip_count_history) >= 6:
            flips = self._flip_count - self._flip_count_history[-6]
        else:
            flips = self._flip_count
        # Store current market minute for flips_now() helper
        self._last_mmin = mmin

        # ── Relative Volume ───────────────────────────────────────────────────
        vol_len = cfg["vol_len"]
        # Pine: avgVolume = ta.sma(safeVolume, volLen), previousAvgVolume = nz(avgVolume[1], 0)
        # relativeVolume = safeVolume / previousAvgVolume
        # So RVOL uses the SMA from ONE bar ago
        if len(self._vol_buf) >= vol_len + 1:
            # SMA of vol_len bars ending 1 bar ago
            self._vol_sma_prev = sum(self._vol_buf[-(vol_len + 1):-1]) / vol_len
        else:
            self._vol_sma_prev = None
        prev_avg_v = _safe(self._vol_sma_prev, 0.0)
        rvol = (safe_v / prev_avg_v) if prev_avg_v > 0 else 0.0
        vol_exp = rvol >= cfg["min_rvol"]
        vol_available = safe_v > 0 and prev_avg_v > 0

        # ── Estimated Order Flow ──────────────────────────────────────────────
        close_pres = ((c - l) - (h - c)) / bar_span
        body_pres = (c - o) / bar_span
        flow_pres = close_pres * 0.65 + body_pres * 0.35
        est_delta = safe_v * flow_pres

        self._delta_ema = _ema_update(self._delta_ema, est_delta, 3)
        d_ema3 = _safe(self._delta_ema, est_delta)
        bull_pres = flow_pres >= cfg["min_pressure"] and d_ema3 > 0
        bear_pres = flow_pres <= -cfg["min_pressure"] and d_ema3 < 0

        # ── Cumulative Delta (session-scoped) ─────────────────────────────────
        if in_session:
            self._cum_delta += est_delta
        self._cvd_ema = _ema_update(self._cvd_ema, self._cum_delta, 5)
        cvd_ema = _safe(self._cvd_ema, self._cum_delta)
        cvd_bull = self._cum_delta > cvd_ema and est_delta > 0
        cvd_bear = self._cum_delta < cvd_ema and est_delta < 0

        # ── Momentum acceleration ─────────────────────────────────────────────
        vel = (c - prev_c) / atr
        self._vel_ema = _ema_update(self._vel_ema, vel, 3)
        sv = _safe(self._vel_ema, vel)
        if not hasattr(self, "_sv_prev"):
            self._sv_prev = sv
        accel = sv - self._sv_prev
        self._sv_prev = sv
        bull_accel = sv > 0 and accel > 0
        bear_accel = sv < 0 and accel < 0
        bull_mom = rsi > 52 and sv > 0
        bear_mom = rsi < 48 and sv < 0

        # ── Market Structure ──────────────────────────────────────────────────
        blen = cfg["break_len"]
        # priorHigh = highest(high, breakLen)[1] — the highest of the PREVIOUS breakLen highs
        if len(self._high_buf) >= blen + 1:
            prior_high = max(self._high_buf[-(blen + 1):-1])
        elif len(self._high_buf) >= 2:
            prior_high = max(self._high_buf[:-1])
        else:
            prior_high = h
        if len(self._low_buf) >= blen + 1:
            prior_low = min(self._low_buf[-(blen + 1):-1])
        elif len(self._low_buf) >= 2:
            prior_low = min(self._low_buf[:-1])
        else:
            prior_low = l

        bull_brk = c > prior_high and bull_candle
        bear_brk = c < prior_low and bear_candle

        # ── Opening Range ─────────────────────────────────────────────────────
        if opening_period:
            if self._opening_high is None:
                self._opening_high = h
                self._opening_low = l
            else:
                self._opening_high = max(self._opening_high, h)
                self._opening_low = min(self._opening_low, l)

        orb_ready = mmin >= 560 and self._opening_high is not None
        if orb_ready and cfg["use_orb"]:
            prev_c2 = self._close_buf[-2] if len(self._close_buf) >= 2 else c
            orb_bull = c > self._opening_high and prev_c2 <= self._opening_high
            orb_bear = c < self._opening_low and prev_c2 >= self._opening_low
        else:
            orb_bull = orb_bear = False

        # ── Liquidity Sweep + Absorption ──────────────────────────────────────
        bull_sweep = l < prior_low and c > prior_low and bull_candle and lower_ratio >= 0.30
        bear_sweep = h > prior_high and c < prior_high and bear_candle and upper_ratio >= 0.30
        bull_abs = vol_exp and lower_ratio >= 0.40 and close_pres > 0.15
        bear_abs = vol_exp and upper_ratio >= 0.40 and close_pres < -0.15
        bull_rev = (bull_sweep or bull_abs) and c > ema_fast and bull_pres
        bear_rev = (bear_sweep or bear_abs) and c < ema_fast and bear_pres

        # ── Trend + Pullback ──────────────────────────────────────────────────
        bull_trend = ema_fast > ema_slow and c > zlema
        bear_trend = ema_fast < ema_slow and c < zlema
        early_bull = c > ema_fast and c > zlema and zl_slope > 0
        early_bear = c < ema_fast and c < zlema and zl_slope < 0

        prev_c3 = self._close_buf[-2] if len(self._close_buf) >= 2 else c
        prev_h = self._high_buf[-2] if len(self._high_buf) >= 2 else h
        prev_l = self._low_buf[-2] if len(self._low_buf) >= 2 else l
        bull_pb = (bull_trend and l <= ema_fast + atr * 0.15 and
                   c > ema_fast and c > prev_h and bull_pres)
        bear_pb = (bear_trend and h >= ema_fast - atr * 0.15 and
                   c < ema_fast and c < prev_l and bear_pres)

        # ── Anti-Chop + Anti-Chase ─────────────────────────────────────────────
        c3 = self._close_buf[-4] if len(self._close_buf) >= 4 else c
        ema_sep = abs(ema_fast - ema_slow) / atr
        price_move = abs(c - c3) / atr
        trend_ok = ema_sep >= 0.12 or price_move >= 0.8
        ext_ok = not cfg["use_vwap"] or vwap_dist <= cfg["max_extension"]

        # ── Entry Triggers ────────────────────────────────────────────────────
        bull_trig = bull_brk or orb_bull or bull_pb or bull_rev
        bear_trig = bear_brk or orb_bear or bear_pb or bear_rev

        # ── Signal Scoring ────────────────────────────────────────────────────
        bull_sc = (
            (20 if early_bull else 0) +
            (10 if zl_slope > 0 else 0) +
            (10 if vwap_bull else 0) +
            (15 if bull_pres else 0) +
            (10 if cvd_bull else 0) +
            (15 if vol_exp else 0) +
            (10 if bull_mom else 0) +
            (5 if bull_accel else 0) +
            (5 if bull_trig else 0)
        )
        bear_sc = (
            (20 if early_bear else 0) +
            (10 if zl_slope < 0 else 0) +
            (10 if vwap_bear else 0) +
            (15 if bear_pres else 0) +
            (10 if cvd_bear else 0) +
            (15 if vol_exp else 0) +
            (10 if bear_mom else 0) +
            (5 if bear_accel else 0) +
            (5 if bear_trig else 0)
        )
        bull_sc = min(100, max(0, bull_sc))
        bear_sc = min(100, max(0, bear_sc))

        req = _MODE_REQ.get(cfg["signal_mode"], 75)

        # ── Risk filter for entry — symmetric bull and bear gates ─────────────
        # Pine V2: bullRiskPass = bullRisk > 0 and bullRisk <= safeATR * maxRiskATR
        #          bearRiskPass = bearRisk > 0 and bearRisk <= safeATR * maxRiskATR
        # Both gates are applied before opening a position (buySignal and sellSignal).
        # The previous Python port omitted bearRiskPass from sell_sig, causing
        # sell signals to fire 1 bar early on 11 symbols (WAAREEENER → 09:20 not 09:30).
        b_sl = min(c - atr * cfg["sl_mult"], l - atr * 0.10)
        b_risk = max(c - b_sl, 0.0)
        b_risk_ok = b_risk > 0 and b_risk <= atr * cfg["max_risk_atr"]

        s_sl = max(c + atr * cfg["sl_mult"], h + atr * 0.10)
        s_risk = max(s_sl - c, 0.0)
        s_risk_ok = s_risk > 0 and s_risk <= atr * cfg["max_risk_atr"]

        common = trend_ok and ext_ok
        cooldown_ok = bar_idx - self._last_exit_bar > cfg["cooldown_bars"]
        flat = self._trade_side == 0

        buy_sig = (
            in_session and entry_session and
            common and flat and cooldown_ok and
            bull_sc >= req and bull_sc > bear_sc and
            early_bull and bull_pres and bull_trig and
            (not cfg["use_volume"] or vol_exp) and
            (not cfg["use_vwap"] or vwap_bull) and
            b_risk_ok and vol_available
        )
        sell_sig = (
            in_session and entry_session and
            common and flat and cooldown_ok and
            bear_sc >= req and bear_sc > bull_sc and
            early_bear and bear_pres and bear_trig and
            (not cfg["use_volume"] or vol_exp) and
            (not cfg["use_vwap"] or vwap_bear) and
            s_risk_ok and vol_available          # bearRiskPass — was missing before
        )
        strong_buy = buy_sig and bull_sc >= 90
        strong_sell = sell_sig and bear_sc >= 90

        # ── Today's high/low tracking ─────────────────────────────────────────
        # Save OLD high/low BEFORE updating (for session edge barrier)
        old_high = self._today_high
        old_low = self._today_low
        if in_session:
            self._today_high = h if self._today_high is None else max(self._today_high, h)
            self._today_low = l if self._today_low is None else min(self._today_low, l)

        # ── TITAN position exit logic ─────────────────────────────────────────
        exit_buy = exit_sell = False
        if self._trade_side == 1 and bar_idx > self._entry_bar:
            sp = self._stop_price
            tp = self._target_price
            hw = self._high_water
            hit_stop = sp is not None and l <= sp
            hit_target = tp is not None and h >= tp
            momentum_failed = c < ema_fast and c < zlema and bear_pres
            if hit_stop:
                exit_buy = True
            elif hit_target:
                exit_buy = True
            elif momentum_failed or force_exit:
                exit_buy = True
            else:
                hw = max(hw or c, h)
                ir = self._initial_risk or 0
                if hw >= (self._entry_price or c) + ir * cfg["trail_start"]:
                    cand = hw - atr * cfg["trail_atr"]
                    cand = max(cand, self._entry_price or cand)
                    cand = min(cand, c - atr * 0.10)
                    self._stop_price = max(sp or cand, cand)
                self._high_water = hw

        if self._trade_side == -1 and bar_idx > self._entry_bar:
            sp = self._stop_price
            tp = self._target_price
            lw = self._low_water
            hit_stop = sp is not None and h >= sp
            hit_target = tp is not None and l <= tp
            momentum_failed = c > ema_fast and c > zlema and bull_pres
            if hit_stop:
                exit_sell = True
            elif hit_target:
                exit_sell = True
            elif momentum_failed or force_exit:
                exit_sell = True
            else:
                lw = min(lw or c, l)
                ir = self._initial_risk or 0
                if lw <= (self._entry_price or c) - ir * cfg["trail_start"]:
                    cand = lw + atr * cfg["trail_atr"]
                    cand = min(cand, self._entry_price or cand)
                    cand = max(cand, c + atr * 0.10)
                    self._stop_price = min(sp or cand, cand)
                self._low_water = lw

        # Clear closed positions
        if exit_buy or exit_sell:
            self._trade_side = 0
            self._entry_price = None
            self._stop_price = None
            self._target_price = None
            self._initial_risk = None
            self._high_water = None
            self._low_water = None
            self._last_exit_bar = bar_idx
            self._entry_bar = -1

        # Open new positions
        if buy_sig and self._trade_side == 0:
            sl = min(c - atr * cfg["sl_mult"], l - atr * 0.10)
            ir = c - sl
            self._trade_side = 1
            self._entry_price = c
            self._stop_price = sl
            self._initial_risk = ir
            self._target_price = c + ir * cfg["target_rr"]
            self._high_water = c
            self._low_water = c
            self._entry_bar = bar_idx

        if sell_sig and self._trade_side == 0:
            sl = max(c + atr * cfg["sl_mult"], h + atr * 0.10)
            ir = sl - c
            self._trade_side = -1
            self._entry_price = c
            self._stop_price = sl
            self._initial_risk = ir
            self._target_price = c - ir * cfg["target_rr"]
            self._high_water = c
            self._low_water = c
            self._entry_bar = bar_idx

        # ── 15-minute bias ────────────────────────────────────────────────────
        bias15, valid15 = self._update_bias15(mmin, ms, c)

        # ── Wilder DMI/ADX ────────────────────────────────────────────────────
        adx, plus_di, minus_di = self._update_dmi(h, l, atr)

        # ── Initial quality check for setups ─────────────────────────────────
        # Requires rvol >= 1.5 AND |pressure| >= 0.3 AND vwap_dist <= 2.0 ATR
        init_quality = (
            rvol >= cfg["quality_vol"] and
            abs(flow_pres) >= cfg["pressure_floor"] and
            vwap_dist <= cfg["vwap_cap"]
        )

        # Direction from quality-filtered strong signal (Pine v2: used for f_quality stages 2+)
        if init_quality:
            direction = 1 if strong_buy else (-1 if strong_sell else 0)
        else:
            direction = 0

        # Raw signal direction (regardless of initial quality): used for setup creation
        # We need this to track setups even when signalFail is non-empty
        if strong_buy and not strong_sell:
            raw_signal_dir = 1
        elif strong_sell and not strong_buy:
            raw_signal_dir = -1
        elif strong_buy and strong_sell:
            # Both fire (unusual) — take the stronger score
            raw_signal_dir = 1 if bull_sc >= bear_sc else -1
        else:
            raw_signal_dir = 0

        # ── Follow-up tracking for pending setups ─────────────────────────────
        result = TitanBarResult(
            bar_open_ms=ms, bar_time=bar_ts, close=c, high=h, low=l, open=o, volume=v,
            atr=atr, rsi=rsi, rvol=rvol, vwap=vwap, adx=adx,
            plus_di=plus_di, minus_di=minus_di,
            ema_fast=ema_fast, ema_slow=ema_slow, zlema=zlema,
            flow_pressure=flow_pres, cum_delta=self._cum_delta,
            bull_score=bull_sc, bear_score=bear_sc,
            buy_signal=buy_sig, sell_signal=sell_sig,
            strong_buy=strong_buy, strong_sell=strong_sell,
            trade_side=self._trade_side, entry_price=self._entry_price,
            stop_price=self._stop_price, target_price=self._target_price,
            initial_risk=self._initial_risk, entry_bar_index=self._entry_bar,
            is_session=in_session, market_minute=mmin,
            session_date=bar_date,
            initial_quality=init_quality, direction=direction,
            bias15=bias15, bias15_valid=valid15,
            # parity-export fields
            bull_risk_pass=b_risk_ok,
            bear_risk_pass=s_risk_ok,
            bull_risk=b_risk,
            bear_risk=s_risk,
            risk_cap=atr * cfg["max_risk_atr"],
            vwap_dist=vwap_dist,
            vwap_bull=vwap_bull,
            vwap_bear=vwap_bear,
            vol_exp=vol_exp,
            early_bull=early_bull,
            early_bear=early_bear,
            bull_pres=bull_pres,
            bear_pres=bear_pres,
            bull_trig=bull_trig,
            bear_trig=bear_trig,
            flat_position=flat,
            cooldown_ok=cooldown_ok,
            common_pass=(common and in_session and entry_session),
            volume_pass=(not cfg["use_volume"] or vol_exp),
            flip_count=flips,
        )

        # ── Create new setups for strong signals ──────────────────────────────
        # Create a setup for ANY strong signal — even if initial quality fails.
        # Initial quality failures are recorded in signal_fail and block stages 2+
        # but the raw break (stage 1) is still tracked.
        if in_session and raw_signal_dir != 0:
            self._maybe_create_setup(result, bar_idx, old_high, old_low,
                                     raw_signal_dir, init_quality)

        # ── Process T+1/T+2 follow-ups ────────────────────────────────────────
        if in_session:
            self._process_followups(result, bar_idx, old_high, old_low)

        return result

    # ── Setup creation ────────────────────────────────────────────────────────

    def _maybe_create_setup(self, result: TitanBarResult, bar_idx: int,
                             old_high: float | None, old_low: float | None,
                             signal_dir: int, init_quality_passed: bool) -> None:
        """Create a TitanSetup for a fresh strong signal if not duplicate."""
        cfg = self.cfg
        d = signal_dir  # +1 or -1 (not filtered by init_quality)
        side_str = "BUY" if d == 1 else "SELL"

        # De-duplicate: same session+side+label bar = same setup
        setup_id = make_setup_id(
            result.session_date, self.eq_security_id, side_str, result.bar_open_ms
        )
        for s in self.setups:
            if s.setup_id == setup_id:
                return  # already created for this bar

        # Determine signal level
        if cfg["basis"] == "Close":
            signal_level = result.close
        else:
            signal_level = result.high if d == 1 else result.low

        # Gather signal failures (record all initial quality predicates)
        signal_fail: list[str] = []
        if not (result.rvol >= cfg["quality_vol"]):
            signal_fail.append("Signal volume")          # match reference: lowercase 'v'
        if not (abs(result.flow_pressure) >= cfg["pressure_floor"]):
            signal_fail.append("Signal pressure")        # match reference: lowercase 'p'
        if result.vwap is not None:
            vd = abs(result.close - result.vwap) / result.atr
            if not (vd <= cfg["vwap_cap"]):
                signal_fail.append("Signal VWAP")

        # Initial target from TITAN position
        # On the signal bar, the TITAN position just opened with initialRisk
        init_risk = result.initial_risk or result.atr * cfg["sl_mult"]
        init_target = result.close + d * init_risk * cfg["target_rr"]

        setup = TitanSetup(
            setup_id=setup_id,
            session_date=result.session_date,
            eq_security_id=self.eq_security_id,
            symbol=self.symbol,
            side=side_str,
            side_int=d,
            label_bar_open_ms=result.bar_open_ms,
            label_bar_time=result.bar_time,
            signal_high=result.high,
            signal_low=result.low,
            signal_close=result.close,
            signal_level=signal_level,
            score=result.bull_score if d == 1 else result.bear_score,
            atr=result.atr,
            pressure=result.flow_pressure,
            rvol=result.rvol,
            vwap_distance_atr=abs(result.close - result.vwap) / result.atr if result.vwap else 0.0,
            initial_target=init_target,
            signal_fail=signal_fail,
            init_quality_passed=init_quality_passed,
        )
        setup.stage = -1  # no follow-up yet
        self.setups.append(setup)
        self._pending_setups.append(setup)

    # ── Follow-up processing ──────────────────────────────────────────────────

    def _process_followups(self, result: TitanBarResult, bar_idx: int,
                            old_high: float | None, old_low: float | None) -> None:
        """Check all pending setups for T+1/T+2 follow-up."""
        cfg = self.cfg
        still_pending = []
        for setup in self._pending_setups:
            # Only check same-session bars
            if result.session_date != setup.session_date:
                setup.window_open = False
                setup.expired = True
                continue

            # Determine lag (bars since label)
            # We use timestamps, not bar indices, to be safe with gaps
            label_ms = setup.label_bar_open_ms
            curr_ms = result.bar_open_ms
            bar_diff_ms = curr_ms - label_ms
            lag_bars = round(bar_diff_ms / 300000)  # 5-min bars

            if lag_bars <= 0:
                # Same bar or earlier — not a follow-up
                still_pending.append(setup)
                continue

            if lag_bars > 2:
                # Window expired without strict pass
                setup.window_open = False
                setup.expired = True
                continue

            # Check if this is T+1 or T+2 and hasn't been processed yet
            if lag_bars == 1 and setup.t1 is None:
                fu = self._check_followup(result, setup, lag=1, old_high=old_high, old_low=old_low)
                setup.t1 = fu
                setup.stage = max(setup.stage, fu.stage)
                if fu.raw_break and setup.first_break_time is None:
                    # Pine uses CLOSE time (bar open + 5 min) for break/pass fields
                    setup.first_break_time = result.bar_time + pd.Timedelta(minutes=5)
                    setup.first_break_close = result.close
                if fu.strict and setup.first_strict_time is None:
                    setup.first_strict_time = result.bar_time + pd.Timedelta(minutes=5)
                    setup.first_strict_close = result.close
                # If strict pass at T+1, window closed
                if fu.strict:
                    setup.window_open = False
                    still_pending.append(setup)  # keep for T+2 check still, actually no
                    continue
                still_pending.append(setup)
            elif lag_bars == 2 and setup.t2 is None:
                fu = self._check_followup(result, setup, lag=2, old_high=old_high, old_low=old_low)
                setup.t2 = fu
                setup.stage = max(setup.stage, fu.stage)
                if fu.raw_break and setup.first_break_time is None:
                    setup.first_break_time = result.bar_time + pd.Timedelta(minutes=5)
                    setup.first_break_close = result.close
                if fu.strict and setup.first_strict_time is None:
                    setup.first_strict_time = result.bar_time + pd.Timedelta(minutes=5)
                    setup.first_strict_close = result.close
                # Window closes after T+2 regardless
                setup.window_open = False
                if not fu.strict:
                    setup.expired = True
            else:
                still_pending.append(setup)
                continue

        # Rebuild pending list
        self._pending_setups = [s for s in still_pending if s.window_open]

    def _check_followup(self, result: TitanBarResult, setup: TitanSetup,
                         lag: int, old_high: float | None, old_low: float | None) -> TitanFollowUp:
        """Evaluate one follow-up bar against setup and return TitanFollowUp."""
        cfg = self.cfg
        d = setup.side_int   # +1 or -1
        px = result.close
        level = setup.signal_level
        start_atr = setup.atr

        # Stage tracker
        stage = 0
        state_fail: list[str] = []
        follow_fail: list[str] = []
        room_fail: list[str] = []
        risk_fail: list[str] = []

        # ── Stage 0 → 1: raw break ─────────────────────────────────────────
        raw_break = d * (px - level) > 0
        # Buffered break with 0.1 * start_atr
        distance = d * (px - level)
        buffered = distance > 0 and (distance + 1e-8) >= start_atr * cfg["buffer_atr"]
        if not raw_break:
            # No break at all — also compute sub-condition diagnostics for the reference
            # Pine reports all individual gate failures even when there is no break
            fu_vwap_dist_nb = abs(px - result.vwap) / result.atr if result.vwap is not None and result.atr > 0 else 0.0
            nb_follow_fail = ["No break"]
            # Compute all sub-condition checks for diagnostics
            _atr_nb = result.atr
            _atr_before_nb = self._atr_buf[-2] if len(self._atr_buf) >= 2 else start_atr
            _expanding_nb = _atr_nb > _atr_before_nb
            _stable_nb = (_atr_nb >= _atr_before_nb * (1.0 - cfg["stable_pct"] * 0.01) and
                          result.adx >= cfg["adx_established"])
            _atr_ok_nb = _atr_nb > 0 and _atr_before_nb > 0 and (_expanding_nb or _stable_nb)
            _adx_prev_nb = self._adx_prev if hasattr(self, "_adx_prev") else result.adx
            _dmi_ok_nb = (result.adx > cfg["adx_floor"] and result.adx > _adx_prev_nb and
                          (result.plus_di - result.minus_di) * d > 0)
            _vwap_nb = result.vwap
            _prev_vwap_nb = self._vwap_buf[-2] if len(self._vwap_buf) >= 2 else _vwap_nb
            if _vwap_nb is not None:
                _offset_nb = (_prev_vwap_nb - _vwap_nb) * d if _prev_vwap_nb is not None else 0
                _vwap_ok_nb = ((px - _vwap_nb) * d > 0 and
                               (px - _vwap_nb) * d <= _atr_nb * cfg["vwap_cap"] and
                               (_vwap_nb - _prev_vwap_nb) * d > 0 if _prev_vwap_nb is not None else False and
                               flips_now(self) < 2)
            else:
                _vwap_ok_nb = False
            _trend15_ok_nb = result.bias15_valid and result.bias15 == d
            if not _atr_ok_nb:
                nb_follow_fail.append("ATR")
            if not _dmi_ok_nb:
                if result.adx <= cfg["adx_floor"]:
                    nb_follow_fail.append("ADX level")
                if not (result.adx > _adx_prev_nb):
                    nb_follow_fail.append("ADX slope")
                if not ((result.plus_di - result.minus_di) * d > 0):
                    nb_follow_fail.append("DI")
            if not _vwap_ok_nb:
                if _vwap_nb is not None and flips_now(self) >= 2:
                    nb_follow_fail.append("VWAP flips")
                else:
                    nb_follow_fail.append("Follow VWAP")
            if not _trend15_ok_nb:
                nb_follow_fail.append("15m")
            # RVOL and location diagnostics
            _rvol_nb = result.rvol >= cfg["follow_vol"]
            _loc_nb = self._close_location(result, d) >= cfg["min_location"]
            if not _rvol_nb:
                nb_follow_fail.append("Follow volume")
            if not _loc_nb:
                nb_follow_fail.append("Close location")
            return TitanFollowUp(
                lag=lag, bar_time=result.bar_time, close=px, high=result.high, low=result.low,
                open_time=result.bar_time, bar_open_ms=result.bar_open_ms,
                raw_break=False, stage=0,
                atr_ok=False, dmi_ok=False, vwap_ok=False, trend15_ok=False,
                rvol_ok=False, location_ok=False, titan_state_ok=False,
                atr_now=result.atr, atr_before=start_atr,
                adx=result.adx, adx_prev=result.adx,
                plus_di=result.plus_di, minus_di=result.minus_di,
                vwap=result.vwap, rvol=result.rvol,
                location=self._close_location(result, d),
                stop_distance=None, room=None, r_ratio=None, reference_risk_rs=None,
                state_fail=state_fail, follow_fail=nb_follow_fail,
                room_fail=room_fail, risk_fail=risk_fail, strict=False,
                vwap_dist=fu_vwap_dist_nb,
                direction=result.direction,   # bar's own direction, not setup side
                buffered=False,
            )

        stage = 1  # raw break achieved

        # ── Stage 1 → 2: initial filter set A (ATR + DMI + VWAP + 15m) ──────
        # NOTE: Reaching here means init_quality_passed=True (gated above).
        # Stage 2 = ATR ok AND DMI ok AND VWAP ok AND 15m bias ok.
        # Stage 3 = stage 2 + titan state ok
        # Stage 4 = stage 3 + rvol >= 1.5 + location >= 0.667
        # Stage 5 = stage 4 + room >= 2R + stop width ok
        # Stage 6 = stage 5 + reference risk <= ₹1,000
        # Only possible if the signal bar passed initial quality (rvol>=1.5, pressure>=0.3, vwap<=2.0)
        if not setup.init_quality_passed:
            # Initial quality failed on signal bar — cannot advance beyond stage 1
            fu_vwap_dist = abs(px - result.vwap) / result.atr if result.vwap is not None and result.atr > 0 else 0.0
            return TitanFollowUp(
                lag=lag, bar_time=result.bar_time, close=px, high=result.high, low=result.low,
                open_time=result.bar_time, bar_open_ms=result.bar_open_ms,
                raw_break=True, stage=1,
                atr_ok=False, dmi_ok=False, vwap_ok=False, trend15_ok=False,
                rvol_ok=False, location_ok=False, titan_state_ok=False,
                atr_now=result.atr, atr_before=start_atr,
                adx=result.adx, adx_prev=result.adx,
                plus_di=result.plus_di, minus_di=result.minus_di,
                vwap=result.vwap, rvol=result.rvol,
                location=self._close_location(result, d),
                stop_distance=None, room=None, r_ratio=None, reference_risk_rs=None,
                state_fail=[], follow_fail=follow_fail,
                room_fail=room_fail, risk_fail=risk_fail, strict=False,
                vwap_dist=fu_vwap_dist,
                direction=result.direction,   # bar's own direction, not setup side
                buffered=buffered,
            )

        # ── Stage 1 → 2: initial filters ─────────────────────────────────────
        # ATR check: expanding or stable (with ADX >= 30)
        atr_now = result.atr
        atr_before = self._atr_buf[-2] if len(self._atr_buf) >= 2 else start_atr
        expanding = atr_now > atr_before
        stable_atr = (atr_now >= atr_before * (1.0 - cfg["stable_pct"] * 0.01) and
                      result.adx >= cfg["adx_established"])
        atr_ok = atr_now > 0 and atr_before > 0 and (expanding or stable_atr)

        # DMI check
        adx_prev = self._adx_prev if hasattr(self, "_adx_prev") else result.adx
        dmi_ok = (result.adx > cfg["adx_floor"] and
                  result.adx > adx_prev and
                  (result.plus_di - result.minus_di) * d > 0)

        # VWAP check
        vwap = result.vwap
        prev_vwap = self._vwap_buf[-2] if len(self._vwap_buf) >= 2 else vwap
        if vwap is not None:
            offset = (px - vwap) * d
            vwap_slope = (vwap - prev_vwap) * d if prev_vwap is not None else 0
            vwap_ok = (offset > 0 and
                       offset <= atr_now * cfg["vwap_cap"] and
                       vwap_slope > 0 and
                       flips_now(self) < 2)
        else:
            vwap_ok = False

        # 15m bias
        trend15_ok = result.bias15_valid and result.bias15 == d

        # Confirmation RVOL and close location (computed once, used in stage checks)
        bar_span_fu = max(result.high - result.low, self.tick)
        # (rvol_ok and location_ok removed — now computed inline as rvol_diag, loc_diag below)

        # ── Stage 1 → 2/3/4: Titan state + quality checks ────────────────────
        # Init_quality passed (we're here). Check titan state first:
        #   titan fails → stage 2 (regardless of quality)
        #   titan ok    → stage 3 (regardless of quality)
        #   titan ok + ALL quality → stage 4 → (room → stage 5) → (risk → stage 6)

        if not atr_ok:
            follow_fail.append("ATR")
        if not dmi_ok:
            # Emit ALL failing DMI sub-conditions (not just the first one)
            if result.adx <= cfg["adx_floor"]:
                follow_fail.append("ADX level")
            if not (result.adx > adx_prev):
                follow_fail.append("ADX slope")
            if not ((result.plus_di - result.minus_di) * d > 0):
                follow_fail.append("DI")
        if not vwap_ok:
            # Distinguish flips-caused failure from other VWAP failures (matches reference)
            if vwap is not None and flips_now(self) >= 2:
                follow_fail.append("VWAP flips")
            else:
                follow_fail.append("Follow VWAP")
        if not trend15_ok:
            follow_fail.append("15m")
        # rvol and location diagnostics (recorded at any stage)
        rvol_diag = result.rvol >= cfg["follow_vol"]
        loc_val = self._close_location(result, d)
        loc_diag = loc_val >= cfg["min_location"]
        if not rvol_diag:
            follow_fail.append("Follow volume")
        if not loc_diag:
            follow_fail.append("Close location")

        # Buffer check diagnostic
        if not buffered:
            follow_fail.append("Break buffer")

        # Stage determination
        titan_state_ok = (
            self._trade_side == d and
            self._entry_bar >= 0
        )

        if titan_state_ok:
            stage = 3  # titan passes (regardless of quality checks)
            # Can we advance to stage 4?
            all_quality = atr_ok and dmi_ok and vwap_ok and trend15_ok and rvol_diag and loc_diag
            if all_quality:
                stage = 4
        else:
            # Titan fails
            stage = 2
            state_fail.append("TITAN exit")

        # ── Stage 4 → 5: room and stop check ─────────────────────────────────
        stop_dist: float | None = None
        room_val: float | None = None
        r_ratio: float | None = None
        ref_risk: float | None = None

        if stage >= 4:
            # Candle risk
            candle_risk = (px - result.low) if d == 1 else (result.high - px)
            stop_dist = max(cfg["sl_mult"] * atr_now, candle_risk + 0.10 * atr_now)

            # Check stop distance vs max risk
            if stop_dist <= atr_now * cfg["max_risk_atr"]:
                # Room check
                opening_edge = self._opening_high if d == 1 else self._opening_low
                prev_edge = self._prior_day_high if d == 1 else self._prior_day_low
                session_edge = old_high if d == 1 else old_low
                target_px = setup.initial_target
                room_val = self._calc_room(d, px, target_px, opening_edge, prev_edge, session_edge)
                r_ratio = room_val / stop_dist if stop_dist > 0 else 0.0

                if r_ratio >= cfg["min_room"]:
                    stage = 5
                else:
                    room_fail.append("Room")
            else:
                room_fail.append("Stop too wide")

        # ── Stage 5 → 6: reference risk estimate ─────────────────────────────
        if stage >= 5:
            # Reference estimate from Pine V2: stopDist * 0.50 * lot + 100
            # We use the lot from the setup record (fixture lot)
            lot = getattr(self, "_fixture_lot", None)
            if lot and stop_dist is not None:
                ref_risk = stop_dist * 0.50 * lot + 100.0
                if ref_risk <= 1000.0:
                    stage = 6
                else:
                    risk_fail.append("Lot risk")

        strict = stage == 6

        # Compute VWAP distance for parity export
        fu_vwap_dist = abs(px - vwap) / atr_now if vwap is not None and atr_now > 0 else 0.0

        # 'direction' in the parity export equals sideNow = direction[1 or 2] from Pine:
        # When the original TITAN position is still open (stage >= 3, titan_state_ok = True),
        # the signal bar's direction (= d, the setup side) is what Pine exports as sideNow.
        # When the position has closed (stage <= 2), use the follow-up bar's own direction.
        # Note: PineTS may re-evaluate signals after same-bar exits (not replicable here).
        fu_direction = d if stage >= 3 else result.direction

        return TitanFollowUp(
            lag=lag, bar_time=result.bar_time, close=px, high=result.high, low=result.low,
            open_time=result.bar_time, bar_open_ms=result.bar_open_ms,
            raw_break=raw_break, stage=stage,
            atr_ok=atr_ok, dmi_ok=dmi_ok, vwap_ok=vwap_ok, trend15_ok=trend15_ok,
            rvol_ok=rvol_diag, location_ok=loc_diag, titan_state_ok=titan_state_ok,
            atr_now=atr_now, atr_before=atr_before,
            adx=result.adx, adx_prev=adx_prev,
            plus_di=result.plus_di, minus_di=result.minus_di,
            vwap=vwap, rvol=result.rvol, location=loc_val,
            stop_distance=stop_dist, room=room_val, r_ratio=r_ratio,
            reference_risk_rs=ref_risk,
            state_fail=state_fail, follow_fail=follow_fail,
            room_fail=room_fail, risk_fail=risk_fail,
            strict=strict,
            vwap_dist=fu_vwap_dist,
            direction=fu_direction,
            buffered=buffered,
        )

    def _close_location(self, result: TitanBarResult, d: int) -> float:
        """Close location in trade direction: (C-L)/span for buys, (H-C)/span for sells."""
        span = max(result.high - result.low, self.tick)
        if d == 1:
            return (result.close - result.low) / span
        else:
            return (result.high - result.close) / span

    # ── DMI/ADX update ────────────────────────────────────────────────────────

    def _update_dmi(self, h: float, l: float, atr: float) -> tuple[float, float, float]:
        """Wilder DMI update. Returns (adx, plus_di, minus_di)."""
        cfg = self.cfg
        adx_len = cfg["adx_len"]

        prev_h = self._high_buf[-2] if len(self._high_buf) >= 2 else h
        prev_l = self._low_buf[-2] if len(self._low_buf) >= 2 else l

        up_move = h - prev_h
        dn_move = prev_l - l
        plus_dm = up_move if (up_move > dn_move and up_move > 0) else 0.0
        minus_dm = dn_move if (dn_move > up_move and dn_move > 0) else 0.0

        self._plus_dm_rma = _rma(self._plus_dm_rma, plus_dm, adx_len)
        self._minus_dm_rma = _rma(self._minus_dm_rma, minus_dm, adx_len)

        plus_di = (100.0 * self._plus_dm_rma / atr) if atr > 0 else 0.0
        minus_di = (100.0 * self._minus_dm_rma / atr) if atr > 0 else 0.0

        total = plus_di + minus_di
        dx = (100.0 * abs(plus_di - minus_di) / total) if total > 0 else 0.0
        self._adx_rma = _rma(self._adx_rma, dx, adx_len)
        adx = _safe(self._adx_rma, dx)

        # Save previous ADX BEFORE overwriting (for the dmi_ok check in follow-up)
        self._adx_prev = self._adx_last if self._adx_last is not None else adx
        self._adx_last = adx
        return adx, plus_di, minus_di

    # ── 15-minute bias update ─────────────────────────────────────────────────

    def _update_bias15(self, mmin: int, stamp_ms: int, px: float) -> tuple[int, bool]:
        """Update 15m bias from 5m bars. Returns (bias, valid)."""
        cfg = self.cfg
        fast_len = cfg["fast_len"]
        slow_len = cfg["slow_len"]

        # slot5: which 5-min slot within a 15-min bucket (0, 1, 2)
        # slot within day: (mmin - 555) / 5
        # 15m bucket: slot5 // 3; this bar's position within bucket: slot5 % 3
        # A complete bucket = slot5 % 3 == 2 (the 3rd bar of a bucket)
        # Also check contiguous: stamp - stamp[1] == 300000 and stamp - stamp[2] == 600000
        if mmin >= 555 and mmin < 930:
            slot5 = int((mmin - 555) / 5)
            is_third = slot5 % 3 == 2  # the third 5m bar of a 15m bucket

            # Check contiguity via previous stamps
            prev_ms = self._vol_buf  # hack: use vol_buf length as proxy
            # Use bar buffer for stamp contiguity
            if is_third and len(self._close_buf) >= 3:
                # We can't easily check prev timestamps here without storing them,
                # so we trust the 'is_third' check plus session integrity
                old_fast = self._fast15
                old_slow = self._slow15
                self._fast15 = _ema_update(self._fast15, px, fast_len)
                self._slow15 = _ema_update(self._slow15, px, slow_len)
                self._samples15 += 1
                self._last_bucket15 = stamp_ms

                f15 = self._fast15
                s15 = self._slow15
                if f15 is not None and s15 is not None and old_fast is not None and old_slow is not None:
                    rising = f15 > s15 and f15 > old_fast and s15 > old_slow and px > f15
                    falling = f15 < s15 and f15 < old_fast and s15 < old_slow and px < f15
                    self._bias15 = 1 if rising else (-1 if falling else 0)
                else:
                    self._bias15 = 0

        # Validity: enough samples AND last bucket not too far back (<15m)
        valid = (
            self._samples15 >= max(cfg["fast_len"], cfg["slow_len"]) and
            self._last_bucket15 is not None and
            stamp_ms >= self._last_bucket15 and
            stamp_ms - self._last_bucket15 < 900000  # within 15 min
        )
        return self._bias15, valid

    # ── Room calculation ──────────────────────────────────────────────────────

    def _calc_room(self, d: int, px: float, target: float,
                   opening_edge: float | None, yesterday: float | None,
                   session_edge: float | None) -> float:
        """Cap available room at the original target and known barriers."""
        cfg = self.cfg
        room = d * (target - px)
        for edge in (opening_edge, yesterday, session_edge):
            if edge is not None:
                dist = d * (edge - px)
                if dist > 0:
                    room = min(room, dist)

        # Swing pivots from price buffer (use last pivot_depth bars from buf)
        depth = cfg["pivot_depth"]
        highs = self._high_buf[-depth - 2:] if len(self._high_buf) > depth + 2 else self._high_buf
        lows = self._low_buf[-depth - 2:] if len(self._low_buf) > depth + 2 else self._low_buf
        n = min(len(highs), len(lows))

        # j counts from 2 to pivot_depth (0-indexed from end: index -(j+1))
        for j in range(2, min(depth, n - 2) + 1):
            # Pine index j = bar_index - j, so from end of buffer: -(j+1)
            # peak check: high[j] >= high[j+1] and high[j] >= high[j+2] and high[j] > high[j-1] and high[j] > high[j-2]
            idx = -(j + 1)
            if abs(idx) > len(highs) - 2:
                break
            # Pivot peak
            if d == 1:
                try:
                    h_j = highs[idx]
                    if (h_j >= highs[idx - 1] and h_j >= highs[idx - 2] and
                            h_j > highs[idx + 1] and h_j > highs[idx + 2]):
                        dist = h_j - px
                        if dist > 0:
                            room = min(room, dist)
                except IndexError:
                    pass
            else:
                try:
                    l_j = lows[idx]
                    if (l_j <= lows[idx - 1] and l_j <= lows[idx - 2] and
                            l_j < lows[idx + 1] and l_j < lows[idx + 2]):
                        dist = px - l_j
                        if dist > 0:
                            room = min(room, dist)
                except IndexError:
                    pass

        return max(room, 0.0)

    # ── Session reset ─────────────────────────────────────────────────────────

    def _do_session_reset(self) -> None:
        """Reset session-scoped accumulators at the start of a new trading day."""
        # Carry prior day extrema
        self._prior_day_high = self._today_high
        self._prior_day_low = self._today_low
        # Reset session sums
        self._session_pv = 0.0
        self._session_vol = 0.0
        self._cum_delta = 0.0
        self._flip_count = 0
        self._last_vwap_side = 0
        self._opening_high = None
        self._opening_low = None
        self._today_high = None
        self._today_low = None
        # Reset rolling flip count history
        self._flip_count_history = []
        # Reset TITAN position state
        self._trade_side = 0
        self._entry_price = None
        self._stop_price = None
        self._target_price = None
        self._initial_risk = None
        self._high_water = None
        self._low_water = None
        self._entry_bar = -1
        self._last_exit_bar = -100000
        # Reset follow-up trackers (Pine "var" vars reset at new session)
        self._last_side = 0
        self._last_slot = 0
        self._last_lag = 1
        self._last_score = 90
        self._signal_bar = -1
        self._last_level = None
        self._last_fill = None
        self._last_rr = 0.0
        self._last_loss = 0.0
        # Note: EMAs (ema_fast, ema_slow, zlema, etc.) are NOT reset between sessions
        # Note: 15m bias state is NOT reset between sessions
        # Mark pending setups from previous session as expired
        for s in self._pending_setups:
            s.window_open = False
            s.expired = True
        self._pending_setups = []


# ── Helper used in follow-up ──────────────────────────────────────────────────

def flips_now(engine: "TitanSymbolEngine") -> int:
    """Return current rolling flip count from engine state.
    
    Returns the same 5-bar rolling window value as Pine's 'flips' variable.
    For the follow-up bar, this uses the cumulative flip count since
    the follow-up bar hasn't had its rolling window computed yet.
    """
    # The follow-up bar's flips is computed after the bar is processed.
    # We access the CURRENT engine state which reflects the follow-up bar's flips.
    # Note: 'flips' in TitanBarResult = the rolling value computed for that bar.
    # This function is called during _check_followup() AFTER the follow-up bar
    # has been processed, so self._flip_count_history already has the entry.
    mmin_approx = getattr(engine, '_last_mmin', 0)
    if mmin_approx >= 580 and len(engine._flip_count_history) >= 6:
        return engine._flip_count - engine._flip_count_history[-6]
    return engine._flip_count


# ── Multi-symbol batch runner ─────────────────────────────────────────────────

def run_replay(bars_by_symbol: dict[str, list[dict]],
               lots_by_symbol: dict[str, int] | None = None,
               ticks_by_symbol: dict[str, float] | None = None,
               eq_ids: dict[str, str] | None = None,
               cfg: dict | None = None,
               cutoff_ms: int | None = None) -> dict[str, list[TitanSetup]]:
    """Process replay bars for multiple symbols.

    Parameters
    ----------
    bars_by_symbol : {symbol: [bar_dict, ...]} chronological order
    lots_by_symbol : override lot size per symbol (for reference risk calc)
    ticks_by_symbol : override tick per symbol
    eq_ids : eq_security_id per symbol (uses symbol if not provided)
    cfg : engine config overrides
    cutoff_ms : only process bars with open_epoch_ms < cutoff_ms

    Returns
    -------
    {symbol: [TitanSetup, ...]}
    """
    results: dict[str, list[TitanSetup]] = {}
    for symbol, bars in bars_by_symbol.items():
        tick = (ticks_by_symbol or {}).get(symbol, 0.05)
        eq_id = (eq_ids or {}).get(symbol, symbol)
        engine = TitanSymbolEngine(eq_id, symbol, tick, cfg)
        if lots_by_symbol and symbol in lots_by_symbol:
            engine._fixture_lot = lots_by_symbol[symbol]
        for bar in bars:
            if cutoff_ms is not None and bar["open_epoch_ms"] >= cutoff_ms:
                break
            engine.update(bar)
        results[symbol] = engine.setups
    return results


def load_stock_bars(path: str) -> dict[str, dict]:
    """Load stock_bars.jsonl into a dict keyed by symbol."""
    import json
    result: dict[str, dict] = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            sym = rec["symbol"]
            # Convert bars from [ms, O, H, L, C, V] to list of dicts
            bars = []
            for b in rec["bars"]:
                bars.append({
                    "open_epoch_ms": int(b[0]),
                    "open": float(b[1]),
                    "high": float(b[2]),
                    "low": float(b[3]),
                    "close": float(b[4]),
                    "volume": float(b[5]),
                })
            result[sym] = {
                "symbol": sym,
                "isin": rec.get("isin", ""),
                "tick": float(rec.get("tick", 0.05)),
                "lot": int(rec.get("lot", 1)),
                "bars": bars,
            }
    return result


def load_expected_setups(path: str) -> dict[str, list[dict]]:
    """Load expected_setups.jsonl keyed by (symbol, side, label_time)."""
    import json
    result: list[dict] = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            result.append(json.loads(line))
    return result


def bars_cutoff(bars: list[dict], cutoff_ms: int) -> list[dict]:
    """Return only bars with open_epoch_ms < cutoff_ms (withhold bar at cutoff)."""
    return [b for b in bars if b["open_epoch_ms"] < cutoff_ms]


# ── Parity export helpers ─────────────────────────────────────────────────────

def _bar_result_to_parity(sym: str, r: "TitanBarResult") -> dict:
    """Serialize a TitanBarResult to the reference_bars.jsonl format."""
    t_str = r.bar_time.strftime("%H:%M")
    ct_ms = r.bar_open_ms + 300_000
    ct_str = pd.Timestamp(ct_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%H:%M")
    return {
        "symbol": sym,
        "bar_ms": r.bar_open_ms,
        "t": t_str,
        "ct": ct_str,
        "atr": r.atr,
        "bullScore": r.bull_score,
        "bearScore": r.bear_score,
        "bullRiskPass": r.bull_risk_pass,
        "bearRiskPass": r.bear_risk_pass,
        "flatPosition": r.flat_position,
        "cooldownPass": r.cooldown_ok,
        "commonPass": r.common_pass,
        "volumePass": r.volume_pass,
        "bullTrigger": r.bull_trig,
        "bearTrigger": r.bear_trig,
        "earlyBullTrend": r.early_bull,
        "earlyBearTrend": r.early_bear,
        "bullPressure": r.bull_pres,
        "bearPressure": r.bear_pres,
        "vwapBull": r.vwap_bull,
        "vwapBear": r.vwap_bear,
        "buySignal": r.buy_signal,
        "sellSignal": r.sell_signal,
        "strongBuy": r.strong_buy,
        "strongSell": r.strong_sell,
        "tradeSide": r.trade_side,
        "targetPrice": r.target_price,
        "stopPrice": r.stop_price,
        "sessionVWAP": r.vwap,
        "relativeVolume": r.rvol,
        "flowPressure": r.flow_pressure,
        "vwapDistance": r.vwap_dist,
        "emaFast": r.ema_fast,
        "emaSlow": r.ema_slow,
        "zlema": r.zlema,
        "adxValue": r.adx,
        "diUp": r.plus_di,
        "diDown": r.minus_di,
        "flips": r.flip_count,
        "direction15": r.bias15,
        "ready15": r.bias15_valid,
        "bullRisk": r.bull_risk,
        "bearRisk": r.bear_risk,
        "riskCap": r.risk_cap,
    }


def _followup_to_parity(fu: "TitanFollowUp") -> dict:
    """Serialize a TitanFollowUp to the expected_setups 'test' entry format."""
    ct_ms = fu.bar_open_ms + 300_000
    ct_str = pd.Timestamp(ct_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%H:%M")
    d: dict = {
        "lag": fu.lag,
        "ct": ct_str,
        "px": fu.close,
        "raw": fu.raw_break,
        "buffered": fu.buffered,
        "stage": fu.stage,
        "strict": fu.strict,
        # always include stateFail (checked at stage >= 2, present regardless)
        "stateFail": list(fu.state_fail),
        "followFail": list(fu.follow_fail),
        "roomFail": list(fu.room_fail),
        "riskFail": list(fu.risk_fail),
        # numeric fields (always present for diagnostics, checked at stage >= 3)
        "atr": fu.atr_now,
        "adx": fu.adx,
        "direction": fu.direction,
        "rvol": fu.rvol,
        "distance": fu.vwap_dist,
        "location": fu.location,
        # stage >= 4
        "stop": fu.stop_distance,
        "rr": fu.r_ratio,
        # stage >= 5
        "loss": fu.reference_risk_rs,
    }
    return d


def _setup_to_parity(s: "TitanSetup") -> dict:
    """Serialize a TitanSetup to the expected_setups.jsonl format."""
    t_str = s.label_bar_time.strftime("%H:%M")
    ct_ms = s.label_bar_open_ms + 300_000
    ct_str = pd.Timestamp(ct_ms, unit="ms", tz="UTC").tz_convert(IST).strftime("%H:%M")

    break_str = s.first_break_time.strftime("%H:%M") if s.first_break_time else None
    pass_str = s.first_strict_time.strftime("%H:%M") if s.first_strict_time else None

    test = []
    for fu in [s.t1, s.t2]:
        if fu is not None:
            test.append(_followup_to_parity(fu))

    return {
        "symbol": s.symbol,
        "t": t_str,
        "ct": ct_str,
        "side": s.side,
        "score": s.score,
        "level": s.signal_level,
        "atr": s.atr,
        "rvol": s.rvol,
        "distance": s.vwap_distance_atr,
        "pressure": s.pressure,
        "signalFail": list(s.signal_fail),
        "target": s.initial_target,
        "stage": s.stage,
        "break": break_str,
        "pass": pass_str,
        "test": test,
    }


def export_parity_data(
    replay_dir: str | "Path",
    asof_str: str,
    out_dir: str | "Path",
    cfg: dict | None = None,
) -> dict:
    """Run the TITAN engine on replay data and export parity-check files.

    Parameters
    ----------
    replay_dir : path containing stock_bars.jsonl
    asof_str : IST datetime "YYYY-MM-DD HH:MM" cutoff
    out_dir : directory for actual_setups.jsonl and actual_bars.jsonl
    cfg : optional engine config overrides

    Returns
    -------
    dict with keys: n_symbols, n_setups, n_bars, setup_path, bars_path
    """
    import json
    from pathlib import Path as _P

    replay_dir = _P(replay_dir)
    out_dir = _P(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cutoff_ms = int(pd.Timestamp(asof_str, tz=IST).timestamp() * 1000)
    session_date = pd.Timestamp(asof_str, tz=IST).date()

    bars_path_in = replay_dir / "stock_bars.jsonl"
    all_data = load_stock_bars(str(bars_path_in))

    # IST session bounds for current-session bars (09:15 to 10:15 exclusive)
    session_start_ms = int(pd.Timestamp(f"{session_date} 09:15:00", tz=IST).timestamp() * 1000)

    setup_rows: list[dict] = []
    bar_rows: list[dict] = []

    for sym, data in all_data.items():
        bars = bars_cutoff(data["bars"], cutoff_ms)
        tick = data.get("tick", 0.05)
        lot = data.get("lot", 1)
        engine = TitanSymbolEngine(sym, sym, tick, cfg)
        engine._fixture_lot = lot

        for bar in bars:
            result = engine.update(bar)
            # Only export current-session bars
            if result.is_session and result.bar_open_ms >= session_start_ms:
                bar_rows.append(_bar_result_to_parity(sym, result))

        # Collect setups for the session
        for s in engine.setups:
            if s.session_date == session_date:
                setup_rows.append(_setup_to_parity(s))

    setup_path = out_dir / "actual_setups.jsonl"
    bars_out_path = out_dir / "actual_bars.jsonl"

    with setup_path.open("w") as f:
        for row in setup_rows:
            f.write(json.dumps(row) + "\n")

    with bars_out_path.open("w") as f:
        for row in bar_rows:
            f.write(json.dumps(row) + "\n")

    return {
        "n_symbols": len(all_data),
        "n_setups": len(setup_rows),
        "n_bars": len(bar_rows),
        "setup_path": str(setup_path),
        "bars_path": str(bars_out_path),
    }

"""Intraday momentum + OI scoring on a stock-future's 5m candles (OI included per bar).

Engines (7 total, regime-adaptive weights):
  1. Trend        – ZLEMA(34) slope + position  [QuantEdge v0.3 / Pine]
  2. Momentum     – ROC6 + ROC3 + RSI(7) + acceleration
  3. Liquidity    – sweep-and-reverse (stop-hunt) + 20-bar structure breaks [QuantEdge v0.3]
  4. Structure    – opening-range break + day high/low + prior-day high/low
  5. Volume       – time-of-day relative volume × volume-weighted candle pressure
  6. OI           – price vs OI z-scored (long buildup, short buildup, etc.)
  7. VWAP         – session VWAP distance + slope

Regime (QuantEdge v0.3 method) drives the weights and gates one of them:
  COMPRESSION  → gates the signal (ranging, most time-stops occur here)
  EXPANSION    → weights toward momentum + trend
  TREND        → weights toward trend (highest)
  RANGE        → balanced weights
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .config import Config
from .states import (
    DetailedRegimeState, OIState, OpportunityType, RegimeState,
    SessionPhase, SignalSourceType, UTBotState,
)
from .universe import FnoStock


def clip(x: float, lo: float = -100.0, hi: float = 100.0) -> float:
    return float(max(lo, min(hi, x)))


def _sign(x: float) -> float:
    return 1.0 if x > 0 else -1.0 if x < 0 else 0.0


# ---- helpers for the new engines ----

def _zlema(src: pd.Series, length: int) -> pd.Series:
    """Zero-Lag EMA: half the phase lag of a plain EMA.

    Pine: zlema(src, len) => ta.ema(2*src - src[floor((len-1)/2)], len)
    """
    lag = (length - 1) // 2
    return (2.0 * src - src.shift(lag).fillna(src)).ewm(span=length, adjust=False).mean()


def _ut_trailing_stop(src: np.ndarray, n_loss: np.ndarray) -> np.ndarray:
    """UT Bot ATR trailing stop (Super Confluence Engine).

    Ratchets up during a bull run, ratchets down during a bear run, flips
    side when price crosses through.  Pure-Python loop is fast enough for
    ~400 bars × 221 instruments in the backtester (~0.03 s total).
    """
    xts = np.empty_like(src)
    xts[0] = src[0]
    for i in range(1, len(src)):
        p, s, ps, nl = xts[i - 1], src[i], src[i - 1], n_loss[i]
        if s > p and ps > p:
            xts[i] = max(p, s - nl)
        elif s < p and ps < p:
            xts[i] = min(p, s + nl)
        elif s > p:
            xts[i] = s - nl
        else:
            xts[i] = s + nl
    return xts


# Regime-adaptive weights for the 7 engines.
# Order: (trend, momentum, liquidity, structure, volume, oi, vwap)
_REGIME_WEIGHTS: dict[RegimeState, tuple[float, ...]] = {
    # Pine QuantEdge v0.3 weights, adapted for 7 engines (MTF replaced by Liquidity)
    RegimeState.COMPRESSION: (0.12, 0.12, 0.18, 0.18, 0.10, 0.15, 0.15),
    RegimeState.EXPANSION:   (0.20, 0.18, 0.12, 0.10, 0.15, 0.15, 0.10),
    RegimeState.TREND:       (0.25, 0.18, 0.12, 0.10, 0.15, 0.10, 0.10),
    RegimeState.RANGE:       (0.14, 0.14, 0.14, 0.14, 0.12, 0.17, 0.15),
}
# Guard: every RegimeState must have an entry.  Catches omissions when new states are added.
_missing_regime = set(RegimeState) - _REGIME_WEIGHTS.keys()
if _missing_regime:
    raise RuntimeError(
        f"_REGIME_WEIGHTS is incomplete — missing entries for: {_missing_regime}. "
        "Add a weight tuple for each new RegimeState value."
    )


@dataclass
class Candidate:
    symbol: str
    lot_size: int
    eq_security_id: str
    bar_time: str
    close: float
    atr: float
    composite: float                 # signed, -100..100
    scores: dict[str, float]
    oi_state: OIState
    oi_30m_pct: float
    oi_day_pct: float
    price_day_pct: float
    rvol: float
    er: float
    vwap_dist_atr: float
    turnover_12: float
    phase: SessionPhase = SessionPhase.EARLY
    n_bars: int = 0
    fails_long: list[str] = field(default_factory=list)
    fails_short: list[str] = field(default_factory=list)
    plan: dict[str, dict[str, float]] = field(default_factory=dict)
    chain: dict | None = None
    option: dict | None = None
    mood_adj: float = 0.0
    rel_strength: float = 0.0
    final_score: float = 0.0
    # L-8: feats stores enum values (RegimeState, UTBotState, etc.) alongside floats;
    # dict[str, Any] is the correct type — the dict[str, float] annotation was misleading.
    feats: dict[str, Any] = field(default_factory=dict)
    held_since: str | None = None

    # ── Phase 2: Signal Intelligence additions ───────────────────────────────
    # Additive fields — all have backward-compatible defaults.
    detailed_regime: DetailedRegimeState = DetailedRegimeState.SIDEWAYS
    opportunity_long: OpportunityType = OpportunityType.UNCLASSIFIED
    opportunity_short: OpportunityType = OpportunityType.UNCLASSIFIED
    ce_directional_factor: float = 0.0   # CE-specific OI quality factor (-1..+1)
    pe_directional_factor: float = 0.0   # PE-specific OI quality factor (-1..+1)
    source: SignalSourceType = SignalSourceType.CLOSED_CANDLE

    @property
    def early(self) -> bool:
        return self.phase == SessionPhase.EARLY

    def passes(self, side: str) -> bool:
        return not (self.fails_long if side == "LONG" else self.fails_short)

    def opportunity(self, side: str) -> OpportunityType:
        """Return the opportunity type for the given side."""
        return self.opportunity_long if side == "LONG" else self.opportunity_short


def _oi_component(price_chg: float, z: float) -> float:
    if abs(price_chg) < 0.0003:
        return 0.0
    mag = abs(z)
    if price_chg > 0:
        return clip(25 * mag) if z > 0 else clip(10 * mag)
    return clip(-25 * mag) if z > 0 else clip(-10 * mag)


def _oi_state(price_chg: float, oi_chg: float) -> OIState:
    if abs(price_chg) < 0.0003 or abs(oi_chg) < 0.0005:
        return OIState.NEUTRAL
    if price_chg > 0:
        return OIState.LONG_BUILDUP if oi_chg > 0 else OIState.SHORT_COVERING
    return OIState.SHORT_BUILDUP if oi_chg > 0 else OIState.LONG_UNWINDING


def analyze(stock: FnoStock, df: pd.DataFrame, cfg: Config, now: pd.Timestamp) -> Candidate | None:
    """Score the last completed bar.  Returns None if data is unusable.

    Volume/OI availability
    ----------------------
    For spot-priced indices (SENSEX/BANKEX), volume and OI are sourced from a proxy futures
    contract or may be entirely unavailable (volume=0, oi=0).  This is a valid operating
    condition — the spot price analysis (trend, structure, momentum) continues normally.
    Volume-dependent gates (RVOL, turnover, OI score) are skipped when volume=0.
    The feats dict carries 'volume_available' and 'oi_available' flags so gate_fails()
    can make the correct choice without duplicating the detection logic.
    """
    if df is None or df.empty or "oi" not in df:
        return None
    bar = pd.Timedelta(minutes=cfg.interval_min)
    df = df[(df.index + bar) <= now].copy()
    if df.empty or (now - (df.index[-1] + bar)) > bar * cfg.max_stale_bars:
        return None
    df = df[df.volume >= 0]

    day = pd.Series(df.index.date, index=df.index)
    today = day.iloc[-1]
    t = df[day == today]
    prev = df[day != today]
    if len(t) < cfg.first_signal_bars or prev.empty:
        return None

    # ── OI data handling ────────────────────────────────────────────────────────
    # For stocks and futures-priced indices: OI must be present and positive.
    # For spot-priced indices (SENSEX/BANKEX): OI may be 0 (no traded OI from spot feed).
    # oi=0 is treated as "data unavailable" rather than "instrument has zero open interest."
    is_spot_priced = stock.spot_id is not None
    if not is_spot_priced:
        if df.oi.isna().all() or pd.isna(t.oi.iloc[-1]) or t.oi.iloc[-1] <= 0:
            return None
    else:
        # Spot-priced index: allow oi=0; replace NaN with 0 so calculations don't fail
        if df.oi.isna().any():
            df["oi"] = df["oi"].fillna(0.0)
            t = df[day == today]
            prev = df[day != today]

    # ---- base series (full history) ----
    tp = (df.high + df.low + df.close) / 3
    cumv = df.volume.groupby(day).cumsum().replace(0, np.nan)
    vwap = (tp * df.volume).groupby(day).cumsum() / cumv
    pc = df.close.groupby(day).shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    atr_s = tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean()

    # Keep EMA9/21 for backward compat (backtester feats cache)
    ema_f = df.close.ewm(span=cfg.ema_fast, adjust=False).mean()
    ema_s = df.close.ewm(span=cfg.ema_slow, adjust=False).mean()

    rsi_d = df.close.diff()
    rsi_up = rsi_d.clip(lower=0).ewm(alpha=1 / cfg.rsi_len, adjust=False).mean()
    rsi_dn = (-rsi_d.clip(upper=0)).ewm(alpha=1 / cfg.rsi_len, adjust=False).mean()
    rsi_s = (100 - 100 / (1 + rsi_up / rsi_dn.replace(0, np.nan))).fillna(50.0)

    atr = float(atr_s.iloc[-1])
    close = float(t.close.iloc[-1])
    if not atr > 0 or not close > 0:
        return None
    n = len(t)
    early = n < cfg.early_bars
    phase = SessionPhase.EARLY if early else SessionPhase.NORMAL
    c = t.close.to_numpy()
    cf = df.close.to_numpy()

    def kback(k: int) -> float:
        k = min(k, len(cf) - 1)
        return float(cf[-1] - cf[-1 - k])

    # ================================================================
    # ENGINE 1: TREND — ZLEMA(34)  [QuantEdge v0.3]
    # ================================================================
    zl = _zlema(df.close, cfg.zlema_len)
    zlema_slope_val = float((zl - zl.shift(cfg.zlema_slope_bars)).fillna(0).iloc[-1]) / atr
    zlema_pos = _sign(close - float(zl.iloc[-1]))
    trend = clip(35.0 * zlema_slope_val + 20.0 * zlema_pos)

    # ================================================================
    # ENGINE 2: MOMENTUM — ROC + RSI + acceleration
    # ================================================================
    roc6 = kback(cfg.roc_long) / atr
    roc3 = kback(cfg.roc_short) / atr
    rsi_c = clip((float(rsi_s.iloc[-1]) - 50) * 2.5)
    roc6_full = (df.close - df.close.shift(cfg.roc_long)) / df.close.shift(cfg.roc_long) * 100
    roc_accel = float((roc6_full - roc6_full.shift(1)).fillna(0).iloc[-1])
    momentum = clip(0.5 * roc6 * 30 + 0.3 * roc3 * 40 + 0.2 * rsi_c + 0.1 * roc_accel * 10)

    # ================================================================
    # ENGINE 3: LIQUIDITY — sweeps + 20-bar structure breaks [QuantEdge v0.3]
    #   sweep-and-reverse (stop-hunt) = strongest signal (±85)
    #   clean structure break         = moderate signal (±25)
    # ================================================================
    prior_liq_low = df.low.shift(1).rolling(cfg.liq_len).min()
    prior_liq_high = df.high.shift(1).rolling(cfg.liq_len).max()
    bull_sweep_now = bool(
        df.low.iloc[-1] < prior_liq_low.iloc[-1] and
        df.close.iloc[-1] > prior_liq_low.iloc[-1] and
        (prior_liq_low.iloc[-1] - df.low.iloc[-1]) >= atr * cfg.sweep_min_atr
    )
    bear_sweep_now = bool(
        df.high.iloc[-1] > prior_liq_high.iloc[-1] and
        df.close.iloc[-1] < prior_liq_high.iloc[-1] and
        (df.high.iloc[-1] - prior_liq_high.iloc[-1]) >= atr * cfg.sweep_min_atr
    )
    bull_break_liq = bool(close > float(prior_liq_high.iloc[-1]))
    bear_break_liq = bool(close < float(prior_liq_low.iloc[-1]))
    liquidity_score = (85.0 if bull_sweep_now else -85.0 if bear_sweep_now else
                       25.0 if bull_break_liq else -25.0 if bear_break_liq else 0.0)

    # ================================================================
    # ENGINE 4: STRUCTURE — opening range + day high/low + prior-day high/low
    # ================================================================
    vw = float(vwap.iloc[-1])
    if not np.isfinite(vw):
        if not is_spot_priced:
            # Stocks and futures-priced indices: a valid VWAP must be calculable
            return None           # cannot compute a valid VWAP-relative signal
        # Spot-priced index with volume=0: use typical price as VWAP proxy
        # (approximates price location without real volume weights)
        vw = float(((t.high + t.low + t.close) / 3).iloc[-1])
    vwap_dist = (close - vw) / atr
    vwap_slope = float(vwap.iloc[-1] - vwap.iloc[-4]) / atr if n >= 4 and np.isfinite(float(vwap.iloc[-4])) else 0.0
    or_hi = float(t.high.iloc[:cfg.or_bars].max())
    or_lo = float(t.low.iloc[:cfg.or_bars].min())
    hh = t.high.cummax().shift(1)
    ll = t.low.cummin().shift(1)
    brk_up = bool((t.close > hh).iloc[-3:].any())
    brk_dn = bool((t.close < ll).iloc[-3:].any())
    d_hi, d_lo = float(t.high.max()), float(t.low.min())
    pos = (close - d_lo) / (d_hi - d_lo) if d_hi > d_lo else 0.5
    pday = prev[prev.index.date == prev.index.date.max()]
    pdh, pdl = float(pday.high.max()), float(pday.low.min())
    px_day = close / float(prev.close.iloc[-1]) - 1
    long_part = (35 * (close > or_hi) + 40 * brk_up + 25 * max(0.0, (pos - 0.5) * 2) + 20 * (close > pdh))
    short_part = (35 * (close < or_lo) + 40 * brk_dn + 25 * max(0.0, (0.5 - pos) * 2) + 20 * (close < pdl))
    structure = clip(long_part - short_part)

    # ================================================================
    # ENGINE 5: VOLUME — RVOL × volume-weighted candle pressure
    # ================================================================
    s_er = np.r_[float(t.open.iloc[0]), c]
    k_er = min(cfg.er_len, len(s_er) - 1)
    path_er = float(np.abs(np.diff(s_er[-1 - k_er:])).sum())
    er = abs(float(s_er[-1] - s_er[-1 - k_er])) / path_er if path_er > 0 else 0.0

    last_t = t.index[-1].time()
    pdays = pd.Series(prev.index.date, index=prev.index)
    hist_cum = prev[[x <= last_t for x in prev.index.time]].volume.groupby(pdays).sum()
    hist_cum = hist_cum[hist_cum > 0]
    rvol_cum = float(t.volume.sum() / hist_cum.mean()) if len(hist_cum) else 0.0
    slots = set(t.index[-3:].time)
    hist_burst = prev[[x in slots for x in prev.index.time]].volume.groupby(pdays).sum()
    hist_burst = hist_burst[hist_burst > 0]
    rvol_burst = float(t.volume.iloc[-3:].sum() / hist_burst.mean()) if len(hist_burst) else 0.0
    rvol = 0.6 * rvol_cum + 0.4 * rvol_burst
    w = t.tail(6)
    wv = float(w.volume.sum())
    pressure = float((np.sign(w.close - w.open) * w.volume).sum() / wv) if wv > 0 else 0.0
    volume = clip(pressure * (40 + 0.6 * clip((rvol - 1) * 50, 0, 100)))

    # ================================================================
    # ENGINE 6: OI — price vs OI, z-scored against own history
    # ================================================================
    oi_now = float(t.oi.iloc[-1])
    oi_ref = df.oi.iloc[-1 - min(cfg.roc_long, len(df) - 1)]
    oi_30 = oi_now / float(oi_ref) - 1 if oi_ref and oi_ref > 0 else 0.0
    px_ref = float(df.close.iloc[-1 - min(cfg.roc_long, len(df) - 1)])
    px_30 = close / px_ref - 1
    oi_base = prev.oi.dropna()
    oi_base = float(oi_base.iloc[-1]) if len(oi_base) else float(t.oi.dropna().iloc[0])
    oi_day = oi_now / oi_base - 1 if oi_base > 0 else 0.0
    sd6 = float(df.oi.pct_change(cfg.roc_long).std())
    if not sd6 > 0:
        z30 = zday = 0.0
    else:
        z30 = float(np.clip(oi_30 / sd6, -4, 4))
        zday = float(np.clip(oi_day / (sd6 * np.sqrt(max(n, 1) / cfg.roc_long)), -4, 4))
    oi_score = clip(0.6 * _oi_component(px_30, z30) + 0.4 * _oi_component(px_day, zday))
    oi_state = _oi_state(px_30, oi_30)

    # ================================================================
    # ENGINE 7: VWAP — distance + slope
    # ================================================================
    vwap_score = clip(25 * _sign(vwap_dist) + 20 * vwap_dist + 40 * vwap_slope)

    # ================================================================
    # REGIME DETECTION  [QuantEdge v0.3 — 4 states]
    # ================================================================
    er_regime_path = abs(df.close.diff()).rolling(cfg.er_len_regime).sum().replace(0.0, np.nan)
    er_regime_net = abs(df.close - df.close.shift(cfg.er_len_regime))
    er_regime_val = float((er_regime_net / er_regime_path).fillna(0.0).iloc[-1])
    atr_avg_r = atr_s.rolling(cfg.atr_regime_len).mean().replace(0.0, np.nan)
    curr_atr_ratio = float((atr_s / atr_avg_r).fillna(1.0).iloc[-1])
    curr_slope_abs = abs(zlema_slope_val)
    _compression = curr_atr_ratio < cfg.compress_thr
    _expansion = curr_atr_ratio > cfg.expand_thr
    _trend_flag = curr_slope_abs > cfg.trend_slope_thr and er_regime_val > cfg.er_regime_thr
    regime = (RegimeState.COMPRESSION if _compression else
              RegimeState.EXPANSION   if _expansion   else
              RegimeState.TREND       if _trend_flag  else
              RegimeState.RANGE)

    # ================================================================
    # UT BOT ATR TRAILING STOP  [Super Confluence Engine]
    # ================================================================
    ut_n_loss = (atr_s * cfg.ut_multiplier).to_numpy()
    ut_xts = _ut_trailing_stop(df.close.to_numpy(), ut_n_loss)
    ut_long_state = bool(close > ut_xts[-1])
    ut_short_state = bool(close < ut_xts[-1])
    # Single three-state enum, preferred by gate_fails; legacy floats kept for pkl cache compat.
    ut_state = (UTBotState.BULL if ut_long_state else
                UTBotState.BEAR if ut_short_state else
                UTBotState.FLAT)

    # ================================================================
    # REGIME-ADAPTIVE COMPOSITE (7 engines)
    # ================================================================
    wt, wm, wl, ws, wv, wo, wvwap = _REGIME_WEIGHTS[regime]
    composite = clip(wt * trend + wm * momentum + wl * liquidity_score + ws * structure
                     + wv * volume + wo * oi_score + wvwap * vwap_score)

    # Aligned count: how many of 7 engines agree with the composite direction
    s_dir = 1.0 if composite > 0 else -1.0
    aligned_count = sum([
        1 if s_dir * trend > 0 else 0,
        1 if s_dir * momentum > 0 else 0,
        1 if s_dir * liquidity_score > 0 else 0,
        1 if s_dir * structure > 0 else 0,
        1 if s_dir * volume > 0 else 0,
        1 if s_dir * oi_score > 0 else 0,
        1 if s_dir * vwap_score > 0 else 0,
    ])

    scores = {"momentum": momentum, "oi": oi_score, "structure": structure,
              "volume": volume, "trend": trend, "vwap": vwap_score, "liquidity": liquidity_score}

    turnover = float((t.close * t.volume).tail(12).sum())
    min_turnover = cfg.min_turnover_12bars * min(n, 12) / 12
    ema_spread = float(ema_f.iloc[-1] - ema_s.iloc[-1]) / atr

    cand = Candidate(
        symbol=stock.symbol, lot_size=stock.lot_size, eq_security_id=stock.eq_security_id,
        bar_time=t.index[-1].strftime("%H:%M"), close=close, atr=atr, composite=composite,
        scores=scores, oi_state=oi_state, oi_30m_pct=oi_30 * 100, oi_day_pct=oi_day * 100,
        price_day_pct=px_day * 100, rvol=rvol_cum, er=er, vwap_dist_atr=vwap_dist, turnover_12=turnover,
        phase=phase, n_bars=n,
    )

    cand.feats = {
        # core gates
        "composite": composite, "vwap_dist": vwap_dist, "px_day": px_day, "rvol": rvol_cum,
        "er": er, "oi_score": oi_score, "turnover": turnover, "n": n, "early": float(early),
        "roc6": roc6, "min_turnover": min_turnover,
        # backward compat (cached backtester feats use this key)
        "ema_diff": float(ema_f.iloc[-1] - ema_s.iloc[-1]),
        "ema_spread": ema_spread,
        # new engine features
        "zlema_slope": zlema_slope_val,
        "zlema_above": float(close > float(zl.iloc[-1])),
        "liquidity_score": liquidity_score,
        "bull_sweep": float(bull_sweep_now),
        "bear_sweep": float(bear_sweep_now),
        # regime detection
        "regime": regime,
        "atr_ratio": curr_atr_ratio,
        "er_regime": er_regime_val,
        # UT Bot state — single enum preferred by gate_fails; legacy floats for old pkl compat
        "ut_state": ut_state,
        "ut_long": float(ut_long_state),
        "ut_short": float(ut_short_state),
        # engine alignment
        "aligned_count": float(aligned_count),
        # Data availability flags (used by gate_fails to skip irrelevant gates)
        # volume_available=0 when volume=0 (spot-priced index with no futures data)
        # oi_available=0    when oi=0 (spot-priced index with no futures OI)
        "volume_available": float(float(t.volume.sum()) > 0),
        "oi_available": float(float(t.oi.iloc[-1]) > 0),
    }

    # ── Phase 2: Detailed regime + opportunity + directional factors ──────────
    # Computed AFTER feats so the functions can read the already-computed values.
    # These are ADDITIVE fields; they never affect gate_fails() (backward compat).
    det_regime = _detailed_regime(
        composite=composite,
        zlema_slope=zlema_slope_val,
        er=er,
        atr_ratio=curr_atr_ratio,
        n_bars=n,
        base_regime=regime,
        bull_sweep=bull_sweep_now,
        bear_sweep=bear_sweep_now,
        cfg=cfg,
    )
    cand.detailed_regime = det_regime
    cand.feats["detailed_regime"] = det_regime  # store in feats for dashboard/reporting

    # VWAP crossing detection: did price cross VWAP from below/above in last 3 bars?
    if n >= 3:
        vd = (vwap.iloc[-3:] - t.close.iloc[-3:]).to_numpy() / atr   # positive = price below VWAP
        # vwap_cross_up = went from below VWAP to above VWAP
        vwap_cross_up   = bool(vd[0] > 0 and vd[-1] < 0)
        vwap_cross_down = bool(vd[0] < 0 and vd[-1] > 0)
    else:
        vwap_cross_up = vwap_cross_down = False

    for side in ("LONG", "SHORT"):
        opp = _opportunity_type(
            side=side,
            composite=composite,
            momentum=momentum,
            oi_score=oi_score,
            vwap_dist=vwap_dist,
            structure=structure,
            bull_sweep=bull_sweep_now,
            bear_sweep=bear_sweep_now,
            n_bars=n,
            base_regime=regime,
            detailed_regime=det_regime,
            cfg=cfg,
            vwap_cross_up=vwap_cross_up,
            vwap_cross_down=vwap_cross_down,
        )
        if side == "LONG":
            cand.opportunity_long = opp
        else:
            cand.opportunity_short = opp

    cand.ce_directional_factor = _directional_factor("LONG", oi_state)
    cand.pe_directional_factor = _directional_factor("SHORT", oi_state)

    for side, s in (("LONG", 1.0), ("SHORT", -1.0)):
        f = gate_fails(cand.feats, side, cfg, str(oi_state), is_index=stock.is_index)
        (cand.fails_long if s > 0 else cand.fails_short).extend(f)
        lows, highs = t.low.iloc[-6:].min(), t.high.iloc[-6:].max()
        swing = float(lows if s > 0 else highs)
        risk = abs(close - swing) + cfg.stop_atr_buffer * atr
        risk = min(max(risk, cfg.min_risk_atr * atr), cfg.max_risk_atr * atr) * cfg.risk_scale
        cand.plan[side] = {
            "entry": close, "stop": close - s * risk,
            "t1": close + s * cfg.t1_r * risk, "t2": close + s * cfg.t2_r * risk, "risk": risk,
        }
    cand.final_score = abs(composite)
    return cand


def gate_fails(g: dict, side: str, cfg: Config, oi_state: str = "",
               is_index: bool = False, now: "pd.Timestamp | None" = None) -> list[str]:
    """Hard "highly profitable, highly active" gates.

    Shared by analyze() and the backtester so both use identical rules.
    Five layers, in order of importance:
      1. Core momentum gates (stock vs index thresholds)
      2. Regime filter (QuantEdge v0.3) — blocks COMPRESSION (relaxed for indices)
      3. Engine alignment (QuantEdge v0.3 minAlignedEngines)
      4. UT Bot state (Super Confluence) — right side of ATR trailing stop
      5. ZLEMA trend alignment (replaces EMA9/21)
    Phase 4 additions (optional, all default-disabled):
      6. Time-of-day midday pause (cfg.no_trade_start / no_trade_end)
      7. OI state filter (cfg.allowed_long_oi_states / allowed_short_oi_states)
      8. Momentum age gate (cfg.signal_max_momentum_age_bars)

    is_index: when True, uses index-specific relaxed thresholds.
    now: optional pd.Timestamp — required only for time-of-day gate (gate is skipped when None).
    """
    s = 1.0 if side == "LONG" else -1.0
    early = bool(g["early"])
    composite, vwap_dist, roc6, er = g["composite"], g["vwap_dist"], g["roc6"], g["er"]
    f: list[str] = []

    # ---- Select thresholds: index vs stock ----
    if is_index:
        min_composite_base = cfg.index_min_composite
        min_er_thr         = cfg.index_min_er
        min_roc            = cfg.index_min_roc_atr
        min_oi_sc          = cfg.index_min_oi_score
        min_aligned_req    = cfg.index_min_aligned
    else:
        min_composite_base = cfg.min_composite
        min_er_thr         = cfg.min_er
        min_roc            = cfg.min_roc_atr
        min_oi_sc          = cfg.min_oi_score
        min_aligned_req    = cfg.min_aligned

    # ---- core gates ----
    min_comp = min_composite_base + (cfg.early_extra_composite if early else 0.0)
    min_rvol = max(cfg.min_rvol_cum, cfg.early_min_rvol) if early else cfg.min_rvol_cum
    if s * composite < min_comp:
        f.append(f"composite {composite:+.0f}" + (" (early: stricter)" if early else ""))
    if s * vwap_dist <= 0:
        f.append("wrong side of VWAP")
    if s * vwap_dist > cfg.max_vwap_dist_atr:
        f.append("extended from VWAP")
    if early:
        if s * g["px_day"] <= 0:
            f.append("against the opening gap / prior close")
    else:
        zlema_v = g.get("zlema_slope", g.get("ema_diff", 0.0))
        if s * zlema_v <= 0:
            f.append("ZLEMA trend not aligned")
    if s * roc6 < min_roc:
        f.append(f"6-bar move {roc6:+.2f} ATR")

    # Volume-dependent gates: skip for spot-priced index when volume=0
    # (volume=0 means no futures volume source is available, not "no trading activity")
    vol_avail = bool(g.get("volume_available", 1.0))  # True by default (non-zero float = True)
    oi_avail  = bool(g.get("oi_available",    1.0))

    if vol_avail or not is_index:
        if g["rvol"] < min_rvol:
            f.append(f"RVOL {g['rvol']:.2f}")
    if g["n"] >= 3 and er < min_er_thr:
        f.append(f"choppy ER {er:.2f}")
    if (oi_avail or not is_index) and s * g["oi_score"] < min_oi_sc:
        f.append(f"OI score {s * g['oi_score']:+.0f} < {min_oi_sc:.0f} ({oi_state}, weak vs its own history)")
    if vol_avail or not is_index:
        if g["turnover"] < g["min_turnover"]:
            f.append("illiquid")

    # ---- NEW GATE 1: Regime filter — block COMPRESSION (QuantEdge v0.3) ----
    if cfg.use_regime_filter and g.get("regime") == RegimeState.COMPRESSION:
        if not is_index:
            f.append(f"COMPRESSION regime (ATR ratio {g.get('atr_ratio', 0):.2f} < {cfg.compress_thr}): skip ranging signal")
        else:
            # Indices: allow COMPRESSION only when composite is comfortably above threshold
            # (a moderate trending day can pass even as ATR contracts slightly post-surge)
            if s * composite < min_composite_base + 10.0:
                f.append(f"COMPRESSION regime: index composite {composite:+.0f} not strong enough to continue")

    # ---- NEW GATE 2: Minimum engine alignment ----
    if cfg.use_min_engines:
        aligned = int(g.get("aligned_count", 7))
        if aligned < min_aligned_req:
            f.append(f"only {aligned}/7 engines aligned (need {min_aligned_req} for high-quality signal)")

    # ---- NEW GATE 3: UT Bot ATR trailing stop ----
    if cfg.use_ut_bot and not early:
        ut_state = g.get("ut_state")
        if ut_state is not None:
            # New feats format: single UTBotState field (new pkl files and live path)
            if s > 0 and ut_state != UTBotState.BULL:
                f.append("UT Bot: price below ATR trailing stop (not in bull state)")
            elif s < 0 and ut_state != UTBotState.BEAR:
                f.append("UT Bot: price above ATR trailing stop (not in bear state)")
        else:
            # Legacy feats format: two separate float flags (old pkl cache files)
            if s > 0 and not bool(g.get("ut_long", True)):
                f.append("UT Bot: price below ATR trailing stop (not in bull state)")
            elif s < 0 and not bool(g.get("ut_short", True)):
                f.append("UT Bot: price above ATR trailing stop (not in bear state)")

    # ---- Phase 4 GATE A: Time-of-day midday pause (optional, default disabled) ----
    # Based on backtest analysis showing 11h-12h as consistently losing windows.
    # Requires `now` to be passed; silently skips when None (backtester compat).
    no_start = getattr(cfg, "no_trade_start", None)
    no_end   = getattr(cfg, "no_trade_end",   None)
    if no_start is not None and no_end is not None and now is not None:
        try:
            now_time = now.time() if hasattr(now, "time") else now
            if no_start <= now_time < no_end:
                f.append(
                    f"midday pause: {now_time.strftime('%H:%M')} is in no-trade window "
                    f"{no_start.strftime('%H:%M')}-{no_end.strftime('%H:%M')}"
                )
        except (AttributeError, TypeError):
            pass   # graceful: skip gate if time cannot be compared

    # ---- Phase 4 GATE B: OI state filter (optional, default disabled) ----
    # Based on analysis: SHORT_BUILDUP signals have 39% win rate (worst of all OI states).
    allowed_oi = None
    if s > 0:
        allowed_oi = getattr(cfg, "allowed_long_oi_states", None)
    else:
        allowed_oi = getattr(cfg, "allowed_short_oi_states", None)
    if allowed_oi is not None and oi_state and oi_state not in allowed_oi:
        f.append(f"OI state {oi_state!r} not in allowed set {allowed_oi}")

    # ---- Phase 4 GATE C: Momentum age gate (optional, default disabled) ----
    # Prevents entries where the signal has been active too many bars (entering too late).
    max_age = getattr(cfg, "signal_max_momentum_age_bars", 0)
    if max_age > 0:
        n_bars = int(g.get("n", 0))
        if n_bars > max_age:
            f.append(
                f"momentum age {n_bars} bars > max {max_age} (entering too late — most of move done)"
            )

    return f


def select_top(cands: list[Candidate], side: str, n: int) -> list[Candidate]:
    pool = [c for c in cands if c.passes(side)]
    pool.sort(key=lambda c: c.final_score, reverse=True)
    return pool[:n]


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2: Detailed regime classifier (10 states)
# ═══════════════════════════════════════════════════════════════════════════════

def _detailed_regime(
    composite: float,
    zlema_slope: float,
    er: float,
    atr_ratio: float,
    n_bars: int,
    base_regime: RegimeState,
    bull_sweep: bool,
    bear_sweep: bool,
    cfg: "Config",
) -> DetailedRegimeState:
    """Classify the market into one of 10 detailed regime states.

    Uses features already computed by analyze() so there is zero extra computation.
    Priority: session context → ATR extremes → directional trend → sideways.

    Parameters
    ----------
    composite   : signed composite score (-100..100)
    zlema_slope : ZLEMA slope in ATR units
    er          : efficiency ratio (0..1)
    atr_ratio   : current ATR / ATR rolling mean
    n_bars      : number of completed bars today
    base_regime : RegimeState already computed by analyze()
    bull_sweep  : True when a bullish liquidity sweep fired this bar
    bear_sweep  : True when a bearish liquidity sweep fired this bar
    cfg         : Config object for threshold lookups
    """
    # 1. Opening range: before the opening range has had time to form
    or_window = cfg.or_bars * 2   # e.g. 6 bars = first 30 minutes on 5m
    if n_bars < or_window:
        return DetailedRegimeState.OPENING_RANGE

    # 2. Failed-breakout context: sweep opposite to composite direction
    #    bull_sweep fires when price broke below a low then reclaimed it (bullish reversal)
    #    If the composite is NEGATIVE and bull_sweep fires → failed bearish breakout
    if bear_sweep and composite > 10:
        return DetailedRegimeState.FAILED_BREAKOUT
    if bull_sweep and composite < -10:
        return DetailedRegimeState.FAILED_BREAKOUT

    # 3. Extreme ATR: very high volatility — signals unreliable
    high_vol_thr = cfg.expand_thr * 1.6   # e.g. 2.0 × mean ATR
    if atr_ratio > high_vol_thr:
        return DetailedRegimeState.HIGH_VOLATILITY

    # 4. COMPRESSION (maps directly from RegimeState)
    if base_regime == RegimeState.COMPRESSION:
        return DetailedRegimeState.COMPRESSION

    # 5. EXPANSION (maps directly from RegimeState)
    if base_regime == RegimeState.EXPANSION:
        return DetailedRegimeState.EXPANSION

    # 6. Strong directional trends: high composite + high ER + aligned ZLEMA slope
    strong_comp_thr = 60.0
    strong_er_thr   = 0.40
    if composite > strong_comp_thr and er > strong_er_thr and zlema_slope > 0:
        return DetailedRegimeState.STRONG_BULLISH
    if composite < -strong_comp_thr and er > strong_er_thr and zlema_slope < 0:
        return DetailedRegimeState.STRONG_BEARISH

    # 7. Weak directional: moderate composite, lower ER or less aligned slope
    weak_comp_thr = 20.0
    if composite > weak_comp_thr and er > 0.15:
        return DetailedRegimeState.WEAK_BULLISH
    if composite < -weak_comp_thr and er > 0.15:
        return DetailedRegimeState.WEAK_BEARISH

    # 8. Sideways: low |composite| and low ER
    if abs(composite) <= weak_comp_thr and er < 0.25:
        return DetailedRegimeState.SIDEWAYS

    # 9. Fallback: moderate regime without strong classification
    if composite > 0:
        return DetailedRegimeState.WEAK_BULLISH
    if composite < 0:
        return DetailedRegimeState.WEAK_BEARISH
    return DetailedRegimeState.SIDEWAYS


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2: Opportunity type detector
# ═══════════════════════════════════════════════════════════════════════════════

def _opportunity_type(
    side: str,
    composite: float,
    momentum: float,
    oi_score: float,
    vwap_dist: float,
    structure: float,
    bull_sweep: bool,
    bear_sweep: bool,
    n_bars: int,
    base_regime: RegimeState,
    detailed_regime: DetailedRegimeState,
    cfg: "Config",
    *,
    vwap_cross_up: bool = False,
    vwap_cross_down: bool = False,
) -> OpportunityType:
    """Classify the opportunity type for a given signal direction.

    Each opportunity type represents a distinct price-action setup with its own
    entry characteristics.  Rules are applied in priority order; first match wins.

    The detector uses features already available from analyze() feats with two
    optional extras: vwap_cross_up / vwap_cross_down (whether VWAP was crossed
    recently, computed from sign changes in the last few vwap_dist observations).

    Parameters
    ----------
    side           : "LONG" or "SHORT"
    composite      : signed composite score
    momentum       : momentum engine score
    oi_score       : OI engine score
    vwap_dist      : signed VWAP distance in ATR units
    structure      : structure engine score
    bull_sweep     : bullish liquidity sweep fired this bar
    bear_sweep     : bearish liquidity sweep fired this bar
    n_bars         : completed bars today
    base_regime    : 4-state regime
    detailed_regime: 10-state detailed regime
    cfg            : Config
    vwap_cross_up  : price crossed VWAP from below in the last few bars
    vwap_cross_down: price crossed VWAP from above in the last few bars
    """
    s = 1.0 if side == "LONG" else -1.0

    # 1. Liquidity sweep reversal: highest-conviction reversal setup
    if s > 0 and bull_sweep:
        return OpportunityType.LIQUIDITY_SWEEP_REVERSAL
    if s < 0 and bear_sweep:
        return OpportunityType.LIQUIDITY_SWEEP_REVERSAL

    # 2. Failed breakout reversal: opposite sweep contradicts composite direction
    if s > 0 and bear_sweep and composite > 0:
        return OpportunityType.FAILED_BREAKOUT_REVERSAL
    if s < 0 and bull_sweep and composite < 0:
        return OpportunityType.FAILED_BREAKOUT_REVERSAL

    # 3. Opening range breakout: price breaks OR within the opening window
    or_window = cfg.or_bars * 2
    if n_bars <= or_window and s * structure > 30:
        return OpportunityType.OPENING_RANGE_BREAKOUT

    # 4. VWAP reclaim / rejection
    if s > 0 and vwap_cross_up and s * vwap_dist > 0:
        return OpportunityType.VWAP_RECLAIM
    if s < 0 and vwap_cross_down and s * vwap_dist > 0:
        return OpportunityType.VWAP_REJECTION

    # 5. Volatility expansion: regime just expanded, momentum spike
    if detailed_regime == DetailedRegimeState.EXPANSION and s * momentum > 50:
        return OpportunityType.VOLATILITY_EXPANSION

    # 6. Momentum acceleration: strong momentum AND OI agreement
    if s * momentum > 70 and s * oi_score > 20:
        return OpportunityType.MOMENTUM_ACCELERATION

    # 7. Trend continuation: strong trend regime, moderate momentum confirmation
    if detailed_regime in (DetailedRegimeState.STRONG_BULLISH, DetailedRegimeState.STRONG_BEARISH):
        if s * momentum > 20:
            return OpportunityType.TREND_CONTINUATION

    # 8. Pullback continuation: weak bullish/bearish regime with VWAP support
    if detailed_regime in (DetailedRegimeState.WEAK_BULLISH, DetailedRegimeState.WEAK_BEARISH):
        if s * vwap_dist > 0 and abs(vwap_dist) < 1.5 and s * momentum > 10:
            return OpportunityType.PULLBACK_CONTINUATION

    # 9. Generic trend continuation for base TREND regime
    if base_regime == RegimeState.TREND and s * momentum > 10:
        return OpportunityType.TREND_CONTINUATION

    return OpportunityType.UNCLASSIFIED


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2: CE/PE independent directional factor
# ═══════════════════════════════════════════════════════════════════════════════

def _directional_factor(
    side: str,
    oi_state: OIState,
    mood_score: float = 0.0,
    mood_neutral: float = 25.0,
) -> float:
    """Compute an independent directional quality factor for CE vs PE buying.

    CE buying (LONG) and PE buying (SHORT) are NOT symmetric.  This function
    applies direction-specific OI and market-context adjustments that are
    meaningful for the specific option type being purchased.

    CE buying quality factors:
      +1.0 : SHORT_COVERING (option shorts covering → premium should rise)
      +0.5 : LONG_BUILDUP (fresh longs → confirms bullish momentum)
       0.0 : NEUTRAL
      -0.5 : SHORT_BUILDUP (new shorts entering → bearish underlying)
      -1.0 : LONG_UNWINDING (longs exiting → bearish)

    PE buying quality factors (mirror logic for bearish setups):
      +1.0 : LONG_UNWINDING (longs exiting → premium should rise)
      +0.5 : SHORT_BUILDUP (fresh shorts → confirms bearish momentum)
       0.0 : NEUTRAL
      -0.5 : SHORT_COVERING (shorts covering → counter to PE thesis)
      -1.0 : LONG_BUILDUP (fresh longs → counter to PE thesis)

    Returns a float in [-1.0, +1.0]. Multiply by a weight (default 10.0) to add
    to the composite score or use as an independent quality gate.
    """
    if side == "LONG":
        factors = {
            OIState.SHORT_COVERING : +1.0,
            OIState.LONG_BUILDUP   : +0.5,
            OIState.NEUTRAL        :  0.0,
            OIState.SHORT_BUILDUP  : -0.5,
            OIState.LONG_UNWINDING : -1.0,
        }
    else:  # SHORT → PE buying
        factors = {
            OIState.LONG_UNWINDING : +1.0,
            OIState.SHORT_BUILDUP  : +0.5,
            OIState.NEUTRAL        :  0.0,
            OIState.SHORT_COVERING : -0.5,
            OIState.LONG_BUILDUP   : -1.0,
        }
    return factors.get(oi_state, 0.0)

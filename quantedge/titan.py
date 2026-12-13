# -*- coding: utf-8 -*-
"""TITAN Order Flow Momentum Pro — Python port for NSE intraday 5-min candles.

Translates the Pine Script indicator logic to vectorised pandas.
Evaluates the latest bar and returns the signal + per-component breakdown.

Designed for NSE options (5-min OHLCV from DhanClient.intraday).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

# Default parameters matching the Pine Script inputs
_DEFAULTS: dict = dict(
    fast_len=8, slow_len=21, zl_len=13,
    atr_len=14, rsi_len=7, vol_len=20, break_len=3,
    min_rvol=1.2, min_pressure=0.20,
    sl_mult=1.2, max_risk_atr=2.5,
    max_extension=3.5,
    mode="Balanced",   # Aggressive → req 65 / early 45
                       # Balanced   → req 75 / early 55
                       # Conservative → req 85 / early 65
)

_MODE_THRESHOLDS = {
    "Aggressive":   (65, 45),
    "Balanced":     (75, 55),
    "Conservative": (85, 65),
}


# ── Primitive indicators ──────────────────────────────────────────────────────

def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def _rsi(s: pd.Series, n: int) -> pd.Series:
    d = s.diff()
    up   = d.where(d > 0, 0.0)
    down = (-d).where(d < 0, 0.0)
    ag = up.ewm(com=n - 1, adjust=False, min_periods=n).mean()
    al = down.ewm(com=n - 1, adjust=False, min_periods=n).mean()
    rs = ag / al.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50.0)


def _atr(h: pd.Series, l: pd.Series, c: pd.Series, n: int) -> pd.Series:
    tr = pd.concat([
        (h - l),
        (h - c.shift(1)).abs(),
        (l - c.shift(1)).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(com=n - 1, adjust=False, min_periods=n).mean()


# ── Main function ─────────────────────────────────────────────────────────────

def titan_signal(df: pd.DataFrame, cfg: dict | None = None) -> dict:
    """Evaluate TITAN indicator on the last bar of an OHLCV DataFrame.

    Parameters
    ----------
    df : pd.DataFrame
        Columns: open, high, low, close, volume. Index: tz-aware IST datetime.
        Minimum ~15 bars recommended (slow EMA warmup needs 21+ ideally).
    cfg : dict, optional
        Override any key in _DEFAULTS.

    Returns
    -------
    dict
        signal      : "STRONG_BUY" | "BUY" | "EARLY_BUY" | "NEUTRAL" | "SELL" |
                      "INSUFFICIENT_DATA" | "OUT_OF_SESSION"
        bull_score  : int 0-100  (Pine Script section 18 score)
        bear_score  : int 0-100
        buy_signal  : bool  (confirmed BUY on last bar)
        strong_buy  : bool  (buy + bull_score >= 90)
        early_buy   : bool  (developing setup, not yet confirmed)
        details     : dict  (individual condition flags + numeric readings on last bar)
    """
    s = {**_DEFAULTS, **(cfg or {})}
    need = max(s["slow_len"], s["atr_len"], s["vol_len"]) + 5
    if len(df) < need:
        return {
            "signal": "INSUFFICIENT_DATA", "bull_score": 0, "bear_score": 0,
            "buy_signal": False, "strong_buy": False, "early_buy": False,
            "details": {"reason": f"need {need} bars, got {len(df)}"},
        }

    o = df["open"].astype(float)
    h = df["high"].astype(float)
    l = df["low"].astype(float)
    c = df["close"].astype(float)
    v = df["volume"].fillna(0.0).clip(lower=0.0)

    tick = 0.05  # NSE min price tick — prevents div/0 on ultra-thin options

    # ── 3. BASIC PRICE ENGINE ─────────────────────────────────────────────────
    ema_fast = _ema(c, s["fast_len"])
    ema_slow = _ema(c, s["slow_len"])
    lag      = int(np.floor((s["zl_len"] - 1) / 2))
    zlema    = _ema(c + (c - c.shift(lag)), s["zl_len"])
    atr      = _atr(h, l, c, s["atr_len"]).clip(lower=tick)
    rsi      = _rsi(c, s["rsi_len"])

    bar_span    = (h - l).clip(lower=tick)
    close_pres  = ((c - l) - (h - c)) / bar_span     # +1 bullish close, -1 bearish
    body_pres   = (c - o) / bar_span                  # signed candle body ratio
    flow_pres   = close_pres * 0.65 + body_pres * 0.35

    upper_wick  = h - pd.concat([o, c], axis=1).max(axis=1)
    lower_wick  = pd.concat([o, c], axis=1).min(axis=1) - l
    upper_ratio = (upper_wick / bar_span).clip(0, 1)
    lower_ratio = (lower_wick / bar_span).clip(0, 1)

    bull_candle = c > o
    bear_candle = c < o

    # ── 4. SESSION VWAP ───────────────────────────────────────────────────────
    hlc3 = (h + l + c) / 3
    vwap = (hlc3 * v).cumsum() / v.cumsum().replace(0, np.nan)
    vwap = vwap.ffill().bfill()
    zl_slope = zlema.diff().fillna(0.0)

    # ── 5. RELATIVE VOLUME ────────────────────────────────────────────────────
    avg_v  = v.rolling(s["vol_len"]).mean()
    prev_av = avg_v.shift(1)
    rvol    = (v / prev_av.replace(0, np.nan)).fillna(0.0)
    vol_exp = rvol >= s["min_rvol"]

    # ── 6-7. ESTIMATED ORDER FLOW + CUMULATIVE DELTA ──────────────────────────
    est_delta = v * flow_pres
    d_ema3    = _ema(est_delta, 3)
    cum_delta = est_delta.cumsum()
    cvd_ema5  = _ema(cum_delta, 5)

    bull_pres = (flow_pres >= s["min_pressure"]) & (d_ema3 > 0)
    bear_pres = (flow_pres <= -s["min_pressure"]) & (d_ema3 < 0)
    cvd_bull  = (cum_delta > cvd_ema5) & (est_delta > 0)
    cvd_bear  = (cum_delta < cvd_ema5) & (est_delta < 0)

    # ── 8. MOMENTUM ACCELERATION ──────────────────────────────────────────────
    vel       = c.diff() / atr
    sv        = _ema(vel, 3)
    accel     = sv.diff()
    bull_accel = (sv > 0) & (accel > 0)
    bear_accel = (sv < 0) & (accel < 0)
    bull_mom   = (rsi > 52) & (sv > 0)
    bear_mom   = (rsi < 48) & (sv < 0)

    # ── 9. MARKET STRUCTURE ───────────────────────────────────────────────────
    p_high   = h.rolling(s["break_len"]).max().shift(1)
    p_low    = l.rolling(s["break_len"]).min().shift(1)
    bull_brk = (c > p_high) & bull_candle
    bear_brk = (c < p_low)  & bear_candle
    near_bull = c >= p_high - atr * 0.20
    near_bear = c <= p_low  + atr * 0.20

    # ── 10. OPENING RANGE (first 5-min bar = 09:15 on a 5-min NSE chart) ─────
    if hasattr(df.index, "hour"):
        first_bars = df.index[(df.index.hour == 9) & (df.index.minute == 15)]
    else:
        first_bars = df.index[:0]

    if len(first_bars) > 0:
        fb = first_bars[0]
        orb_h    = float(h.loc[fb])
        orb_l    = float(l.loc[fb])
        orb_bull = (c > orb_h) & (c.shift(1) <= orb_h)
        orb_bear = (c < orb_l) & (c.shift(1) >= orb_l)
    else:
        orb_bull = pd.Series(False, index=df.index)
        orb_bear = pd.Series(False, index=df.index)

    # ── 11-12. LIQUIDITY SWEEP + ABSORPTION ───────────────────────────────────
    bull_sweep = (l < p_low)  & (c > p_low)  & bull_candle & (lower_ratio >= 0.30)
    bear_sweep = (h > p_high) & (c < p_high) & bear_candle & (upper_ratio >= 0.30)
    bull_abs   = vol_exp & (lower_ratio >= 0.40) & (close_pres > 0.15)
    bear_abs   = vol_exp & (upper_ratio >= 0.40) & (close_pres < -0.15)
    bull_rev   = (bull_sweep | bull_abs) & (c > ema_fast) & bull_pres
    bear_rev   = (bear_sweep | bear_abs) & (c < ema_fast) & bear_pres

    # ── 13-14. TREND + PULLBACK ───────────────────────────────────────────────
    bull_trend = (ema_fast > ema_slow) & (c > zlema)
    bear_trend = (ema_fast < ema_slow) & (c < zlema)
    early_bull = (c > ema_fast) & (c > zlema) & (zl_slope > 0)
    early_bear = (c < ema_fast) & (c < zlema) & (zl_slope < 0)

    bull_pb = (
        bull_trend & (l <= ema_fast + atr * 0.15) &
        (c > ema_fast) & (c > h.shift(1)) & bull_pres
    )
    bear_pb = (
        bear_trend & (h >= ema_fast - atr * 0.15) &
        (c < ema_fast) & (c < l.shift(1)) & bear_pres
    )

    # ── 15-16. ANTI-CHOP + ANTI-CHASE ────────────────────────────────────────
    ema_sep    = (ema_fast - ema_slow).abs() / atr
    price_move = (c - c.shift(3)).abs() / atr
    trend_ok   = (ema_sep >= 0.12) | (price_move >= 0.8)
    vwap_dist  = (c - vwap).abs() / atr
    ext_ok     = vwap_dist <= s["max_extension"]

    # ── 17. ENTRY TRIGGERS ────────────────────────────────────────────────────
    bull_trig = bull_brk | orb_bull | bull_pb | bull_rev
    bear_trig = bear_brk | orb_bear | bear_pb | bear_rev

    # ── 18. SIGNAL SCORING ────────────────────────────────────────────────────
    bull_sc = (
        early_bull.astype(int) * 20 +
        (zl_slope > 0).astype(int) * 10 +
        (c > vwap).astype(int) * 10 +
        bull_pres.astype(int) * 15 +
        cvd_bull.astype(int) * 10 +
        vol_exp.astype(int) * 15 +
        bull_mom.astype(int) * 10 +
        bull_accel.astype(int) * 5 +
        bull_trig.astype(int) * 5
    ).clip(0, 100)

    bear_sc = (
        early_bear.astype(int) * 20 +
        (zl_slope < 0).astype(int) * 10 +
        (c < vwap).astype(int) * 10 +
        bear_pres.astype(int) * 15 +
        cvd_bear.astype(int) * 10 +
        vol_exp.astype(int) * 15 +
        bear_mom.astype(int) * 10 +
        bear_accel.astype(int) * 5 +
        bear_trig.astype(int) * 5
    ).clip(0, 100)

    req, eth = _MODE_THRESHOLDS.get(s["mode"], (75, 55))

    # ── RISK FILTER ───────────────────────────────────────────────────────────
    b_sl   = pd.concat([c - atr * s["sl_mult"], l - atr * 0.10], axis=1).min(axis=1)
    b_risk = (c - b_sl).clip(lower=0)
    b_risk_ok = (b_risk > 0) & (b_risk <= atr * s["max_risk_atr"])

    common = trend_ok & ext_ok

    # ── CONFIRMED ENTRY ───────────────────────────────────────────────────────
    buy_sig = (
        common & (bull_sc >= req) & (bull_sc > bear_sc) &
        early_bull & bull_pres & bull_trig & vol_exp &
        (c > vwap) & b_risk_ok
    )
    strong = buy_sig & (bull_sc >= 90)

    sell_sig = (
        common & (bear_sc >= req) & (bear_sc > bull_sc) &
        early_bear & bear_pres & bear_trig & vol_exp &
        (c < vwap)
    )

    # ── EARLY WARNING ─────────────────────────────────────────────────────────
    early_raw = (
        common & early_bull & bull_mom & (bull_sc >= eth) &
        (c > vwap) & (near_bull | bull_rev | bull_pb)
    )
    early_sig = early_raw & ~buy_sig

    # ── LAST BAR EVALUATION ───────────────────────────────────────────────────
    last_ts = df.index[-1]
    if hasattr(last_ts, "hour"):
        mmin = last_ts.hour * 60 + last_ts.minute
        in_entry = 560 <= mmin < 900   # 09:20 to 15:00 IST
    else:
        in_entry = True

    bs       = int(bull_sc.iloc[-1])
    es       = int(bear_sc.iloc[-1])
    is_buy   = bool(buy_sig.iloc[-1])  and in_entry
    is_strong = bool(strong.iloc[-1])  and in_entry
    is_sell  = bool(sell_sig.iloc[-1]) and in_entry
    is_early = bool(early_sig.iloc[-1]) and in_entry

    if is_strong:
        sig = "STRONG_BUY"
    elif is_buy:
        sig = "BUY"
    elif is_early:
        sig = "EARLY_BUY"
    elif is_sell:
        sig = "SELL"
    elif not in_entry:
        sig = "OUT_OF_SESSION"
    else:
        sig = "NEUTRAL"

    # ── Collect per-component details for display ─────────────────────────────
    def _flt(x) -> float:
        try:
            v = float(x)
            return round(v, 2) if not np.isnan(v) else 0.0
        except (TypeError, ValueError):
            return 0.0

    details: dict = {
        "early_bull_trend":  bool(early_bull.iloc[-1]),
        "zl_slope_up":       bool(zl_slope.iloc[-1] > 0),
        "above_vwap":        bool(c.iloc[-1] > _flt(vwap.iloc[-1])),
        "bull_pressure":     bool(bull_pres.iloc[-1]),
        "cvd_bull":          bool(cvd_bull.iloc[-1]),
        "vol_expansion":     bool(vol_exp.iloc[-1]),
        "bull_momentum":     bool(bull_mom.iloc[-1]),
        "bull_acceleration": bool(bull_accel.iloc[-1]),
        "bull_trigger":      bool(bull_trig.iloc[-1]),
        "rvol":              round(_flt(rvol.iloc[-1]), 2),
        "rsi":               round(_flt(rsi.iloc[-1]), 1),
        "vwap_dist_atr":     round(_flt(vwap_dist.iloc[-1]), 2),
    }

    return {
        "signal":     sig,
        "bull_score": bs,
        "bear_score": es,
        "buy_signal": is_buy,
        "strong_buy": is_strong,
        "early_buy":  is_early,
        "details":    details,
    }

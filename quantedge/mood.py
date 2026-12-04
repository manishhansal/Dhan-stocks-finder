"""Market mood from Dhan data only: NIFTY/BANKNIFTY trend, India VIX, and breadth + OI bias across the scan."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from .config import Config
from .dhan_client import DhanClient, DhanError
from .signals import Candidate, clip, _sign
from .states import MoodLabel, OIState

# OI states that point to bullish / bearish positioning
BULL_STATES = {OIState.LONG_BUILDUP, OIState.SHORT_COVERING}
BEAR_STATES = {OIState.SHORT_BUILDUP, OIState.LONG_UNWINDING}


@dataclass
class Mood:
    score: float                       # -100 (risk-off) .. +100 (risk-on)
    label: MoodLabel
    comps: dict[str, float] = field(default_factory=dict)
    nifty_pct: float | None = None
    banknifty_pct: float | None = None
    vix: float | None = None
    vix_chg_pct: float | None = None
    adv_pct: float | None = None       # % of scanned F&O stocks up on the day
    above_vwap_pct: float | None = None
    oi_bias: float | None = None       # -1..+1, bullish minus bearish OI states (30 min)
    nifty_er: float | None = None      # trend cleanliness of NIFTY today

    def line(self) -> str:
        f = lambda v, fmt: "n/a" if v is None else format(v, fmt)
        return (f"MOOD {self.label} ({self.score:+.0f}) | NIFTY {f(self.nifty_pct, '+.2f')}%  "
                f"BANKNIFTY {f(self.banknifty_pct, '+.2f')}%  VIX {f(self.vix, '.2f')} ({f(self.vix_chg_pct, '+.1f')}%) | "
                f"breadth {f(self.adv_pct, '.0f')}% up, {f(self.above_vwap_pct, '.0f')}% above VWAP | OI bias {f(self.oi_bias, '+.2f')}")


def fetch_index(client: DhanClient, sid: str, cfg: Config, now: pd.Timestamp) -> pd.DataFrame | None:
    start = (now - timedelta(days=cfg.lookback_days)).replace(hour=9, minute=15, second=0, microsecond=0)
    try:
        df = client.intraday(sid, "IDX_I", "INDEX", cfg.interval_min, start.to_pydatetime().replace(tzinfo=None),
                             now.to_pydatetime().replace(tzinfo=None), oi=False)
    except DhanError:
        return None
    return df if not df.empty else None


def _completed_today(df: pd.DataFrame, cfg: Config, now: pd.Timestamp):
    """Completed in-session bars, split into (all, today, previous)."""
    bar = pd.Timedelta(minutes=cfg.interval_min)
    mins = df.index.hour * 60 + df.index.minute
    df = df[(df.index + bar <= now) & (mins <= 15 * 60 + 25)]        # drops post-close print bars
    if df.empty:
        return None
    d = pd.Series(df.index.date, index=df.index)
    t, prev = df[d == d.iloc[-1]], df[d != d.iloc[-1]]
    if t.empty or prev.empty:
        return None
    return df, t, prev


def index_features(df: pd.DataFrame | None, cfg: Config, now: pd.Timestamp) -> dict | None:
    if df is None:
        return None
    parts = _completed_today(df, cfg, now)
    if parts is None:
        return None
    df, t, prev = parts
    n = len(t)
    close, prev_close = float(t.close.iloc[-1]), float(prev.close.iloc[-1])
    tr = pd.concat([df.high - df.low, (df.high - df.close.shift(1)).abs(), (df.low - df.close.shift(1)).abs()], axis=1).max(axis=1)
    atr = float(tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean().iloc[-1])
    if not atr > 0:
        return None
    ef = float(df.close.ewm(span=cfg.ema_fast, adjust=False).mean().iloc[-1])
    es = float(df.close.ewm(span=cfg.ema_slow, adjust=False).mean().iloc[-1])
    cf = df.close.to_numpy()
    k = min(cfg.roc_long, len(cf) - 1)
    roc = float(cf[-1] - cf[-1 - k]) / atr
    day_pct = (close / prev_close - 1) * 100
    hi, lo = float(t.high.max()), float(t.low.min())
    pos = (close - lo) / (hi - lo) if hi > lo else 0.5
    vol = float(t.volume.sum())
    vwap_sign = 0.0
    if vol > 0:
        tp = (t.high + t.low + t.close) / 3
        vwap_sign = _sign(close - float((tp * t.volume).sum() / vol))
    s = np.r_[float(t.open.iloc[0]), t.close.to_numpy()]
    kk = min(cfg.er_len, len(s) - 1)
    path = float(np.abs(np.diff(s[-1 - kk:])).sum())
    er = abs(float(s[-1] - s[-1 - kk])) / path if path > 0 else 0.0
    a = clip(day_pct * 100)
    b = clip(30 * roc)
    c = clip(30 * (ef - es) / atr + 25 * _sign(close - ef) + 20 * vwap_sign)
    d = clip((pos - 0.5) * 200) if n >= 3 else 0.0
    return {"score": 0.35 * a + 0.30 * b + 0.20 * c + 0.15 * d, "day_pct": day_pct, "er": er, "close": close,
            "prev_close": prev_close}


def vix_features(df: pd.DataFrame | None, cfg: Config, now: pd.Timestamp) -> dict | None:
    if df is None:
        return None
    parts = _completed_today(df, cfg, now)
    if parts is None:
        return None
    _, t, prev = parts
    v, pv = float(t.close.iloc[-1]), float(prev.close.iloc[-1])
    chg = (v / pv - 1) * 100
    return {"score": clip(-chg * 12), "vix": v, "chg": chg}      # rising VIX = fear


def compute_mood(nifty: pd.DataFrame | None, bank: pd.DataFrame | None, vix: pd.DataFrame | None,
                 cands: list[Candidate], cfg: Config, now: pd.Timestamp) -> Mood:
    comps: dict[str, float] = {}
    nf, bf, vf = index_features(nifty, cfg, now), index_features(bank, cfg, now), vix_features(vix, cfg, now)
    if nf and bf:
        comps["index"] = 0.6 * nf["score"] + 0.4 * bf["score"]
    elif nf or bf:
        comps["index"] = (nf or bf)["score"]
    moved = [c for c in cands if c.price_day_pct != 0]
    adv = above = oi_bias = None
    if moved:
        adv = 100.0 * sum(c.price_day_pct > 0 for c in moved) / len(moved)
        above = 100.0 * sum(c.vwap_dist_atr > 0 for c in cands) / len(cands)
        comps["breadth"] = clip(((adv - 50) + (above - 50)))          # two (-50..50) readings, x1 each => -100..100
        bull = sum(c.oi_state in BULL_STATES for c in cands)
        bear = sum(c.oi_state in BEAR_STATES for c in cands)
        if bull + bear:
            oi_bias = (bull - bear) / (bull + bear)
            comps["oi"] = clip(oi_bias * 150)
    if vf:
        comps["vix"] = vf["score"]
    weights = {"index": cfg.mood_w_index, "breadth": cfg.mood_w_breadth, "oi": cfg.mood_w_oi, "vix": cfg.mood_w_vix}
    tw = sum(weights[k] for k in comps)
    score = sum(comps[k] * weights[k] for k in comps) / tw if tw else 0.0
    return Mood(score=score, label=_label(score, cfg), comps=comps,
                nifty_pct=nf["day_pct"] if nf else None, banknifty_pct=bf["day_pct"] if bf else None,
                vix=vf["vix"] if vf else None, vix_chg_pct=vf["chg"] if vf else None,
                adv_pct=adv, above_vwap_pct=above, oi_bias=oi_bias, nifty_er=nf["er"] if nf else None)


def _label(score: float, cfg: Config) -> MoodLabel:
    """Map a continuous mood score to a discrete MoodLabel.

    Transitions:
        |score| < mood_neutral_band  → NEUTRAL
        score > 0, |score| < mood_strong   → BULLISH
        score > 0, |score| ≥ mood_strong   → STRONG_BULLISH
        score < 0, |score| < mood_strong   → BEARISH
        score < 0, |score| ≥ mood_strong   → STRONG_BEARISH
    """
    mag = abs(score)
    if mag < cfg.mood_neutral_band:
        return MoodLabel.NEUTRAL
    if score > 0:
        return MoodLabel.STRONG_BULLISH if mag >= cfg.mood_strong else MoodLabel.BULLISH
    return MoodLabel.STRONG_BEARISH if mag >= cfg.mood_strong else MoodLabel.BEARISH


def smoothed_mood(nifty, bank, vix, frames: list, cands_now: list[Candidate], cfg: Config,
                  now: pd.Timestamp) -> Mood:
    """Weighted average of the mood at this bar and the previous two (0.5/0.3/0.2), so a single noisy
    reading (OI bias and breadth swing between scans) does not flip the market view.

    frames: [(FnoStock, candle DataFrame)] already fetched this scan, so no extra API calls are needed.
    """
    from .signals import analyze
    bar = pd.Timedelta(minutes=cfg.interval_min)
    moods = [compute_mood(nifty, bank, vix, cands_now, cfg, now)]
    for k in (1, 2):
        t = now - k * bar
        past = [c for st, df in frames if (c := analyze(st, df, cfg, t)) is not None]
        if past:
            moods.append(compute_mood(nifty, bank, vix, past, cfg, t))
    w = [0.5, 0.3, 0.2][:len(moods)]
    score = sum(m.score * wi for m, wi in zip(moods, w)) / sum(w)
    cur = moods[0]
    cur.score, cur.label = score, _label(score, cfg)
    return cur


def apply_mood(cands: list[Candidate], mood: Mood | None, cfg: Config) -> None:
    """Rank aligned signals higher; make counter-mood signals earn their place via relative strength."""
    if mood is None:
        return
    ref = mood.nifty_pct if mood.nifty_pct is not None else 0.0
    strength = abs(mood.score) / 100
    for c in cands:
        c.rel_strength = c.price_day_pct - ref
        s = 1.0 if c.composite > 0 else -1.0
        side = "LONG" if s > 0 else "SHORT"
        aligned = s * mood.score > 0
        if abs(mood.score) >= cfg.mood_neutral_band:
            c.mood_adj = cfg.mood_bonus_max * strength * (1 if aligned else -1)
            if not aligned and abs(mood.score) >= cfg.mood_strong:
                fails = c.fails_long if s > 0 else c.fails_short
                if s * c.rel_strength < cfg.mood_counter_rs:
                    fails.append(f"against {mood.label} market without relative strength (RS {c.rel_strength:+.2f}% vs NIFTY)")
                if s * c.composite < cfg.min_composite + cfg.mood_counter_extra:
                    fails.append(f"counter-mood needs composite >= {cfg.min_composite + cfg.mood_counter_extra:.0f}")
        c.final_score = abs(c.composite) + c.mood_adj

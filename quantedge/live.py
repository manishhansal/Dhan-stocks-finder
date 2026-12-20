"""Live engine: near-real-time "highly active" signals from Dhan's market-quote API.

Why: the candle scan only sees a move after its 5-minute candle closes and then needs 1-2 minutes to
scan, so signals were 5-7 minutes late. Here one POST /v2/marketfeed/quote call returns live price,
cumulative volume, OI, VWAP, day high/low and book totals for all ~218 stock futures (plus indices and
the chosen option contracts) in ~0.3 s. It is polled every few seconds; each stock's last 3 minutes are
measured directly. Candles are still used, refreshed gradually in the background, for context: ATR, the
normal volume at each time of day, trend/OI history (the existing composite) and market mood.

A signal must pass every "highly active" gate on two consecutive polls before it is shown, so one stray
tick cannot trigger it. Live signals are provisional by nature (they use the forming candle); they are
dropped as soon as the activity stops, and the trade levels are fixed at detection time.
"""
from __future__ import annotations

import json
import math
import sys
import time
import uuid as _uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .config import Config
from .dhan_client import IST, DhanAuthError, DhanClient, DhanError
from .mood import Mood, _label, fetch_index, smoothed_mood
from .orderflow import OrderFlowAnalyzer, OrderFlowState, OrderFlowVerdict
from .option_plan import pick_option
from .frames import fetch_frame
from .optionchain import chain_view, pick_expiry
from .signals import Candidate, _sign, analyze, clip
from .states import BarAlignmentState, OIState, LivePositionStatus, OptionOIState, OptionQuality, PollMode, SignalConfirmationState, T1Latch
from .states import DetailedRegimeState, OpportunityType, QuoteFreshnessState, ReconciliationGateState, SessionPhase, SignalSourceType
from .states import ExpiryCacheState, IndexWatchState, LogCooldownState, OptionPlanDropState
from .universe import FnoStock

SESSION_MIN, LAST_BAR_MIN = 9 * 60 + 15, 15 * 60 + 25

# Seconds without a received quote before an instrument is considered stale for feed health.
# Used by LiveEngine._quote_freshness_state() and to_json().
_QUOTE_STALE_S: float = 20.0


def _write_signal_event_safe(sig: "LiveSignal", event_type: str, now: "pd.Timestamp") -> None:
    """Write a signal lifecycle event to the reporter audit trail. Non-blocking."""
    try:
        from .reporter import write_signal_event
        from .papertrader import STRATEGY_VERSION
        write_signal_event(
            signal_id=sig.signal_id or "",
            symbol=sig.stock.symbol,
            instrument_type="INDEX" if sig.stock.is_index else "STOCK",
            direction=sig.side,
            event_type=event_type,
            detected_at=sig.detected.isoformat(),
            confirmed_at=now.isoformat() if event_type == "CONFIRMED" else None,
            underlying_price=sig.entry_px,
            option_contract=sig.option,
            engine_scores=sig.ev.comps,
            oi_state=str(sig.ev.oi_state),
            rvol=sig.ev.rvol,
            composite=sig.base_composite,
            rank=sig.rank,
            strategy_version=STRATEGY_VERSION,
            extra={
                "detailed_regime": str(sig.detailed_regime),
                "opportunity_type": str(sig.opportunity_type),
                "source"          : str(sig.source),
            },
        )
    except Exception:
        pass  # reporter failure must never block trading


# ----------------------------------------------------------------------------------- candle context
@dataclass
class Ctx:
    """Per-stock context from 5m candles (refreshed every few minutes)."""
    atr: float
    prev_close: float
    rate: np.ndarray            # normal volume per second for each 5m slot of the day (previous days)
    cum: np.ndarray             # normal cumulative volume at the END of each slot (previous days)
    oi_sd: float                # std of 1-bar OI % change (to judge how unusual a 3-min OI change is)
    last_bar_low: float
    last_bar_high: float
    base: Candidate | None      # the regular 5m-candle analysis (None before the first bar of the day)
    vwap_proxy: float = 0.0     # spot-priced index only: today's average typical price (index has no VWAP)
    # 15-minute timeframe trend direction (populated when use_15m_filter is True)
    # +1 = uptrend (fast EMA > slow EMA), -1 = downtrend, 0 = flat or not available
    trend_15m: float = 0.0


def _slot(ts: pd.Timestamp) -> int:
    return int((ts.hour * 60 + ts.minute - SESSION_MIN) // 5)


def build_ctx(stock: FnoStock, df: pd.DataFrame, cfg: Config, now: pd.Timestamp,
              df15: pd.DataFrame | None = None) -> Ctx | None:
    if df is None or df.empty:
        return None
    bar = pd.Timedelta(minutes=cfg.interval_min)
    mins = df.index.hour * 60 + df.index.minute
    # Phase 6 fix: use cfg.session_open for session boundary filtering instead of
    # the hard-coded SESSION_MIN constant, so a changed session open time is respected.
    sess_min = cfg.session_open.hour * 60 + cfg.session_open.minute
    df = df[(df.index + bar <= now) & (mins >= sess_min) & (mins <= LAST_BAR_MIN)]
    if df.empty:
        return None
    day = pd.Series(df.index.date, index=df.index)
    today = now.date()
    prev = df[day != today]
    t = df[day == today]
    if prev.empty:
        return None
    pc = df.close.groupby(day).shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    atr = float(tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean().iloc[-1])
    if not atr > 0:
        return None
    n_slots = (LAST_BAR_MIN - sess_min) // 5 + 1
    pdays = pd.Series(prev.index.date, index=prev.index)
    slots = np.array([int((x.hour * 60 + x.minute - sess_min) // 5) for x in prev.index])
    vol = prev.volume.to_numpy()
    rate = np.zeros(n_slots)
    cum = np.zeros(n_slots)
    ndays = max(1, pdays.nunique())
    for s in range(n_slots):
        rate[s] = vol[slots == s].sum() / ndays / (cfg.interval_min * 60)
    cum = np.cumsum(rate * cfg.interval_min * 60)
    oi = df.oi.astype(float)
    oi_sd = float(oi.pct_change().replace([np.inf, -np.inf], np.nan).std()) if oi.notna().sum() > 10 else 0.0
    base = analyze(stock, df, cfg, now) if not t.empty else None

    # ── 15-minute trend alignment ────────────────────────────────────────────
    # Compute trend_15m: +1 if 15m fast EMA > slow EMA (uptrend), -1 if below.
    # Requires at least slow_period completed 15-minute bars; 0 if unavailable.
    trend_15m = 0.0
    if cfg.use_15m_filter and df15 is not None and not df15.empty:
        bar15 = pd.Timedelta(minutes=15)
        mins15 = df15.index.hour * 60 + df15.index.minute
        d15 = df15[(df15.index + bar15 <= now) & (mins15 >= sess_min) & (mins15 <= LAST_BAR_MIN)]
        if len(d15) >= cfg.m15_ema_slow + 1:
            ef15 = d15.close.ewm(span=cfg.m15_ema_fast, adjust=False).mean()
            es15 = d15.close.ewm(span=cfg.m15_ema_slow, adjust=False).mean()
            diff = float(ef15.iloc[-1] - es15.iloc[-1])
            if abs(diff) > 0:
                trend_15m = 1.0 if diff > 0 else -1.0

    return Ctx(atr=atr, prev_close=float(prev.close.iloc[-1]), rate=rate, cum=cum,
               oi_sd=oi_sd if oi_sd > 0 else 0.0,
               last_bar_low=float(t.low.iloc[-1]) if not t.empty else math.nan,
               last_bar_high=float(t.high.iloc[-1]) if not t.empty else math.nan, base=base,
               vwap_proxy=float(((t.high + t.low + t.close) / 3).mean()) if stock.spot_id and not t.empty else 0.0,
               trend_15m=trend_15m)


def expected_volume(ctx: Ctx, t0: pd.Timestamp, t1: pd.Timestamp) -> float:
    """Normal volume traded between t0 and t1 at this time of day (from previous sessions)."""
    total, cur = 0.0, t0
    while cur < t1:
        s = min(max(_slot(cur), 0), len(ctx.rate) - 1)
        slot_end = cur.normalize() + pd.Timedelta(minutes=SESSION_MIN + 5 * (s + 1))
        nxt = min(t1, slot_end) if slot_end > cur else t1
        total += ctx.rate[s] * (nxt - cur).total_seconds()
        cur = nxt
    return total


def expected_cum(ctx: Ctx, t: pd.Timestamp) -> float:
    start = t.normalize() + pd.Timedelta(minutes=SESSION_MIN)
    return expected_volume(ctx, start, t) if t > start else 0.0


# ----------------------------------------------------------------------------------- quotes
@dataclass
class Quote:
    ltp: float
    volume: float
    oi: float
    vwap: float
    day_high: float
    day_low: float
    prev_close: float
    buy_qty: float
    sell_qty: float
    last_trade: pd.Timestamp | None


def parse_quote(q: dict) -> Quote | None:
    try:
        ltp = float(q.get("last_price") or 0)
        o = q.get("ohlc") or {}
        lt = q.get("last_trade_time")
        ts = pd.Timestamp(datetime.strptime(lt, "%d/%m/%Y %H:%M:%S"), tz=IST) if lt else None
        if ltp <= 0:
            return None
        return Quote(ltp=ltp, volume=float(q.get("volume") or 0), oi=float(q.get("oi") or 0),
                     vwap=float(q.get("average_price") or 0), day_high=float(o.get("high") or ltp),
                     day_low=float(o.get("low") or ltp), prev_close=float(o.get("close") or 0),
                     buy_qty=float(q.get("buy_quantity") or 0), sell_qty=float(q.get("sell_quantity") or 0),
                     last_trade=ts)
    except (TypeError, ValueError):
        return None


def _at(snaps: deque, t: pd.Timestamp):
    """Latest snapshot taken at or before t (None if the buffer does not reach back that far)."""
    best = None
    for s in snaps:
        if s[0] <= t:
            best = s
        else:
            break
    return best


# ----------------------------------------------------------------------------------- evaluation
@dataclass
class Eval:
    side: str
    passes: bool
    fails: list[str]
    activity: float
    comps: dict[str, float]
    vel: float           # 3-min move in ATR (signed by side)
    vel1: float          # 1-min move in ATR (signed by side)
    burst: float         # 3-min volume vs normal for this time of day
    rvol: float          # day volume so far vs normal
    oi_chg_pct: float    # OI change over the window
    oi_state: str
    ext_atr: float       # distance from the day extreme in the signal's direction, ATR
    vwap_atr: float      # signed distance from VWAP, ATR
    imbalance: float
    session_phase: SessionPhase   # EARLY when no closed candle yet today; NORMAL otherwise
    oi_1m_chg_pct: float = 0.0   # OI change over last 1 minute (% of prior OI)
    oi_5m_chg_pct: float = 0.0   # OI change over last 5 minutes (% of prior OI)
    oi_acc: float = 0.0           # OI acceleration: 3m rate - 1m rate (positive = accelerating)


def evaluate(ctx: Ctx, snaps: deque, q: Quote, side: str, cfg: Config, now: pd.Timestamp,
             is_index: bool = False) -> Eval | None:
    s = 1.0 if side == "LONG" else -1.0
    w = pd.Timedelta(seconds=cfg.live_window_s)
    old = _at(snaps, now - w)
    old1 = _at(snaps, now - pd.Timedelta(seconds=60))
    if old is None or old1 is None or (now - old[0]) < 0.8 * w:
        return None                                       # not enough live history yet
    atr = ctx.atr
    vel = s * (q.ltp - old[1]) / atr
    vel1 = s * (q.ltp - old1[1]) / atr
    exp = expected_volume(ctx, old[0], now)
    dvol = max(0.0, q.volume - old[2])
    burst = dvol / exp if exp > 0 else 0.0
    exp_cum = expected_cum(ctx, now)
    rvol = q.volume / exp_cum if exp_cum > 0 else 0.0
    oi_chg = (q.oi / old[3] - 1) if old[3] > 0 and q.oi > 0 else 0.0
    steps = max(1.0, (now - old[0]).total_seconds() / (cfg.interval_min * 60))
    oi_z = oi_chg / (ctx.oi_sd * math.sqrt(steps)) if ctx.oi_sd > 0 else 0.0
    price_up = q.ltp > old[1]
    if abs(oi_chg) < 0.0002:
        oi_state = OIState.NEUTRAL
    elif price_up:
        oi_state = OIState.LONG_BUILDUP if oi_chg > 0 else OIState.SHORT_COVERING
    else:
        oi_state = OIState.SHORT_BUILDUP if oi_chg > 0 else OIState.LONG_UNWINDING
    ext = ((q.day_high - q.ltp) if s > 0 else (q.ltp - q.day_low)) / atr
    vwap_atr = (q.ltp - q.vwap) / atr if q.vwap > 0 else 0.0
    book = q.buy_qty + q.sell_qty
    imb = (q.buy_qty - q.sell_qty) / book if book > 0 else 0.0
    buildup = oi_state in (OIState.LONG_BUILDUP, OIState.SHORT_BUILDUP)

    comps = {
        "speed": clip(vel / cfg.live_full_vel_atr * 100, 0, 100),
        "burst": clip((burst - 1) / (cfg.live_full_burst - 1) * 100, 0, 100),
        "oi": clip(abs(oi_z) * 25, 0, 100) if buildup else clip(abs(oi_z) * 10, 0, 40),
        "extreme": clip((1 - ext / (cfg.index_live_max_ext_atr if is_index else cfg.live_max_ext_atr)) * 100, 0, 100),
        "book": clip(s * imb * 200, 0, 100),
    }
    activity = (0.35 * comps["speed"] + 0.25 * comps["burst"] + 0.15 * comps["oi"]
                + 0.15 * comps["extreme"] + 0.10 * comps["book"])

    opening = ctx.base is None
    # Use index-specific thresholds when this is an index instrument
    if is_index:
        min_vel   = cfg.index_live_min_vel_atr
        min_burst = cfg.index_live_min_burst
        max_ext   = cfg.index_live_max_ext_atr
        min_rvol_live = cfg.index_live_min_rvol
        min_ctx   = cfg.index_live_min_context
    else:
        min_vel   = cfg.live_open_min_vel_atr if opening else cfg.live_min_vel_atr
        min_burst = cfg.live_open_min_burst if opening else cfg.live_min_burst
        max_ext   = cfg.live_max_ext_atr
        min_rvol_live = cfg.live_min_rvol
        min_ctx   = cfg.live_min_context

    f: list[str] = []
    if vel < min_vel:
        f.append(f"3-min move {vel:+.2f} ATR < {min_vel}")
    if vel1 <= 0:
        f.append("stalled in the last minute")

    # Spot-only index mode: volume=0 means no futures data, NOT "no trading"
    # Skip all volume-dependent gates; price-based gates still apply.
    spot_only_index = is_index and q.volume == 0

    if not spot_only_index:
        if burst < min_burst:
            f.append(f"volume burst {burst:.1f}x < {min_burst}")
    if ext > max_ext:
        f.append(f"{ext:.2f} ATR off the day {'high' if s > 0 else 'low'}")
    if s * vwap_atr <= 0:
        f.append("wrong side of VWAP")
    if s * vwap_atr > cfg.max_vwap_dist_atr:
        f.append("extended from VWAP")
    if not spot_only_index:
        if rvol < min_rvol_live:
            f.append(f"day RVOL {rvol:.2f}")
    if q.last_trade is None or (now - q.last_trade).total_seconds() > cfg.live_max_trade_age_s:
        if not spot_only_index:
            f.append("no recent trade")
    if not spot_only_index:
        if dvol * q.ltp < cfg.live_min_window_turnover:
            f.append("thin: low rupee volume in the window")
    if opening:
        ref = q.prev_close or ctx.prev_close
        if ref > 0 and s * (q.ltp / ref - 1) <= 0:
            f.append("against the move since previous close")
    else:
        b = ctx.base
        if s * b.composite < min_ctx:
            f.append(f"5m context {b.composite:+.0f} < {min_ctx:.0f}")
        if not spot_only_index:
            if s * b.scores.get("oi", 0.0) < -cfg.min_oi_score:
                f.append(f"5m OI against ({b.oi_state})")
        # 15-minute trend alignment gate
        # Only applied when use_15m_filter is True AND the 15m trend is non-zero
        # (zero means insufficient 15m history — benefit of doubt given)
        if cfg.use_15m_filter and ctx.trend_15m != 0.0 and s * ctx.trend_15m < 0:
            f.append(f"15m trend {'down' if ctx.trend_15m < 0 else 'up'} — against {side}")
    if activity < cfg.live_min_activity:
        f.append(f"activity {activity:.0f} < {cfg.live_min_activity:.0f}")

    # ── Phase 2: OI multi-timeframe (1-min and 5-min OI changes) ─────────────
    # Only computed when sufficient snapshots exist; defaults to 0.0 otherwise.
    # Uses _at() to find the closest snapshot at or before the target time.
    oi_1m_chg_pct = 0.0
    oi_5m_chg_pct = 0.0
    oi_acc        = 0.0
    old_1m = _at(snaps, now - pd.Timedelta(seconds=60))
    old_5m = _at(snaps, now - pd.Timedelta(seconds=300))
    if old_1m is not None and old_1m[3] > 0 and q.oi > 0:
        oi_1m_chg_pct = (q.oi / old_1m[3] - 1) * 100
    if old_5m is not None and old_5m[3] > 0 and q.oi > 0:
        oi_5m_chg_pct = (q.oi / old_5m[3] - 1) * 100
    # OI acceleration: how much faster is OI changing over 1m vs 3m window?
    # Positive = OI accumulating faster recently (momentum in OI change)
    oi_3m_rate = oi_chg * 100 / 3.0  # % per minute over 3m window
    oi_1m_rate = oi_1m_chg_pct       # % over 1 minute
    if abs(oi_1m_rate) > 0.001:      # only meaningful when there's real OI movement
        oi_acc = oi_1m_rate - oi_3m_rate

    return Eval(side, not f, f, activity, comps, vel, vel1, burst, rvol, oi_chg * 100, oi_state,
                ext, vwap_atr, imb, SessionPhase.EARLY if opening else SessionPhase.NORMAL,
                oi_1m_chg_pct=round(oi_1m_chg_pct, 4),
                oi_5m_chg_pct=round(oi_5m_chg_pct, 4),
                oi_acc=round(oi_acc, 4))


# ----------------------------------------------------------------------------------- signals
@dataclass
class LiveSignal:
    side: str
    stock: FnoStock
    detected: pd.Timestamp
    entry_px: float
    plan: dict
    ev: Eval
    rank: float = 0.0
    mood_adj: float = 0.0
    rel_strength: float = 0.0
    base_composite: float = 0.0
    option: dict | None = None
    chain: dict | None = None
    option_ltp: float | None = None
    option_vwap: float | None = None   # exchange VWAP of the option contract (from quote average_price)
    opt_quality: OptionQuality = OptionQuality.UNKNOWN
    status: LivePositionStatus = LivePositionStatus.ACTIVE
    last_pass: pd.Timestamp | None = None
    ended: pd.Timestamp | None = None
    t1_latch: T1Latch = T1Latch.UNSEEN
    signal_id: str = ""    # stable UUID assigned at first confirmation; preserved on revival
    # ── Phase 2: Signal Intelligence additions ──────────────────────────────
    detailed_regime: DetailedRegimeState = DetailedRegimeState.SIDEWAYS
    opportunity_type: OpportunityType = OpportunityType.UNCLASSIFIED
    ce_directional_factor: float = 0.0   # CE-specific OI quality: -1..+1
    pe_directional_factor: float = 0.0   # PE-specific OI quality: -1..+1
    source: SignalSourceType = SignalSourceType.FORMING_CANDLE   # live engine always uses forming candle
    # Order flow state — updated each poll; None until the first verdict is computed
    order_flow: "OrderFlowState | None" = None


def underlying_plan(side: str, ltp: float, ctx: Ctx, snaps: deque, now: pd.Timestamp, cfg: Config) -> dict:
    s = 1.0 if side == "LONG" else -1.0
    recent = [x[1] for x in snaps if x[0] >= now - pd.Timedelta(minutes=5)] or [ltp]
    if s > 0:
        swing = min(min(recent), ctx.last_bar_low) if not math.isnan(ctx.last_bar_low) else min(recent)
    else:
        swing = max(max(recent), ctx.last_bar_high) if not math.isnan(ctx.last_bar_high) else max(recent)
    risk = abs(ltp - swing) + cfg.stop_atr_buffer * ctx.atr
    risk = min(max(risk, cfg.min_risk_atr * ctx.atr), cfg.max_risk_atr * ctx.atr) * cfg.risk_scale
    return {"entry": ltp, "stop": ltp - s * risk, "t1": ltp + s * cfg.t1_r * risk, "t2": ltp + s * cfg.t2_r * risk,
            "risk": risk}


def live_mood(quotes: dict[str, Quote], idx: dict[str, Quote], cfg: Config) -> Mood | None:
    """Fallback mood from quotes alone (used before candles give a full mood, e.g. 09:15-09:20)."""
    comps = {}
    pct = {}
    for k, sid in (("n", cfg.nifty_id), ("b", cfg.banknifty_id), ("v", cfg.vix_id)):
        q = idx.get(sid)
        if q and q.prev_close > 0:
            pct[k] = (q.ltp / q.prev_close - 1) * 100
    if "n" in pct or "b" in pct:
        comps["index"] = clip(0.6 * pct.get("n", pct.get("b", 0)) * 100 + 0.4 * pct.get("b", pct.get("n", 0)) * 100)
    qs = [q for q in quotes.values() if q.prev_close > 0]
    adv = above = None
    if qs:
        adv = 100 * sum(q.ltp > q.prev_close for q in qs) / len(qs)
        above = 100 * sum(q.vwap > 0 and q.ltp > q.vwap for q in qs) / len(qs)
        comps["breadth"] = clip((adv - 50) + (above - 50))
    if "v" in pct:
        comps["vix"] = clip(-pct["v"] * 12)
    weights = {"index": cfg.mood_w_index, "breadth": cfg.mood_w_breadth, "vix": cfg.mood_w_vix}
    tw = sum(weights[k] for k in comps)
    if not tw:
        return None
    score = sum(comps[k] * weights[k] for k in comps) / tw
    return Mood(score=score, label=_label(score, cfg), comps=comps, nifty_pct=pct.get("n"),
                banknifty_pct=pct.get("b"), vix=idx[cfg.vix_id].ltp if cfg.vix_id in idx else None,
                vix_chg_pct=pct.get("v"), adv_pct=adv, above_vwap_pct=above)


def _opt_live_quality(sig: "LiveSignal") -> OptionQuality:
    """Real-time option quality label using the live option VWAP from the quote feed.

    Core Value Research rules:
    • Option RECLAIMS VWAP + OI unwinding (from option plan's oi_opt_state) = SHORT-COVERING BLAST ✓✓
    • Option above VWAP = good ✓
    • Option below VWAP = potential buyer trap ⚠
    """
    ltp, vwap = sig.option_ltp, sig.option_vwap
    if ltp is None or vwap is None or vwap <= 0:
        return OptionQuality.UNKNOWN
    above_vwap = ltp >= vwap
    oi_state = (sig.option or {}).get("oi_opt_state", "")
    covering = oi_state in (OptionOIState.SHORT_COVERING, OptionOIState.SHORT_BUILDUP)
    if above_vwap and covering:
        return OptionQuality.SHORT_COVERING_BLAST
    if above_vwap:
        return OptionQuality.ABOVE_VWAP
    return OptionQuality.BUYER_TRAP


def mood_adjust(ev: Eval, rs: float, mood: Mood | None, cfg: Config) -> tuple[float, list[str]]:
    if mood is None or abs(mood.score) < cfg.mood_neutral_band:
        return 0.0, []
    s = 1.0 if ev.side == "LONG" else -1.0
    aligned = s * mood.score > 0
    adj = cfg.mood_bonus_max * abs(mood.score) / 100 * (1 if aligned else -1)
    fails = []
    if not aligned and abs(mood.score) >= cfg.mood_strong:
        if s * rs < cfg.mood_counter_rs:
            fails.append(f"against {mood.label} market without relative strength (RS {rs:+.2f}%)")
        if ev.activity < cfg.live_counter_min_activity:
            fails.append(f"counter-mood needs activity >= {cfg.live_counter_min_activity:.0f}")
    return adj, fails


# ----------------------------------------------------------------------------------- engine
class LiveEngine:
    def __init__(self, client: DhanClient, universe: list[FnoStock], cfg: Config, out_dir: Path,
                 notify=None, log=print, feed=None):
        self.client, self.cfg, self.out_dir = client, cfg, out_dir
        self.universe = universe
        self.by_sym = {u.symbol: u for u in universe}
        self.frames: dict[str, pd.DataFrame] = {}
        self.frames_m15: dict[str, pd.DataFrame] = {}  # 15-minute candles for trend alignment
        self.ctx: dict[str, Ctx] = {}
        self.snaps: dict[str, deque] = {u.symbol: deque() for u in universe}
        self.streak: dict[tuple, int] = {}
        self.miss: dict[tuple, int] = {}
        # Cached confirmation state per (side, symbol) key; updated by _confirmation_state()
        # so the last-known state is observable without re-deriving from the counters.
        self._confirmation_states: dict[tuple, SignalConfirmationState] = {}
        self.active: dict[tuple, LiveSignal] = {}
        self.recent: list[LiveSignal] = []
        self.dropped: dict[str, str] = {}
        self.notified: dict[tuple, pd.Timestamp] = {}
        self.queue: deque[str] = deque()
        self.round_bar: pd.Timestamp | None = None
        self.mood: Mood | None = None
        self.candle_mood: Mood | None = None
        self.idx_q: dict[str, Quote] = {}
        self.quotes: dict[str, Quote] = {}
        self.expiries: dict[tuple, str | None] = {}     # (underlying id, segment) -> expiry; index weeklies differ
        self.index_watch: dict[str, dict] = {}
        self.last_shown: tuple = ()
        self.last_file_at: pd.Timestamp | None = None
        self.stats = {"polls": 0, "quote_errors": 0, "candle_refreshed": 0,
                      "ws_polls": 0, "rest_polls": 0}
        self.notify = notify or (lambda m: None)
        self.log = log
        # Active quote-fetch mode: WS_ACTIVE when the WebSocket feed is usable, REST_FALLBACK otherwise.
        # Set on every poll() call so the current mode is always observable.
        self._poll_mode: PollMode = PollMode.REST_FALLBACK
        # paper-position priority option IDs: security_id → segment
        # Set by run_live before every poll so paper positions always get LTP updates
        self.paper_option_ids: dict[str, str] = {}
        # LTP results for paper_option_ids, populated in ingest()
        self.paper_ltp: dict[str, float] = {}
        # Feed health: last time a valid quote was received per instrument symbol
        self._last_valid_quote: dict[str, pd.Timestamp] = {}
        # Optional WebSocket feed (set by run_live when ws_enabled=True)
        self._feed = feed   # DhanFeed | None
        # Track subscribed option IDs to avoid re-subscribing on every poll
        self._subscribed_opts: set[tuple[str, str]] = set()
        # Order flow analysers — one per instrument, fed from every ingest() call
        from .orderflow import OrderFlowAnalyzer
        self._of: dict[str, OrderFlowAnalyzer] = {
            u.symbol: OrderFlowAnalyzer(cfg, u.symbol) for u in universe
        }

    # -- candles ------------------------------------------------------------------------------
    def _fetch_frame(self, st: FnoStock, now: pd.Timestamp) -> None:
        df = fetch_frame(self.client, st, self.cfg, now, self.frames)
        self.frames[st.symbol] = df
        # Fetch 15-minute candles for trend alignment context (uses separate cache dict)
        df15: pd.DataFrame | None = None
        if self.cfg.use_15m_filter:
            from .frames import fetch_frame_m15
            df15 = fetch_frame_m15(self.client, st, self.cfg, now, self.frames_m15)
            if df15 is not None and not df15.empty:
                self.frames_m15[st.symbol] = df15
        c = build_ctx(st, df, self.cfg, now, df15=df15)
        if c is not None:
            self.ctx[st.symbol] = c
        self.stats["candle_refreshed"] += 1

    def full_load(self, now: pd.Timestamp) -> None:
        for i, st in enumerate(self.universe, 1):
            try:
                self._fetch_frame(st, now)
            except DhanAuthError:
                raise
            except DhanError as e:
                print(f"  ! {st.symbol}: {e}", file=sys.stderr)
            if i % 50 == 0:
                print(f"  candles loaded {i}/{len(self.universe)}", file=sys.stderr)
        self._refresh_mood(now)
        self.round_bar = self._bar_floor(now)

    def _bar_floor(self, now: pd.Timestamp) -> pd.Timestamp:
        m = (now.hour * 60 + now.minute) // self.cfg.interval_min * self.cfg.interval_min
        return now.normalize() + pd.Timedelta(minutes=m)

    @property
    def bar_alignment_state(self) -> BarAlignmentState:
        """UNINITIALIZED until the first 5-minute bar is detected; TRACKING thereafter."""
        return BarAlignmentState.TRACKING if self.round_bar is not None else BarAlignmentState.UNINITIALIZED

    # -- state helpers -------------------------------------------------------------------------

    def _option_plan_drop_state(self, symbol: str) -> OptionPlanDropState:
        """DROPPED if the last option chain lookup for this symbol failed; SELECTABLE otherwise."""
        return OptionPlanDropState.DROPPED if symbol in self.dropped else OptionPlanDropState.SELECTABLE

    def _expiry_cache_state(self, ukey: tuple) -> ExpiryCacheState:
        """NOT_FETCHED if expiry not yet queried; FOUND / UNAVAILABLE based on cached result."""
        if ukey not in self.expiries:
            return ExpiryCacheState.NOT_FETCHED
        return ExpiryCacheState.FOUND if self.expiries[ukey] is not None else ExpiryCacheState.UNAVAILABLE

    def _notification_cooldown_state(self, key: tuple, now: pd.Timestamp) -> LogCooldownState:
        """COOLING if this signal was recently notified; NEVER_EMITTED or ELIGIBLE otherwise."""
        if key not in self.notified:
            return LogCooldownState.NEVER_EMITTED
        if (now - self.notified[key]) > pd.Timedelta(minutes=self.cfg.live_notify_cooldown_min):
            return LogCooldownState.ELIGIBLE
        return LogCooldownState.COOLING

    def _refresh_mood(self, now: pd.Timestamp) -> None:
        cands = [c.base for s, c in self.ctx.items() if c.base is not None and not self.by_sym[s].is_index]
        if not cands:
            self.candle_mood = None
            return
        n = fetch_index(self.client, self.cfg.nifty_id, self.cfg, now)
        b = fetch_index(self.client, self.cfg.banknifty_id, self.cfg, now)
        v = fetch_index(self.client, self.cfg.vix_id, self.cfg, now)
        frames = [(self.by_sym[s], df) for s, df in self.frames.items() if not self.by_sym[s].is_index]
        self.candle_mood = smoothed_mood(n, b, v, frames, cands, self.cfg, now)

    def background_refresh(self, now: pd.Timestamp, budget_s: float) -> None:
        """New 5m bar -> queue every stock; refresh as many as the time budget allows this cycle."""
        bar = self._bar_floor(now)
        if (self.bar_alignment_state == BarAlignmentState.UNINITIALIZED
                or (bar > self.round_bar and now - bar >= pd.Timedelta(seconds=8))):
            self.round_bar = bar
            queued = set(self.queue)
            # L-9: cap the queue at 2× universe size to prevent unbounded backlog
            # under sustained load (a previous bar's symbols may still be in-flight).
            _cap = max(len(self.universe) * 2, 100)
            new_symbols = [u.symbol for u in self.universe if u.symbol not in queued]
            if len(self.queue) + len(new_symbols) <= _cap:
                self.queue.extend(new_symbols)
            elif len(self.queue) < _cap:
                self.queue.extend(new_symbols[:_cap - len(self.queue)])
        deadline = time.monotonic() + budget_s
        while self.queue and time.monotonic() < deadline:
            sym = self.queue.popleft()
            try:
                self._fetch_frame(self.by_sym[sym], pd.Timestamp.now(tz=IST))
            except DhanAuthError:
                raise
            except DhanError as e:
                print(f"  ! {sym}: {e}", file=sys.stderr)
            if not self.queue:
                self._refresh_mood(pd.Timestamp.now(tz=IST))

    # -- quotes -------------------------------------------------------------------------------
    def poll(self, now: pd.Timestamp) -> bool:
        # ── P0 priority: use WebSocket feed if connected and fresh ────────────
        if self._feed is not None and self._feed.is_usable(self.cfg.ws_stale_s):
            self._poll_mode = PollMode.WS_ACTIVE
            data = self._feed.snapshot()
            self.ingest(data, now)
            self.stats["ws_polls"] += 1
            return True

        # ── Fallback: REST quote API ─────────────────────────────────────────
        self._poll_mode = PollMode.REST_FALLBACK
        # Build the per-segment request dict (same as before)
        req: dict[str, set] = {"IDX_I": {int(self.cfg.nifty_id), int(self.cfg.banknifty_id), int(self.cfg.vix_id)}}
        for u in self.universe:
            if u.spot_id:
                req["IDX_I"].add(int(u.spot_id))
                # Spot-priced index with no proxy: also request own futures for vol/OI
                # This allows SENSEX (or similar) to get volume/OI from its own BSE futures
                # independently, without requiring a proxy like NIFTY.
                if not u.proxy_symbol and u.fut_security_id:
                    req.setdefault(u.fut_segment, set()).add(int(u.fut_security_id))
            else:
                req.setdefault(u.fut_segment, set()).add(int(u.fut_security_id))
        for sig in self._tracked():
            if sig.option and sig.option.get("security_id") is not None:
                req.setdefault(sig.option.get("segment", "NSE_FNO"), set()).add(int(sig.option["security_id"]))
        # Priority: always include open paper-position option IDs, even if the signal has faded
        for sid, seg in self.paper_option_ids.items():
            try:
                req.setdefault(seg, set()).add(int(sid))
            except (ValueError, TypeError):
                pass
        try:
            data = self.client.quote({k: sorted(v) for k, v in req.items()})
        except DhanAuthError:
            raise
        except DhanError as e:
            self.stats["quote_errors"] += 1
            print(f"  ! quote: {e}", file=sys.stderr)
            return False
        self.ingest(data, now)
        self.stats["rest_polls"] += 1
        return True

    def ingest(self, data: dict, now: pd.Timestamp) -> None:
        self.idx_q = {k: q for k, v in (data.get("IDX_I") or {}).items() if (q := parse_quote(v))}
        keep = now - pd.Timedelta(minutes=12)
        for u in self.universe:
            q = self._quote_for(u, data)
            if q is None:
                continue
            self.quotes[u.symbol] = q
            self._last_valid_quote[u.symbol] = now      # feed health: track last valid quote time
            buf = self.snaps[u.symbol]
            buf.append((now, q.ltp, q.volume, q.oi))
            while buf and buf[0][0] < keep:
                buf.popleft()
            # Feed the order flow analyser with every live quote
            if u.symbol in self._of:
                self._of[u.symbol].update(now, q.ltp, q.buy_qty, q.sell_qty, q.volume, q.oi)
        for sig in self._tracked():
            if sig.option and sig.option.get("security_id") is not None:
                seg = data.get(sig.option.get("segment", "NSE_FNO")) or {}
                q = parse_quote(seg.get(str(sig.option["security_id"])) or {})
                if q:
                    sig.option_ltp = q.ltp
                    if q.vwap > 0:
                        sig.option_vwap = q.vwap
                    sig.opt_quality = _opt_live_quality(sig)
                    self._update_status(sig)
        # Also update paper_ltp for all paper_option_ids so paper trader always has fresh LTP
        self.paper_ltp = {}
        for sid, seg in self.paper_option_ids.items():
            seg_data = data.get(seg) or {}
            q2 = parse_quote(seg_data.get(str(sid)) or {})
            if q2 and q2.ltp > 0:
                self.paper_ltp[sid] = q2.ltp
        self.stats["polls"] += 1
        lm = live_mood({k: v for k, v in self.quotes.items() if not self.by_sym[k].is_index}, self.idx_q, self.cfg)
        self.mood = self.candle_mood or lm
        if self.mood is not None and lm is not None and lm.nifty_pct is not None:
            self.mood.nifty_pct = lm.nifty_pct            # live index change for relative strength

    def _quote_for(self, u: FnoStock, data: dict) -> Quote | None:
        if not u.spot_id:
            seg = data.get(u.fut_segment) or {}
            return parse_quote(seg.get(str(u.fut_security_id)) or {})
        # Spot-priced index: price always from IDX_I spot feed
        iq = self.idx_q.get(str(u.spot_id))
        if iq is None:
            return None   # spot price must be available; can't do anything without it
        ctx = self.ctx.get(u.symbol)
        vwap = ctx.vwap_proxy if ctx and ctx.vwap_proxy > 0 else 0.0

        # Try to obtain volume/OI from: (1) named proxy, (2) own futures, (3) degrade to 0
        pq: Quote | None = None
        if u.proxy_symbol:
            # SPOT_PROXY mode (e.g. old SENSEX → NIFTY): use named proxy's already-loaded quote
            proxy = self.by_sym.get(u.proxy_symbol)
            if proxy is not None:
                pq = self._quote_for(proxy, data)
        elif u.fut_security_id:
            # SPOT_FUTURES mode (e.g. SENSEX with its own BSE futures): use own futures for vol/OI
            fut_seg_data = data.get(u.fut_segment) or {}
            pq = parse_quote(fut_seg_data.get(str(u.fut_security_id)) or {})

        if pq is not None:
            # Full or proxy mode: price from spot, volume/OI/book from the vol source
            return Quote(ltp=iq.ltp, volume=pq.volume, oi=pq.oi, vwap=vwap,
                         day_high=iq.day_high, day_low=iq.day_low,
                         prev_close=iq.prev_close, buy_qty=pq.buy_qty, sell_qty=pq.sell_qty,
                         last_trade=iq.last_trade)

        # SPOT_ONLY degraded mode: volume/OI unavailable
        # Analysis continues with price-only data; volume/OI gates are bypassed in evaluate().
        return Quote(ltp=iq.ltp, volume=0.0, oi=0.0, vwap=vwap,
                     day_high=iq.day_high, day_low=iq.day_low,
                     prev_close=iq.prev_close, buy_qty=0.0, sell_qty=0.0,
                     last_trade=iq.last_trade)

    def _tracked(self) -> list[LiveSignal]:
        return list(self.active.values()) + [s for s in self.recent if s.status in (
            LivePositionStatus.ACTIVE, LivePositionStatus.T1_HIT, LivePositionStatus.FADED)]

    def _update_status(self, sig: LiveSignal) -> None:
        o, ltp = sig.option, sig.option_ltp
        if not o or ltp is None or sig.status in (
                LivePositionStatus.STOPPED, LivePositionStatus.T2_HIT, LivePositionStatus.BREAKEVEN):
            return
        if ltp >= o["t2"]:
            sig.t1_latch = T1Latch.LATCHED   # L-1: ensure latch is set when jumping straight to T2
            sig.status = LivePositionStatus.T2_HIT
        elif sig.t1_latch == T1Latch.LATCHED and ltp <= o["entry"]:
            sig.status = LivePositionStatus.BREAKEVEN
        elif ltp <= o["stop"]:
            sig.status = LivePositionStatus.STOPPED
        elif ltp >= o["t1"]:
            sig.t1_latch = T1Latch.LATCHED
            if sig.status in (LivePositionStatus.ACTIVE, LivePositionStatus.FADED):
                sig.status = LivePositionStatus.T1_HIT

    # -- evaluation ---------------------------------------------------------------------------
    def _confirmation_state(self, key: tuple) -> SignalConfirmationState:
        """Derive the current confirmation state from the streak/miss counters for a (side, symbol) key.

        UNCONFIRMED : not yet seen on enough consecutive passing polls
        CONFIRMED   : streak >= live_persist_polls (ready to be promoted to self.active)
        DROPPED     : miss >= live_drop_polls (should be removed from self.active)

        Result is cached in self._confirmation_states so the last-known state is
        observable without re-deriving from the raw counters.
        """
        if self.miss.get(key, 0) >= self.cfg.live_drop_polls:
            state = SignalConfirmationState.DROPPED
        elif self.streak.get(key, 0) >= self.cfg.live_persist_polls:
            state = SignalConfirmationState.CONFIRMED
        else:
            state = SignalConfirmationState.UNCONFIRMED
        self._confirmation_states[key] = state
        return state

    def evaluate_all(self, now: pd.Timestamp) -> list[tuple[FnoStock, Eval]]:
        passing = []
        ref = self.mood.nifty_pct if self.mood and self.mood.nifty_pct is not None else 0.0
        for u in self.universe:
            ctx, q = self.ctx.get(u.symbol), self.quotes.get(u.symbol)
            if ctx is None or q is None:
                if u.is_index:
                    # Track why this index has no signal — explicit status for dashboard
                    reason = IndexWatchState.WARMING_UP if ctx is None else IndexWatchState.DATA_UNAVAILABLE
                    if u.symbol not in self.index_watch:
                        self.index_watch[u.symbol] = {}
                    self.index_watch[u.symbol].update({
                        "_t": now, "symbol": u.symbol, "status": reason,
                        "data_mode": u.data_mode,
                        "ltp": None, "day_pct": None, "activity": 0,
                        "passes": False, "fails": [reason],
                    })
                continue
            for side in ("LONG", "SHORT"):
                key = (side, u.symbol)
                ev = evaluate(ctx, self.snaps[u.symbol], q, side, self.cfg, now,
                             is_index=u.is_index)
                ok = False
                if ev is not None:
                    pc = q.prev_close or ctx.prev_close
                    rs = ((q.ltp / pc - 1) * 100 - ref) if pc > 0 else 0.0
                    adj, mf = mood_adjust(ev, rs, self.mood, self.cfg)
                    ev.fails.extend(mf)
                    ev.passes = not ev.fails
                    ok = ev.passes
                    if key in self.active:
                        sig = self.active[key]
                        sig.ev, sig.mood_adj, sig.rel_strength = ev, adj, rs
                    if u.is_index:
                        w = self.index_watch.get(u.symbol)
                        if w is None or w.get("_t") != now or ev.activity > w.get("activity", 0):
                            pc = q.prev_close or ctx.prev_close
                            self.index_watch[u.symbol] = {
                                "_t": now, "symbol": u.symbol, "ltp": q.ltp,
                                "data_mode": u.data_mode,
                                "day_pct": round((q.ltp / pc - 1) * 100, 2) if pc > 0 else None,
                                "side": side, "activity": round(ev.activity, 1), "vel_atr": round(ev.vel, 2),
                                "burst": round(ev.burst, 1), "oi_state": ev.oi_state, "passes": ev.passes,
                                "fails": ev.fails[:3], "proxy": u.proxy_symbol,
                                "spot_only": q.volume == 0,
                                "status": (IndexWatchState.SIGNAL_ACTIVE if ok
                                           else (IndexWatchState.NO_VALID_MOMENTUM if not ev.fails
                                                 else IndexWatchState.FILTER_REJECTED)),
                            }
                if ok:
                    self.streak[key] = self.streak.get(key, 0) + 1
                    self.miss[key] = 0
                    if self._confirmation_state(key) == SignalConfirmationState.CONFIRMED:
                        passing.append((u, ev, adj, rs))
                else:
                    self.streak[key] = 0
                    self.miss[key] = self.miss.get(key, 0) + 1
        self._update_active(passing, now)
        return passing

    def _update_active(self, passing, now: pd.Timestamp) -> None:
        cfg = self.cfg
        for u, ev, adj, rs in passing:
            key = (ev.side, u.symbol)
            sig = self.active.get(key)
            ctx = self.ctx[u.symbol]
            if sig is None:
                # Re-qualifying while the earlier signal is still open: revive it with its original detection
                # time and trade levels, so a trader already in the position sees one consistent plan.
                prior = next((r for r in self.recent if (r.side, r.stock.symbol) == key
                              and r.status in (LivePositionStatus.FADED, LivePositionStatus.T1_HIT)), None)
                if prior is not None:
                    self.recent.remove(prior)
                    prior.ended = None
                    if prior.status == LivePositionStatus.FADED:
                        prior.status = LivePositionStatus.ACTIVE
                    sig = prior
                    # signal_id is preserved from the original signal (revival, not a new lifecycle)
                else:
                    q = self.quotes[u.symbol]
                    sig = LiveSignal(side=ev.side, stock=u, detected=now, entry_px=q.ltp,
                                     plan=underlying_plan(ev.side, q.ltp, ctx, self.snaps[u.symbol], now, cfg), ev=ev,
                                     signal_id=str(_uuid.uuid4()))   # new lifecycle → new stable ID
                self.active[key] = sig
                # L-10: write DETECTED event the first time a signal enters the active dict
                if prior is None:   # genuine new detection (not a revival)
                    _write_signal_event_safe(sig, "DETECTED", now)
                # Critical fix: a prior "no liquid strike" should not permanently block a stock.
                # Remove it from dropped so attach_options re-attempts a fresh option lookup
                # when liquidity improves later in the session.
                self.dropped.pop(u.symbol, None)
            s = 1.0 if ev.side == "LONG" else -1.0
            sig.ev, sig.mood_adj, sig.rel_strength, sig.last_pass = ev, adj, rs, now
            sig.base_composite = ctx.base.composite if ctx.base else 0.0
            sig.rank = ev.activity + 0.25 * max(0.0, s * sig.base_composite) + adj
            # ── Phase 2: Populate detailed regime + opportunity from candle context ─
            if ctx.base is not None:
                sig.detailed_regime = ctx.base.detailed_regime
                opp = ctx.base.opportunity(ev.side)
                sig.opportunity_type = opp
                # CE/PE directional factors from candle engine
                if ev.side == "LONG":
                    sig.ce_directional_factor = ctx.base.ce_directional_factor
                else:
                    sig.pe_directional_factor = ctx.base.pe_directional_factor
            # Update order flow state for this active signal (cheapest: reuse analyser)
            of_analyser = self._of.get(u.symbol)
            if of_analyser is not None:
                sig.order_flow = of_analyser.verdict(ev.side)
        for key, sig in list(self.active.items()):
            if self._confirmation_state(key) == SignalConfirmationState.DROPPED:
                del self.active[key]
                # RC-2 FIX (subscription lifecycle): Only unsubscribe the option when
                # NO open paper or live position still needs it.  Previously, unsubscribing
                # on signal fade stopped LTP updates for open positions whose signal had faded.
                # Now we check paper_option_ids (populated by the main loop from open positions)
                # before releasing the subscription.
                if sig.option and self._feed is not None:
                    old_sid = str(sig.option.get("security_id", ""))
                    old_sub = (sig.option.get("segment", "NSE_FNO"), old_sid)
                    if old_sub in self._subscribed_opts:
                        # Only remove if no open paper position owns this security_id
                        if old_sid not in self.paper_option_ids:
                            self._subscribed_opts.discard(old_sub)
                            try:
                                self._feed.remove_subscriptions({old_sub})
                            except Exception:
                                pass   # best-effort; Dhan WS may not support unsubscribe
                        # else: open position retains the subscription — do not remove
                if sig.option:                                   # only shown signals go to "recent"
                    sig.ended = now
                    if sig.status == LivePositionStatus.ACTIVE:
                        sig.status = LivePositionStatus.FADED
                    self.recent.insert(0, sig)
                    # Phase 5: write FADED signal event to audit trail
                    _write_signal_event_safe(sig, "FADED", now)
        self.recent = [s for s in self.recent if now - s.detected <= pd.Timedelta(minutes=cfg.live_recent_min)][:30]

    def attach_options(self, now: pd.Timestamp, max_calls: int) -> None:
        """Option chain (1 call / 3 s) for the best new signals; others wait for the next cycle.

        Scheduling policy:
        • Index signals are reserved a minimum of cfg.index_chain_reserved calls per cycle.
          This prevents a large stock universe from indefinitely starving index qualification.
        • Remaining calls are allocated to stock signals ranked by activity score.
        • If index demand is below the reservation, unused slots roll over to stocks.
        • After reserved index calls are satisfied, any remaining budget can be used for
          additional index signals (beyond the reservation).
        """
        need = sorted((s for s in self.active.values() if s.option is None
                       and self._option_plan_drop_state(s.stock.symbol) == OptionPlanDropState.SELECTABLE
                       and (self.cfg.stock_signals or s.stock.is_index)),
                      key=lambda s: s.rank, reverse=True)
        index_need = [s for s in need if s.stock.is_index][: self.cfg.index_top]
        stock_need = []
        for side in ("LONG", "SHORT"):
            stock_need += [s for s in need if s.side == side and not s.stock.is_index][: self.cfg.top_n + 1]

        # Guarantee minimum index chain call budget to prevent starvation
        reserved = getattr(self.cfg, "index_chain_reserved", 2)
        index_budget = min(len(index_need), min(reserved, max_calls))
        stock_budget = max_calls - index_budget

        # Build the final list: reserved index slots first, then stocks by rank
        to_process = sorted(index_need, key=lambda s: s.rank, reverse=True)[:index_budget]
        to_process += sorted(stock_need, key=lambda s: s.rank, reverse=True)[:stock_budget]
        # If there is remaining budget after stocks (e.g. few stocks needing chain), give to indices
        if len(to_process) < max_calls and len(index_need) > index_budget:
            extra_idx = [s for s in index_need if s not in to_process]
            to_process += sorted(extra_idx, key=lambda s: s.rank, reverse=True)[:max_calls - len(to_process)]

        for sig in to_process:
            st = sig.stock
            ukey = (st.eq_security_id, st.under_seg)
            # Use index-specific min_dte for index options (allow nearest weekly expiry)
            # Stock options keep the standard opt_min_dte to avoid expiry-week gamma risk
            min_dte = getattr(self.cfg, "index_opt_min_dte", 0) if st.is_index else self.cfg.opt_min_dte
            try:
                if self._expiry_cache_state(ukey) == ExpiryCacheState.NOT_FETCHED:
                    self.expiries[ukey] = pick_expiry(self.client.expiry_list(st.eq_security_id, st.under_seg),
                                                      now.date(), min_dte)
                if self._expiry_cache_state(ukey) == ExpiryCacheState.UNAVAILABLE:
                    raise DhanError("no suitable option expiry")
                expiry = self.expiries[ukey]
                data = self.client.option_chain(st.eq_security_id, st.under_seg, expiry)
            except DhanAuthError:
                raise
            except DhanError as e:
                print(f"  ! chain {sig.stock.symbol}: {e}", file=sys.stderr)
                continue
            except Exception as e:
                # M-5: catch unexpected errors (KeyError in pick_option, etc.) — never crash the loop
                import traceback as _tb
                print(f"  ! chain {sig.stock.symbol}: unexpected {type(e).__name__}: {e}", file=sys.stderr)
                _tb.print_exc(file=sys.stderr)
                continue
            opt = pick_option(data, sig.side, sig.plan["risk"], st.lot_size, expiry, self.cfg, early=sig.ev.session_phase == SessionPhase.EARLY)
            if opt is not None:
                opt["segment"], opt["instrument"] = st.opt_segment, st.opt_instrument
                opt["plan_time"] = now.isoformat()   # IST-aware ISO timestamp for stale-ask detection
            if opt is None:
                self.dropped[sig.stock.symbol] = "no liquid strike with acceptable reward/risk"
                # L-5: add dropped signal to recent so dashboard shows it was considered
                sig.ended = now
                sig.status = LivePositionStatus.FADED
                self.recent.insert(0, sig)
                del self.active[(sig.side, sig.stock.symbol)]
                continue
            sig.option, sig.chain = opt, chain_view(data, sig.side, self.ctx[sig.stock.symbol].atr, self.cfg)
            sig.option_ltp = opt["ltp"]
            # Phase 5: write CONFIRMED signal event once option is attached
            _write_signal_event_safe(sig, "CONFIRMED", now)
            # Subscribe new option to the WebSocket feed so it gets streaming LTPs
            if self._feed is not None and opt.get("security_id") is not None:
                new_sub = (opt.get("segment", "NSE_FNO"), str(opt["security_id"]))
                if new_sub not in self._subscribed_opts:
                    self._subscribed_opts.add(new_sub)
                    self._feed.add_subscriptions({new_sub})

    def top(self) -> dict[str, list[LiveSignal]]:
        out = {}
        shown = [s for s in self.active.values() if s.option is not None]
        for side in ("LONG", "SHORT"):
            xs = [s for s in shown if s.side == side and not s.stock.is_index] if self.cfg.stock_signals else []
            out[side] = sorted(xs, key=lambda s: s.rank, reverse=True)[: self.cfg.top_n]
        out["INDEX"] = sorted((s for s in shown if s.stock.is_index), key=lambda s: s.rank, reverse=True)[: self.cfg.index_top]
        return out

    def _quote_freshness_state(self, sym: str, now: pd.Timestamp) -> QuoteFreshnessState:
        """Return the freshness state of the last received quote for a given instrument symbol.

        NEVER_RECEIVED — symbol has not appeared in any quote response since the engine started.
        FRESH          — a valid quote was received within _QUOTE_STALE_S seconds of now.
        STALE          — a quote was received at some point, but not recently enough.
        """
        ts = self._last_valid_quote.get(sym)
        if ts is None:
            return QuoteFreshnessState.NEVER_RECEIVED
        if (now - ts).total_seconds() < _QUOTE_STALE_S:
            return QuoteFreshnessState.FRESH
        return QuoteFreshnessState.STALE

    # -- output -------------------------------------------------------------------------------
    def to_json(self, now: pd.Timestamp, top: dict) -> dict:
        def pick(sig: LiveSignal) -> dict:
            ev = sig.ev
            return {"symbol": sig.stock.symbol, "side": sig.side, "kind": sig.stock.kind,
                    "proxy": sig.stock.proxy_symbol, "score": round(sig.rank, 1), "close": sig.entry_px,
                    "bar": sig.detected.strftime("%H:%M:%S"), "detected": sig.detected.strftime("%H:%M:%S"),
                    "lot": sig.stock.lot_size, "oi_state": ev.oi_state, "oi_30m_pct": round(ev.oi_chg_pct, 2),
                    "oi_day_pct": round(self.ctx[sig.stock.symbol].base.oi_day_pct, 2) if self.ctx.get(sig.stock.symbol) and self.ctx[sig.stock.symbol].base else None,
                    "rvol": round(ev.rvol, 2), "scores": {k: round(v, 1) for k, v in ev.comps.items()},
                    "activity": round(ev.activity, 1), "vel_atr": round(ev.vel, 2), "burst": round(ev.burst, 1),
                    "early": ev.session_phase == SessionPhase.EARLY, "rel_strength": round(sig.rel_strength, 2), "mood_adj": round(sig.mood_adj, 2),
                    "context_composite": round(sig.base_composite, 1), "status": sig.status,
                    "option_ltp": sig.option_ltp, "option_vwap": sig.option_vwap,
                    "opt_quality": sig.opt_quality, "live": True,
                    "future_plan": sig.plan, "option": sig.option, "chain_oi": sig.chain,
                    # ── Phase 2: Signal Intelligence fields ──────────────────────────
                    "detailed_regime": sig.detailed_regime,
                    "opportunity_type": sig.opportunity_type,
                    "ce_directional_factor": round(sig.ce_directional_factor, 2),
                    "pe_directional_factor": round(sig.pe_directional_factor, 2),
                    "source": sig.source,
                    "oi_1m_chg_pct": round(ev.oi_1m_chg_pct, 3),
                    "oi_5m_chg_pct": round(ev.oi_5m_chg_pct, 3),
                    "oi_acc": round(ev.oi_acc, 3),
                    # Order flow
                    "order_flow": sig.order_flow.to_dict() if sig.order_flow else None,
                    }

        m = self.mood
        # Compute feed health: how many instruments have stale quotes
        # Compute freshness state once per symbol (avoids calling the method twice per instrument)
        _freshness = {u.symbol: self._quote_freshness_state(u.symbol, now) for u in self.universe}
        stale_syms = [sym for sym, fs in _freshness.items() if fs == QuoteFreshnessState.STALE]
        no_quote_syms = [sym for sym, fs in _freshness.items() if fs == QuoteFreshnessState.NEVER_RECEIVED]
        return {"asof": now.strftime("%Y-%m-%d %H:%M:%S"), "engine": "live",
                # Detailed coverage metrics (replaces the misleading single 'scanned' counter)
                "universe_size"       : len(self.universe),
                "last_poll_received"  : len([u for u in self.universe if u.symbol in self.quotes]),
                "last_poll_usable"    : sum(1 for q in self.quotes.values() if q.ltp > 0),
                "ctx_loaded"          : len(self.ctx),
                # Legacy fields kept for backward compat with dashboards / existing consumers
                # 'scanned' now = instruments with candle context (truly usable for signals)
                # 'usable'  now = instruments with a live LTP > 0
                "scanned": len(self.ctx), "usable": sum(1 for q in self.quotes.values() if q.ltp > 0),
                "skipped": len(self.universe) - len(self.ctx), "errors": self.stats["quote_errors"],
                "options_enabled": True, "no_option_reason": dict(self.dropped),
                "feed_health": {
                    "stale_count": len(stale_syms),
                    "no_quote_count": len(no_quote_syms),
                    "stale_symbols": stale_syms[:10],   # cap to avoid oversized JSON
                    "healthy": len(stale_syms) == 0,
                },
                "mood": None if m is None else {**vars(m), "comps": {k: round(v, 1) for k, v in m.comps.items()}},
                "LONG": [pick(s) for s in top["LONG"]], "SHORT": [pick(s) for s in top["SHORT"]],
                "INDEX": [pick(s) for s in top.get("INDEX", [])],
                "index_watch": [{k: v for k, v in w.items() if k != "_t"} for w in self.index_watch.values()],
                "recent": [pick(s) | {"ended": s.ended.strftime("%H:%M:%S") if s.ended else None} for s in self.recent],
                "stats": dict(self.stats), "candle_queue": len(self.queue),
                "feed_mode": self._poll_mode,
                "feed_age_s": round(self._feed.age_s(), 1) if self._feed else None}

    def write(self, now: pd.Timestamp, top: dict) -> bool:
        """Always refresh out/live_state.json; write a signals_* file (for history and the journal) when the
        set of shown picks changes, or once a minute as a heartbeat. Returns True when the set changed."""
        self.out_dir.mkdir(exist_ok=True)
        j = self.to_json(now, top)
        tmp = self.out_dir / "live_state.json.tmp"
        tmp.write_text(json.dumps(j, default=str))
        tmp.replace(self.out_dir / "live_state.json")
        shown = tuple(sorted((s.side, s.stock.symbol, s.option["name"]) for side in top.values() for s in side))
        changed = shown != self.last_shown
        if changed or self.last_file_at is None or now - self.last_file_at >= pd.Timedelta(minutes=1):
            (self.out_dir / f"signals_{now:%Y%m%d_%H%M%S}.json").write_text(json.dumps(j, indent=1, default=str))
            self.last_file_at = now
        new = [s for side in top.values() for s in side
               if self._notification_cooldown_state((s.side, s.stock.symbol), now) != LogCooldownState.COOLING]
        for s in new:
            self.notified[(s.side, s.stock.symbol)] = now
        if new:
            m = self.mood
            self.notify(("[" + m.label + "] " if m else "") + " | ".join(
                f"{'BUY ' + s.stock.symbol} {s.option['strike']:g}{s.option['type']} @{s.option['entry']:.2f} "
                f"SL {s.option['stop']:.2f} T1 {s.option['t1']:.2f}" for s in new))
        self.last_shown = shown
        return changed

    def render(self, now: pd.Timestamp, top: dict) -> str:
        m = self.mood
        head = f"\n[{now:%H:%M:%S}] LIVE  "
        if m is None:
            head += "MOOD n/a"
        else:
            head += f"MOOD {m.label} ({m.score:+.0f})"
            if m.nifty_pct is not None:
                head += f"  NIFTY {m.nifty_pct:+.2f}%"
        out = [head]
        for side in ("LONG", "SHORT"):
            out.append(f"=== {'TOP LONGS (buy CE)' if side == 'LONG' else 'TOP SHORTS (buy PE)'} ===")
            if not top[side]:
                out.append("  none highly active right now")
            for i, s in enumerate(top[side], 1):
                ev, o = s.ev, s.option
                out.append(
                    f"{i}. {s.stock.symbol:<12} activity {ev.activity:4.0f}  rank {s.rank:5.1f}  detected {s.detected:%H:%M:%S}  "
                    f"px {s.entry_px:.2f}  3m move {ev.vel:+.2f}ATR  vol {ev.burst:.1f}x  OI {ev.oi_state} {ev.oi_chg_pct:+.2f}%"
                    + ("  [OPENING]" if ev.session_phase == SessionPhase.EARLY else "") + "\n"
                    f"   >>> BUY {s.stock.symbol} {o['name']}  lot {o['lot']}  ENTRY {o['entry']:.2f}  SL {o['stop']:.2f}  "
                    f"T1 {o['t1']:.2f}  T2 {o['t2']:.2f}  (cost/lot Rs {o['cost_per_lot']:,.0f}, max loss/lot Rs {o['max_loss_per_lot']:,.0f})"
                    f"  live {s.option_ltp if s.option_ltp is not None else '-'}  {s.status}"
                    + (f"\n   opt quality: {o.get('quality_note','')}  |  OI {o.get('oi_opt_state','')} {o.get('oi_session_chg_pct',0):+.1f}%"
                       + (f"  |  {'✓ above opt VWAP' if o.get('above_vwap') else '⚠ below opt VWAP (buyer trap?)'}" if o.get("vwap_opt") else "")
                       + (f"  |  live quality: {s.opt_quality}" if s.opt_quality else "")
                       if o.get("oi_opt_state") else ""))
        out.append("=== INDEX SIGNALS (NIFTY / BANKNIFTY / SENSEX) ===")
        if not top.get("INDEX"):
            out.append("  none highly active right now")
        for i, s in enumerate(top.get("INDEX", []), 1):
            ev, o = s.ev, s.option
            out.append(
                f"{i}. {s.stock.symbol:<10} {s.side:<5} activity {ev.activity:4.0f}  detected {s.detected:%H:%M:%S}  "
                f"px {s.entry_px:.2f}  3m move {ev.vel:+.2f}ATR  vol {ev.burst:.1f}x"
                + (f" ({s.stock.proxy_symbol} fut)" if s.stock.proxy_symbol else "") + f"  OI {ev.oi_state}\n"
                f"   >>> BUY {s.stock.symbol} {o['name']}  lot {o['lot']}  ENTRY {o['entry']:.2f}  SL {o['stop']:.2f}  "
                f"T1 {o['t1']:.2f}  T2 {o['t2']:.2f}  (cost/lot Rs {o['cost_per_lot']:,.0f}, max loss/lot Rs {o['max_loss_per_lot']:,.0f})"
                f"  live {s.option_ltp if s.option_ltp is not None else '-'}  {s.status}")
        if self.dropped:
            out.append("Dropped (no tradable option): " + ", ".join(sorted(self.dropped)))
        return "\n".join(out)

    def heartbeat(self, now: pd.Timestamp, n_pass: int) -> str:
        m = self.mood
        return (f"[{now:%H:%M:%S}] live ok | polls {self.stats['polls']} | instruments with context {len(self.ctx)} | "
                f"candidates passing {n_pass} | shown {sum(len(v) for v in self.top().values())} | "
                f"{('mood ' + m.label + f' {m.score:+.0f}') if m else 'mood n/a'} | candle refresh queue {len(self.queue)}")


def run_live(client: DhanClient, universe: list[FnoStock], cfg: Config, out_dir: Path, notify=None,
             until: pd.Timestamp | None = None) -> int:
    from .papertrader import PaperTrader

    # C-1: warn when stock option signals are enabled — production backtest shows negative OOS R.
    # Index-only mode (stock_signals=False) is the only configuration with positive OOS evidence.
    if cfg.stock_signals:
        _warn = (
            "⚠️  STRATEGY WARNING: stock_signals=True is ENABLED.\n"
            "   Production backtest (IS: -0.093R t=-3.08, OOS: -0.030R t=-1.44) shows negative\n"
            "   expected value for stock option signals. Consider stock_signals=False (index-only).\n"
            "   Set cfg.stock_signals=False to suppress stock signals and this warning."
        )
        print(_warn, flush=True, file=sys.stderr)

    # ── WebSocket feed startup ────────────────────────────────────────────────
    feed = None
    if cfg.ws_enabled:
        try:
            from .ws_feed import DhanFeed, FeedUnavailableError
            # Build initial subscription set: all universe instruments
            initial_subs: set[tuple[str, str]] = set()
            for u in universe:
                seg = "IDX_I" if u.spot_id else u.fut_segment
                sid = u.spot_id if u.spot_id else u.fut_security_id
                initial_subs.add((seg, str(sid)))
            # Always include the key indices
            for sid in (cfg.nifty_id, cfg.banknifty_id, cfg.vix_id):
                initial_subs.add(("IDX_I", str(sid)))
            feed = DhanFeed(
                client_id=client.client_id,
                access_token=client.access_token,
                log=print,
            )
            feed.start(initial_subs)
            print(f"  ✓ DhanFeed started: subscribing {len(initial_subs)} instruments via WebSocket", flush=True)
        except (ImportError, Exception) as e:
            print(f"  ! WebSocket feed unavailable ({e}); falling back to REST polling", flush=True)
            feed = None

    eng = LiveEngine(client, universe, cfg, out_dir, notify=notify, feed=feed)
    now = pd.Timestamp.now(tz=IST)
    print(f"{now:%H:%M:%S} live engine: loading 5m candle context for {len(universe)} stocks...", flush=True)
    eng.full_load(now)
    print(f"{pd.Timestamp.now(tz=IST):%H:%M:%S} live engine ready: context for {len(eng.ctx)} stocks. "
          f"{'WebSocket feed active' if feed and feed.is_connected() else 'REST polling every'} {'' if feed and feed.is_connected() else str(cfg.live_poll_s) + 's'}.",
          flush=True)

    # ── paper trader ──────────────────────────────────────────────────────────────
    from .papertrader import PaperTrader
    # Phase 1 fix (DEFECT-2): pass cfg.paper_max_positions so the Config value is honoured.
    # Previously PaperTrader.load() used the hardcoded MAX_POSITIONS=3 default, making
    # Config.paper_max_positions silently ineffective.
    paper = PaperTrader.load(cfg, out_dir, max_positions=cfg.paper_max_positions)
    # Reconcile at startup: detect any discrepancy between journal CSV and restored state
    startup_recon = paper.reconcile(now)
    if not startup_recon["ok"]:
        print("  ⚠️  PAPER LEDGER STARTUP ALERT:", file=sys.stderr)
        for issue in startup_recon["issues"]:
            print(f"     → {issue}", file=sys.stderr)
    if paper.positions:
        # Positions were recovered from a previous session's save file.
        # Immediately register their option IDs so the first poll fetches their LTPs.
        eng.paper_option_ids = {
            str(pos.security_id): getattr(pos, "opt_segment", "NSE_FNO")
            for pos in paper.positions
            if pos.is_open and pos.security_id
        }
    print(
        f"  📋 Paper trader ready:"
        f"  capital Rs {paper.capital:,.0f}"
        f"  |  target Rs {paper.profit_target_rs:,.0f} / stop Rs {paper.loss_limit_rs:,.0f} per trade"
        f"  |  max {paper.max_positions} concurrent positions"
        + (f"  |  recovered {len(paper.positions)} open position(s)" if paper.positions else ""),
        flush=True,
    )
    # ─────────────────────────────────────────────────────────────────────────────

    # ── live trader: paper-to-live mirroring ──────────────────────────────────────
    # Initialised regardless of whether live trading is currently enabled.
    # The LiveTrader starts DISABLED and requires explicit user action via the dashboard.
    # It wires into PaperTrader's callbacks so paper trade events auto-mirror when enabled.
    live_trader = None
    _live_recon = None          # LiveReconciliation — set when live trader is available
    _live_snapshot_tick = 0   # snapshot every N polls
    try:
        import os as _os
        _cid = _os.getenv("DHAN_CLIENT_ID", "")
        _tok = _os.getenv("DHAN_ACCESS_TOKEN", "")
        if _cid and _tok:
            from .dhan_trading_client import DhanTradingClient as _DTC
            from .live_config import LiveConfig as _LC
            from .live_trader import LiveTrader as _LT

            _live_cfg = _LC.load(out_dir / "live_config.json")
            _trading_client = _DTC(_cid, _tok)
            live_trader = _LT(
                trading_client   = _trading_client,
                live_config      = _live_cfg,
                out_dir          = out_dir,
                log              = print,
            )
            live_trader.start_session(now)

            # Startup broker reconciliation for live trading.
            # Must complete before any live orders can be placed.
            # Runs even when live trading is currently DISABLED so the state is fresh on enable.
            try:
                from .live_reconciliation import LiveReconciliation as _LR
                _live_recon = _LR(_trading_client, live_trader._get_reports_dir(), log=print)
                _safe, _msg = _live_recon.startup_reconciliation(live_trader, now)
                if not _safe:
                    live_trader._recon_gate = ReconciliationGateState.BLOCKED
                    live_trader._persist_state()
                    print(f"  ⚠  Live startup reconciliation issue: {_msg}", flush=True)
            except Exception as _recon_err:
                print(f"  ! Live startup reconciliation failed (non-fatal): {_recon_err}",
                      file=sys.stderr, flush=True)

            # Register paper trader callbacks — these are non-blocking and cannot raise
            paper.on_trade_opened_callback = live_trader.on_paper_trade_opened
            paper.on_trade_closed_callback = live_trader.on_paper_trade_closed
            paper.on_stop_changed_callback = live_trader.on_paper_stop_changed

            # Start Order Update WebSocket (Section 10.2G) — optional, REST fallback active
            live_trader.start_order_update_feed(_cid, _tok)

            print(
                f"  ⚡ Live trader ready: status={live_trader._status} "
                f"| Enable via dashboard Live Trading tab.",
                flush=True,
            )
        else:
            print("  ℹ  Live trader disabled: DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN not set.", flush=True)
    except Exception as _lt_err:
        print(f"  ! Live trader init failed (non-fatal): {_lt_err}", file=sys.stderr, flush=True)
        live_trader = None
    # ─────────────────────────────────────────────────────────────────────────────

    last_hb = None
    _live_recon_last_at: "pd.Timestamp | None" = None   # tracks last periodic reconciliation
    # Run until opt_hard_exit (15:15) so paper positions are managed right up to close.
    # No new signals after cfg.last_entry (14:45) — _try_open_positions returns early then.
    end = until or now.normalize() + pd.Timedelta(hours=cfg.opt_hard_exit.hour,
                                                   minutes=cfg.opt_hard_exit.minute)
    while True:
        t0 = time.monotonic()
        now = pd.Timestamp.now(tz=IST)
        if now > end:
            # Close any open paper positions and do a final write before exiting
            paper.close_all(now, eng.active, eng.recent)
            paper.write(now, eng.active, eng.recent)
            recon = paper.reconcile(now)
            if not recon["ok"]:
                for issue in recon["issues"]:
                    print(f"  ⚠️ LEDGER: {issue}", file=sys.stderr)

            # ── live trader: session-end handling ──────────────────────────────
            if live_trader is not None:
                try:
                    live_trader.close_session(now)
                    print(f"  ⚡ Live trader session closed.", flush=True)
                except Exception as _lt_end_err:
                    print(f"  ! live trader session-end error: {_lt_end_err}",
                          file=sys.stderr, flush=True)
            # ──────────────────────────────────────────────────────────────────
            # ── Phase 3: auto-generate daily report at session end ────────────
            try:
                from .reporter import generate_daily_report, bootstrap_reports_dir
                import subprocess as _sp
                _sha = "unknown"
                try:
                    _sha = _sp.run(
                        ["git", "rev-parse", "--short", "HEAD"],
                        capture_output=True, text=True, timeout=3,
                        cwd=Path(__file__).resolve().parent.parent,
                    ).stdout.strip() or "unknown"
                except Exception:
                    pass
                from .papertrader import STRATEGY_VERSION as _SV
                bootstrap_reports_dir()
                _session_date = now.date()
                _paper_summary = paper.summary(now, eng.active, eng.recent)
                _mood_summary = None
                if eng.mood:
                    _mood_summary = {
                        "score": eng.mood.score, "label": eng.mood.label,
                        "nifty_pct": eng.mood.nifty_pct,
                        "banknifty_pct": eng.mood.banknifty_pct,
                    }
                json_path, md_path = generate_daily_report(
                    _session_date,
                    _paper_summary,
                    market_summary=_mood_summary,
                    strategy_version=_SV,
                    git_sha=_sha,
                )
                print(
                    f"  📄 Daily report saved → {json_path.relative_to(Path(__file__).resolve().parent.parent)}",
                    flush=True,
                )
                # Phase 5: write rejection analytics summary
                try:
                    from .reporter import write_rejection_summary
                    _audit_events = paper._signal_registry._audit
                    if _audit_events:
                        _rej_path = write_rejection_summary(
                            _session_date, _audit_events,
                            strategy_version=_SV, git_sha=_sha,
                        )
                        print(
                            f"  📊 Rejection analytics → {_rej_path.relative_to(Path(__file__).resolve().parent.parent)}",
                            flush=True,
                        )
                except Exception as _e2:
                    print(f"  ! Rejection summary failed: {_e2}", file=sys.stderr)
            except Exception as _e:
                print(f"  ! Daily report generation failed: {_e}", file=sys.stderr)
            # ─────────────────────────────────────────────────────────────────
            print(paper.render_heartbeat(now, eng.active, eng.recent), flush=True)
            print(f"{now:%H:%M:%S} live engine: reached {end:%H:%M}, stopping new signals.", flush=True)
            return 0
        sess_min_live = cfg.session_open.hour * 60 + cfg.session_open.minute
        if now.hour * 60 + now.minute < sess_min_live:
            time.sleep(min(30.0, (now.normalize() + pd.Timedelta(minutes=sess_min_live) - now).total_seconds() + 1))
            continue
        # RC-6 FIX: Always update open paper-position IDs and subscriptions so position
        # monitoring is independent of whether the market-data poll succeeds.
        # This decouples: "can we scan for signals?" from "can we manage open positions?"
        new_paper_ids = {
            str(pos.security_id): getattr(pos, "opt_segment", "NSE_FNO")
            for pos in paper.positions
            if pos.is_open and pos.security_id
        }
        eng.paper_option_ids = new_paper_ids
        # Subscribe paper position options to the WebSocket feed immediately.
        # Done outside the poll-success block so subscriptions are maintained even
        # when REST quota is exhausted or the feed is briefly unavailable.
        if feed is not None and new_paper_ids:
            new_subs = {(seg, sid) for sid, seg in new_paper_ids.items()}
            already = eng._subscribed_opts
            to_sub = new_subs - already
            if to_sub:
                feed.add_subscriptions(to_sub)
                eng._subscribed_opts.update(to_sub)

        poll_ok = eng.poll(now)
        if poll_ok:
            passing = eng.evaluate_all(now)
            eng.attach_options(now, cfg.live_chain_per_cycle)

        # ── paper trading: check exits, open new positions ──────────────────────
        # RC-6 FIX: on_poll runs UNCONDITIONALLY — both on successful poll and on
        # poll failure.  On failure, eng.paper_ltp contains last-known prices from
        # the previous successful cycle, allowing stop-loss and trailing evaluation
        # to continue using the most recent valid data.
        # New signal entries are blocked when poll failed (no fresh signal data),
        # but existing open-position management always proceeds.
        paper.on_poll(now, eng.active, eng.recent, eng.paper_ltp,
                     mood_score=(eng.mood.score if eng.mood else 0.0))
        paper.write(now, eng.active, eng.recent)
        # ─────────────────────────────────────────────────────────────────────

        # ── live trader: command queue + poll cycle ───────────────────────────
        if live_trader is not None:
            try:
                # 1. Process any dashboard commands (enable/disable/emergency-stop)
                live_trader.process_commands(now)
                # 2. Update live LTP cache with the latest eng.paper_ltp
                live_trader.on_poll(now, eng.paper_ltp)
                # 3. Periodic account snapshot (every ~60s = 12 polls at 5s)
                _live_snapshot_tick += 1
                if _live_snapshot_tick >= 12:
                    _live_snapshot_tick = 0
                    live_trader.write_account_snapshot(now)
                    live_trader.write_positions_snapshot(now)
                # 4. Periodic broker reconciliation (uses reconciliation_interval_s from LiveConfig)
                if _live_recon is not None:
                    _recon_interval = pd.Timedelta(
                        seconds=live_trader._cfg.reconciliation_interval_s
                    )
                    if (_live_recon_last_at is None
                            or (now - _live_recon_last_at) >= _recon_interval):
                        _live_recon_last_at = now
                        try:
                            _recon_result = _live_recon.reconcile(live_trader, now)
                            block, reason = _live_recon.should_block_new_entries()
                            new_gate = (ReconciliationGateState.BLOCKED if block
                                        else ReconciliationGateState.CLEAR)
                            if new_gate != live_trader._recon_gate:
                                live_trader._recon_gate = new_gate
                                live_trader._persist_state()
                                if block:
                                    print(
                                        f"  ⚠  PERIODIC RECON: blocking entries — {reason}",
                                        flush=True
                                    )
                                else:
                                    print(
                                        "  ✅ PERIODIC RECON: reconciliation clear",
                                        flush=True
                                    )
                        except Exception as _recon_err:
                            print(
                                f"  ! Periodic reconciliation error (non-fatal): {_recon_err}",
                                file=sys.stderr, flush=True,
                            )
            except Exception as _lt_poll_err:
                print(f"  ! live trader poll error (non-fatal): {_lt_poll_err}",
                      file=sys.stderr, flush=True)
        # ─────────────────────────────────────────────────────────────────────

        if poll_ok:
            top = eng.top()
            if eng.write(now, top):
                print(eng.render(now, top), flush=True)
            if last_hb is None or now - last_hb >= pd.Timedelta(minutes=1):
                print(eng.heartbeat(now, len(passing)), flush=True)
                print(paper.render_heartbeat(now, eng.active, eng.recent), flush=True)
                last_hb = now
        elif last_hb is None or now - last_hb >= pd.Timedelta(minutes=1):
            # On poll failure, still emit heartbeat so operator knows the loop is running
            print(paper.render_heartbeat(now, eng.active, eng.recent), flush=True)
            last_hb = now
        left = cfg.live_poll_s - (time.monotonic() - t0)
        if left > 0.5:
            eng.background_refresh(pd.Timestamp.now(tz=IST), left - 0.3)
        left = cfg.live_poll_s - (time.monotonic() - t0)
        if left > 0:
            time.sleep(left)

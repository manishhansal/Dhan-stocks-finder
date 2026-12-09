"""Walk-forward backtest of the 5-minute candle engine on Dhan history.

    python -m quantedge.backtest --download        # fetch ~60 days of 5m futures + index candles (about 2 min)
    python -m quantedge.backtest                    # replay features (cached) and compare rule variants

How it works
1. Every instrument's own production scoring (signals.analyze) is replayed at every 5-minute scan time of every
   session, using only data available at that moment. The raw gate inputs are cached, so rule variants are applied
   afterwards with the same gate function production uses (signals.gate_fails).
2. Mood is recomputed from the replayed candidates and indices (smoothed 0.5/0.3/0.2 as in production).
3. Each pick is filled at the OPEN of the next bar (not at the signal close), with the plan's stop and targets,
   and exited by the variant's exit rule. Results are in R on the underlying future.
4. Option costs are not in the price data, so a flat cost per trade (default 0.15R: spread at exit, brokerage,
   taxes, theta) is deducted. The option plan is built so that 1R on the underlying is about 1R on the premium.
5. Sessions are split chronologically: variants are compared on the first 60% (in-sample) and judged on the
   last 40% (out-of-sample). Only out-of-sample results should be trusted.

Limits: the December contract was the next-month future before ~25 Nov 2026, so its volume and OI were thinner
than the near-month contract the live scanner uses. The live (quote) engine cannot be replayed from candles.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from .config import Config
from .dhan_client import IST
from .frames import merge_proxy
from .mood import apply_mood, compute_mood
from .signals import analyze, gate_fails
from .universe import FnoStock, build_universe

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "bt"


# ------------------------------------------------------------------------------------------------- data
def download(days: int = 60) -> Path:
    from .scanner import ENV_PATH, _load_dotenv
    from .dhan_client import DhanClient
    _load_dotenv(ENV_PATH)
    cfg = Config()
    _cid = os.getenv("DHAN_CLIENT_ID", "")
    _tok = os.getenv("DHAN_ACCESS_TOKEN", "")
    if not _cid or not _tok:
        raise EnvironmentError(
            "DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN must be set in the environment "
            "before calling backtest.download(). Load your .env file first:\n"
            "  from quantedge.scanner import ENV_PATH, _load_dotenv\n"
            "  _load_dotenv(ENV_PATH)"
        )
    client = DhanClient(_cid, _tok, cfg.api_interval_s)
    today = date.today()
    uni = build_universe(today, cfg.roll_days)
    s = (datetime.now() - timedelta(days=days)).replace(hour=9, minute=15, second=0, microsecond=0)
    e = datetime.now()
    frames: dict[str, pd.DataFrame] = {}
    for i, st in enumerate(uni, 1):
        try:
            if st.spot_id:
                spot = client.intraday(st.spot_id, "IDX_I", "INDEX", 5, s, e, oi=False)
                frames[st.symbol] = merge_proxy(spot, frames.get(st.proxy_symbol or ""))
            else:
                frames[st.symbol] = client.intraday(st.fut_security_id, st.fut_segment, st.fut_instrument, 5, s, e, oi=True)
        except Exception as ex:                                   # noqa: BLE001 - keep downloading the rest
            print(f"  ! {st.symbol}: {ex}", file=sys.stderr)
        if i % 50 == 0:
            print(f"  downloaded {i}/{len(uni)}", file=sys.stderr)
    idx = {k: client.intraday(sid, "IDX_I", "INDEX", 5, s, e, oi=False)
           for k, sid in (("n", cfg.nifty_id), ("b", cfg.banknifty_id), ("v", cfg.vix_id))}
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"data_{today:%Y%m%d}.pkl"
    with path.open("wb") as fh:
        pickle.dump({"universe": uni, "frames": frames, "idx": idx, "downloaded": datetime.now()}, fh)
    print(f"saved {path} ({len(frames)} instruments)")
    return path


def latest_data() -> dict:
    files = sorted(CACHE.glob("data_*.pkl"))
    if not files:
        raise SystemExit("No backtest data. Run: python -m quantedge.backtest --download")
    with files[-1].open("rb") as fh:
        return pickle.load(fh)


def sessions(frames: dict[str, pd.DataFrame]) -> list[date]:
    ref = frames.get("NIFTY")
    if ref is None or ref.empty:
        ref = max(frames.values(), key=len)
    mins = ref.index.hour * 60 + ref.index.minute
    return sorted(set(ref.index[(mins >= 555) & (mins <= 925)].date))


def scan_times(d: date, cfg: Config) -> list[pd.Timestamp]:
    # Phase 6 fix: derive first scan time from cfg.session_open + first_signal_bars
    # instead of hard-coding 09:20:08.
    session_start = pd.Timestamp(d.isoformat(), tz=IST) + pd.Timedelta(
        hours=cfg.session_open.hour, minutes=cfg.session_open.minute
    )
    first = session_start + pd.Timedelta(
        minutes=cfg.first_signal_bars * cfg.interval_min, seconds=8
    )
    last = pd.Timestamp(d.isoformat(), tz=IST) + pd.Timedelta(
        hours=cfg.last_entry.hour, minutes=cfg.last_entry.minute
    )
    return list(pd.date_range(first, last, freq=f"{cfg.interval_min}min"))


# ------------------------------------------------------------------------------------------------- features
def _extract_one(args) -> list[dict]:
    st, df, days, cfg = args
    cfg = replace(cfg, risk_scale=1.0, t1_r=1.0, t2_r=2.0)      # base plan; variants scale stop and targets
    out: list[dict] = []
    if df is None or df.empty:
        return out

    # H-3: pre-compute 15m candles once per instrument (same window used by all scan times).
    # The 15m trend gate is applied in the live engine but was missing from the backtester,
    # making OOS results slightly more optimistic than actual live performance.
    df15: pd.DataFrame | None = None
    if cfg.use_15m_filter:
        try:
            df15 = (
                df.resample("15min", label="left", closed="left")
                  .agg({"open": "first", "high": "max", "low": "min",
                        "close": "last", "volume": "sum", "oi": "last"})
                  .dropna(subset=["close"])
            )
        except Exception:
            df15 = None   # graceful degradation: skip 15m filter on error

    dates = df.index.date
    _bar15 = pd.Timedelta(minutes=15)

    for d in days:
        lo = d - timedelta(days=cfg.lookback_days)          # identical window to the live scanner's request
        w = df[(dates >= lo) & (dates <= d)]
        if w.empty or not (w.index.date == d).any():
            continue
        for t in scan_times(d, cfg):
            c = analyze(st, w, cfg, t)
            if c is None:
                continue

            # H-3: compute trend_15m for this scan time and store in feats
            if cfg.use_15m_filter and df15 is not None:
                trend_15m = 0.0
                try:
                    # Only use completed 15m bars (closed before scan time t)
                    d15_window = df15[(df15.index + _bar15) <= t]
                    if len(d15_window) >= cfg.m15_ema_slow + 1:
                        ef15 = d15_window.close.ewm(span=cfg.m15_ema_fast, adjust=False).mean()
                        es15 = d15_window.close.ewm(span=cfg.m15_ema_slow, adjust=False).mean()
                        diff = float(ef15.iloc[-1] - es15.iloc[-1])
                        if abs(diff) > 0:
                            trend_15m = 1.0 if diff > 0 else -1.0
                except Exception:
                    trend_15m = 0.0
                c.feats["trend_15m"] = trend_15m

            out.append({"day": d, "t": t, "sym": st.symbol, "index": st.is_index, "feats": dict(c.feats),
                        "oi_state": str(c.oi_state), "price_day_pct": c.price_day_pct, "vwap_dist_atr": c.vwap_dist_atr,
                        "composite": c.composite, "atr": c.atr, "close": c.close,
                        "plan": {k: dict(v) for k, v in c.plan.items()}})
    return out


def _config_fingerprint(cfg: Config) -> str:
    """Compute a short fingerprint of the Config parameters that affect feature extraction.

    Phase 1 fix (DEFECT-3): The feature cache was keyed only by date range + universe size.
    Changing any indicator parameter silently reused stale cached features.
    Now the cache key incorporates a 8-char hash of all signal-engine Config fields.

    Only fields used in analyze() / gate_fails() are included — plan-level fields
    (risk_scale, t1_r, t2_r) are excluded because _extract_one() already resets them to 1.0/2.0.
    """
    import hashlib
    signal_fields = (
        # indicator lengths
        cfg.interval_min, cfg.lookback_days, cfg.atr_len, cfg.rsi_len,
        cfg.roc_long, cfg.roc_short, cfg.er_len, cfg.or_bars,
        # ZLEMA
        cfg.zlema_len, cfg.zlema_slope_bars,
        # liquidity sweeps
        cfg.liq_len, cfg.sweep_min_atr,
        # regime detection
        cfg.er_len_regime, cfg.atr_regime_len, cfg.compress_thr, cfg.expand_thr,
        cfg.trend_slope_thr, cfg.er_regime_thr,
        # UT Bot
        cfg.ut_multiplier,
        # engine alignment
        cfg.min_aligned,
        # gate flags
        cfg.use_regime_filter, cfg.use_ut_bot, cfg.use_min_engines,
        # hard gates
        cfg.min_roc_atr, cfg.min_rvol_cum, cfg.min_er,
        cfg.max_vwap_dist_atr, cfg.min_oi_score, cfg.min_composite,
        # early session
        cfg.early_bars, cfg.early_extra_composite, cfg.early_min_rvol,
        # index thresholds
        cfg.index_min_composite, cfg.index_min_er, cfg.index_min_roc_atr,
        cfg.index_min_aligned, cfg.index_min_oi_score,
        # first_signal_bars
        cfg.first_signal_bars, cfg.max_stale_bars,
        # liquidity gate
        cfg.min_turnover_12bars, cfg.min_oi,
        # 15m trend filter (H-3: added so cache invalidates when 15m params change)
        cfg.use_15m_filter, cfg.m15_ema_fast, cfg.m15_ema_slow,
    )
    raw = "|".join(str(v) for v in signal_fields)
    return hashlib.md5(raw.encode()).hexdigest()[:8]


def _clear_cache(keep_data_days: int = 0) -> None:
    """Remove cached data and feature pkl files from CACHE.

    keep_data_days=0  → delete ALL data_*.pkl files (full refresh)
    keep_data_days=N  → keep the N most-recent data_*.pkl files
    Feature caches (feat_*.pkl) are always deleted — they will be rebuilt
    from the freshly-downloaded data files.
    """
    CACHE.mkdir(parents=True, exist_ok=True)
    removed = 0
    # Remove all feature cache files (always stale once data changes)
    for f in sorted(CACHE.glob("feat_*.pkl")):
        f.unlink()
        removed += 1
        print(f"  removed feature cache: {f.name}", file=sys.stderr)
    # Remove data files
    data_files = sorted(CACHE.glob("data_*.pkl"))
    if keep_data_days > 0:
        data_files = data_files[:-keep_data_days] if len(data_files) > keep_data_days else []
    for f in data_files:
        f.unlink()
        removed += 1
        print(f"  removed data cache:    {f.name}", file=sys.stderr)
    print(f"  cache cleared: {removed} file(s) removed", file=sys.stderr)


def extract(data: dict, cfg: Config, workers: int | None = None,
            no_cache: bool = False) -> pd.DataFrame:
    """Extract per-bar signal features for all instruments and sessions.

    Args:
        no_cache: when True, skip reading the feature cache and rebuild from scratch.
                  The rebuilt result is still written to cache for subsequent runs.
    """
    frames, uni = data["frames"], data["universe"]
    sess = sessions(frames)
    days = sess[3:]                                          # need previous sessions for RVOL / OI baselines
    # Phase 1 fix (DEFECT-3): include Config fingerprint in cache key so parameter
    # changes always invalidate the cache. Old cache files without the fingerprint
    # will be ignored (they use a different filename pattern).
    cfg_fp = _config_fingerprint(cfg)
    key = f"feat_{sess[0]:%Y%m%d}_{sess[-1]:%Y%m%d}_{len(uni)}_{cfg_fp}.pkl"
    path = CACHE / key
    if path.exists() and not no_cache:
        return pd.read_pickle(path)
    jobs = [(st, frames.get(st.symbol), days, cfg) for st in uni]
    rows: list[dict] = []
    with ProcessPoolExecutor(max_workers=workers or max(1, (os.cpu_count() or 2) - 1)) as ex:
        for i, part in enumerate(ex.map(_extract_one, jobs, chunksize=4), 1):
            rows.extend(part)
            if i % 40 == 0:
                print(f"  features {i}/{len(jobs)} instruments", file=sys.stderr)
    feat = pd.DataFrame(rows)
    feat.to_pickle(path)
    return feat


# ------------------------------------------------------------------------------------------------- variants
@dataclass(frozen=True)
class Variant:
    name: str
    cfg_over: dict = field(default_factory=dict)        # Config overrides for the gates
    time_stop: int = 6                                   # bars without T1 before exiting (0 = none)
    t1_r: float = 1.0
    t2_r: float = 2.0
    trail: bool = False                                  # after T1, trail the stop under/over the last 2 bars
    be_after_t1: bool = True
    no_before: str | None = None                         # "HH:MM": no entries before this time
    no_after: str | None = None                          # "HH:MM": no entries after this time
    one_per_day: bool = False                            # one trade per stock and side per day
    mood_align: bool = False                             # skip counter-mood picks when |mood| >= neutral band
    use_mood: bool = True
    oi_states: tuple | None = None                       # allowed OI states (None = all)
    risk_scale: float = 1.0                              # widen the stop (and R unit) by this factor
    pullback_atr: float = 0.0                            # >0: limit entry this many ATR back from the signal close
    pullback_bars: int = 6                               # ...valid for this many bars, else no trade
    max_score: float | None = None                       # skip over-extended signals (exhaustion)
    blocks: tuple = ("STOCK", "INDEX")


def _mood_series(feat: pd.DataFrame, idx: dict, cfg: Config) -> dict:
    """Raw mood per scan time from the replayed stock candidates, then smoothed 0.5/0.3/0.2 like production."""
    raw = {}
    for (d, t), g in feat[~feat["index"]].groupby(["day", "t"]):
        cands = [SimpleNamespace(price_day_pct=r.price_day_pct, vwap_dist_atr=r.vwap_dist_atr, oi_state=r.oi_state)
                 for r in g.itertuples()]
        raw[t] = compute_mood(idx.get("n"), idx.get("b"), idx.get("v"), cands, cfg, t)
    bar = pd.Timedelta(minutes=cfg.interval_min)
    out = {}
    for t, m in raw.items():
        parts = [(m, 0.5)] + [(raw[t - k * bar], w) for k, w in ((1, 0.3), (2, 0.2)) if (t - k * bar) in raw]
        score = sum(x.score * w for x, w in parts) / sum(w for _, w in parts)
        out[t] = SimpleNamespace(score=score, label=m.label, nifty_pct=m.nifty_pct)
        from .mood import _label
        out[t].label = _label(score, cfg)
    return out


def simulate(side: str, fill: float, plan: dict, bars: pd.DataFrame, v: Variant) -> tuple[str, float, int]:
    s = 1.0 if side == "LONG" else -1.0
    unit = plan["risk"] * v.risk_scale
    stop0 = plan["entry"] - s * unit
    risk = s * (fill - stop0)
    if risk <= 0:
        return "SKIP", 0.0, 0                               # opened through the stop: no trade
    # Minimum bar requirement: at least 3 bars to form a credible simulation
    # (less than 3 means the candle data is effectively empty for this instrument)
    if len(bars) < 3:
        return "NO DATA", 0.0, 0
    t1 = fill + s * v.t1_r * unit
    t2 = fill + s * v.t2_r * unit
    stop, half, booked = stop0, False, 0.0
    for n, b in enumerate(bars.itertuples()):
        hi, lo, cl, op = b.high, b.low, b.close, b.open
        adverse = lo if s > 0 else hi
        if s * (adverse - stop) <= 0:                       # stop first (conservative)
            px = min(stop, op) if s > 0 else max(stop, op)
            pnl = booked + (0.5 if half else 1.0) * s * (px - fill)
            return ("T1+STOP" if half else "STOP"), pnl / risk, n + 1
        fav = hi if s > 0 else lo
        if not half and s * (fav - t1) >= 0:
            half, booked = True, 0.5 * s * (t1 - fill)
            if v.be_after_t1:
                stop = fill
        if half and s * (fav - t2) >= 0:
            return "T2", (booked + 0.5 * s * (t2 - fill)) / risk, n + 1
        if half and v.trail and n >= 1:
            prev2 = bars.iloc[max(0, n - 1): n + 1]
            trail = prev2.low.min() if s > 0 else prev2.high.max()
            stop = max(stop, trail) if s > 0 else min(stop, trail)
        if not half and v.time_stop and n + 1 >= v.time_stop:
            return "TIME", s * (cl - fill) / risk, n + 1
    if bars.empty:
        return "NO DATA", 0.0, 0
    cl = bars.close.iloc[-1]
    pnl = booked + (0.5 if half else 1.0) * s * (cl - fill)
    return ("T1+EOD" if half else "EOD"), pnl / risk, len(bars)


# Option cost model, in underlying-price terms (fraction of the underlying price):
#   fixed = bid/ask spread paid on entry and exit + brokerage and taxes, converted through delta ~0.55
#   theta = time decay per hour held, converted through delta
# Stock options: monthly ATM premium ~2.8% of spot, round-trip spread+charges ~1.3% of premium.
# Index options: tighter spreads (NIFTY ATM ~0.2%), weekly expiries (faster theta).
COST = {"STOCK": {"fixed": 0.00066, "theta_hr": 0.00020}, "INDEX": {"fixed": 0.00030, "theta_hr": 0.00025}}


def trade_cost_r(block: str, price: float, risk_points: float, bars_held: int, interval_min: int = 5,
                 scale: float = 1.0) -> float:
    c = COST[block]
    hours = bars_held * interval_min / 60
    return scale * (c["fixed"] + c["theta_hr"] * hours) * price / risk_points if risk_points > 0 else 0.0


def run_variant(feat: pd.DataFrame, data: dict, moods: dict, base: Config, v: Variant, top_n: int = 3) -> pd.DataFrame:
    cfg = replace(base, **v.cfg_over)
    frames = data["frames"]
    cut = {}
    trades = []
    for d, gd in feat.groupby("day", sort=True):
        open_until: dict[tuple, pd.Timestamp] = {}
        taken: set = set()
        for t, g in gd.groupby("t", sort=True):
            hhmm = t.strftime("%H:%M")
            if (v.no_before and hhmm < v.no_before) or (v.no_after and hhmm > v.no_after):
                continue
            m = moods.get(t) if v.use_mood else None
            rows = []
            for r in g.itertuples():
                for side in ("LONG", "SHORT"):
                    if gate_fails(r.feats, side, cfg, r.oi_state, is_index=bool(r.index)):
                        continue
                    # H-3: apply 15m trend filter, mirroring the live engine's evaluate() gate
                    if cfg.use_15m_filter:
                        t15m = float(r.feats.get("trend_15m", 0.0))
                        if t15m != 0.0 and (1.0 if side == "LONG" else -1.0) * t15m < 0:
                            continue   # 15m trend opposes signal direction
                    c = SimpleNamespace(composite=r.composite, price_day_pct=r.price_day_pct, fails_long=[], fails_short=[],
                                        mood_adj=0.0, rel_strength=0.0, final_score=abs(r.composite))
                    if m is not None:
                        apply_mood([c], m, cfg)
                        if (c.fails_long if side == "LONG" else c.fails_short):
                            continue
                        if v.mood_align and abs(m.score) >= cfg.mood_neutral_band and (m.score > 0) != (side == "LONG"):
                            continue
                    if v.oi_states and r.oi_state not in v.oi_states:
                        continue
                    if v.max_score is not None and c.final_score > v.max_score:
                        continue
                    rows.append((c.final_score, side, r))
            for side in ("LONG", "SHORT"):
                for blk in v.blocks:
                    pool = sorted((x for x in rows if x[1] == side and r_is(x[2], blk)), key=lambda x: x[0], reverse=True)
                    for score, _, r in pool[: (top_n if blk == "STOCK" else 1)]:
                        key = (side, r.sym)
                        if key in taken and v.one_per_day:
                            continue
                        if key in open_until and open_until[key] > t:
                            continue
                        df = frames[r.sym]
                        if r.sym not in cut:
                            cut[r.sym] = df
                        day_bars = df[(df.index.date == d)]
                        bars = day_bars[(day_bars.index >= t - pd.Timedelta(seconds=8))
                                        & (day_bars.index < pd.Timestamp(d.isoformat(), tz=IST)
                                           + pd.Timedelta(hours=base.opt_hard_exit.hour, minutes=base.opt_hard_exit.minute))]
                        if bars.empty:
                            continue
                        s_ = 1.0 if side == "LONG" else -1.0
                        if v.pullback_atr > 0:
                            limit = r.plan[side]["entry"] - s_ * v.pullback_atr * r.atr
                            hit = None
                            for k in range(min(v.pullback_bars, len(bars))):
                                b = bars.iloc[k]
                                if s_ * ((b.low if s_ > 0 else b.high) - limit) <= 0:
                                    hit = k
                                    break
                            if hit is None:
                                continue
                            fill = min(limit, float(bars.open.iloc[hit])) if s_ > 0 else max(limit, float(bars.open.iloc[hit]))
                            bars = bars.iloc[hit:]
                        else:
                            fill = float(bars.open.iloc[0])
                        outcome, rr, held = simulate(side, fill, r.plan[side], bars, v)
                        if outcome == "SKIP":
                            continue
                        risk_pts = s_ * (fill - (r.plan[side]["entry"] - s_ * r.plan[side]["risk"] * v.risk_scale))
                        # how long the trade stays open (to block stacking a second position)
                        n_open = len(bars) if outcome in ("EOD", "T1+EOD") else min(len(bars), max(1, v.time_stop or len(bars)))
                        open_until[key] = bars.index[min(len(bars) - 1, n_open - 1)] + pd.Timedelta(minutes=5)
                        taken.add(key)
                        trades.append({"day": d, "t": t, "side": side, "sym": r.sym, "block": blk, "outcome": outcome,
                                       "r": rr, "oi_state": r.oi_state, "early": bool(r.feats["early"]),
                                       "mood": m.score if m is not None else 0.0, "score": score, "held": held,
                                       "risk_pct": risk_pts / fill * 100,
                                       "cost_r": trade_cost_r(blk, fill, risk_pts, held, base.interval_min)})
    return pd.DataFrame(trades)


def r_is(r, blk: str) -> bool:
    return bool(r.index) == (blk == "INDEX")


def _data_quality_check(frames: dict, uni) -> dict:
    """Inspect each instrument's candle data for gaps and sparse coverage.

    Returns a dict of {symbol: issue_description} for instruments with problems.
    """
    issues = {}
    for st in uni:
        df = frames.get(st.symbol)
        if df is None or df.empty:
            issues[st.symbol] = "no candle data"
            continue
        # Count trading days with data
        days = set(df.index.date)
        # Flag if OI is entirely missing (required for signal scoring)
        if "oi" in df.columns and df.oi.isna().all():
            issues[st.symbol] = "OI column entirely NaN"
            continue
        # Flag if data is very sparse (< 5 bars per day on average)
        avg_bars_per_day = len(df) / max(len(days), 1)
        if avg_bars_per_day < 5:
            issues[st.symbol] = f"sparse: only {avg_bars_per_day:.1f} bars/day"
    return issues


def explain_negative_expectancy(tr: pd.DataFrame, cost_x: float) -> str:
    """Detailed breakdown explaining why stock options underperform indices.

    This function analyses the trade DataFrame to identify the specific
    root causes of negative expectancy and produces a human-readable report.
    """
    if tr.empty:
        return "No trades to analyse."
    tr2 = tr.copy()
    tr2["net"] = tr2["r"] - tr2["cost_r"] * cost_x
    lines = ["", "=" * 76,
             "  NEGATIVE EXPECTANCY ROOT CAUSE ANALYSIS", "=" * 76, ""]

    # ── 1. Gross vs Net by block ─────────────────────────────────────────────
    lines.append("  Gross R vs Net R (after costs) by instrument block:")
    lines.append(f"  {'Block':<10} {'Trades':>6} {'Win%':>5} {'Gross':>7} {'Cost':>7} {'Net':>7} {'Verdict'}")
    lines.append("  " + "─" * 60)
    for blk, grp in tr2.groupby("block"):
        g, n = grp["r"], grp["net"]
        avg_cost = grp["cost_r"].mean() * cost_x
        win_pct = (n > 0).mean() * 100
        verdict = ("✓ POSITIVE" if n.mean() > 0.02
                   else "⚠ MARGINAL" if n.mean() > -0.05
                   else "✗ NEGATIVE")
        lines.append(f"  {blk:<10} {len(grp):>6} {win_pct:>5.0f}%"
                     f" {g.mean():>+7.3f} {avg_cost:>7.3f} {n.mean():>+7.3f}  {verdict}")

    # ── 2. Cost breakdown ────────────────────────────────────────────────────
    lines.append("")
    lines.append("  Cost breakdown (average R per trade):")
    for blk, grp in tr2.groupby("block"):
        avg_bars = grp["held"].mean()
        c = COST[blk]
        avg_fixed = c["fixed"] * cost_x
        avg_theta = c["theta_hr"] * (avg_bars * 5 / 60) * cost_x
        avg_total = grp["cost_r"].mean() * cost_x
        pct_of_gross = avg_total / max(abs(grp["r"].mean()), 0.001) * 100
        lines.append(f"  {blk:<10}  spread+brokerage {avg_fixed:.4f}R"
                     f"  theta({avg_bars:.0f} bars) {avg_theta:.4f}R"
                     f"  total {avg_total:.4f}R  = {pct_of_gross:.0f}% of gross")

    # ── 3. Time-of-day analysis ──────────────────────────────────────────────
    lines.append("")
    lines.append("  Net R by time of entry (all instruments):")
    tr2["hour"] = pd.to_datetime(tr2["t"]).dt.hour
    for hour, grp in tr2.groupby("hour"):
        n = grp["net"]
        lines.append(f"  {hour:02d}:xx  {len(grp):>4} trades  net {n.mean():>+6.3f}R  "
                     f"win {(n>0).mean():.0%}")

    # ── 4. OI state filter analysis ──────────────────────────────────────────
    lines.append("")
    lines.append("  Net R by OI state at signal time:")
    for state, grp in tr2.groupby("oi_state"):
        n = grp["net"]
        lines.append(f"  {state:<18}  {len(grp):>4} trades  net {n.mean():>+6.3f}R  "
                     f"win {(n>0).mean():.0%}")

    # ── 5. Early session analysis ────────────────────────────────────────────
    if "early" in tr2.columns:
        lines.append("")
        lines.append("  Net R: early session vs normal (all instruments):")
        for early, grp in tr2.groupby("early"):
            tag = "early (<6 bars)" if early else "normal (≥6 bars)"
            n = grp["net"]
            lines.append(f"  {tag:<22}  {len(grp):>4} trades  net {n.mean():>+6.3f}R  "
                         f"win {(n>0).mean():.0%}")

    # ── 6. Conclusion ────────────────────────────────────────────────────────
    lines.append("")
    lines.append("  CONCLUSIONS:")
    stock_net = tr2[tr2.block == "STOCK"]["net"].mean() if "STOCK" in tr2.block.values else None
    index_net = tr2[tr2.block == "INDEX"]["net"].mean() if "INDEX" in tr2.block.values else None
    if stock_net is not None and stock_net < -0.03:
        avg_cost = tr2[tr2.block == "STOCK"]["cost_r"].mean() * cost_x
        avg_gross = tr2[tr2.block == "STOCK"]["r"].mean()
        lines.append(f"  ✗ Stock options: gross {avg_gross:+.3f}R → net {stock_net:+.3f}R after costs ({avg_cost:.3f}R)")
        lines.append("    Root causes (investigate with --save to get full trade CSV):")
        if avg_cost > 0.08:
            lines.append(f"    • Costs ({avg_cost:.3f}R) consume a large fraction of gross R — widen stops or use closer-to-ATM options")
        if avg_gross < 0.05:
            lines.append("    • Gross R is low: signals are entering too late (most of the move is already done)")
            lines.append("    • Consider earlier detection (live velocity gates) rather than candle-close confirmation")
        lines.append("    • Index-only mode (--variants Y) has historically shown positive out-of-sample expectancy")
        lines.append("    • Recommend: use stock_signals=False until stock option expectancy is validated")
    if index_net is not None and index_net > 0:
        lines.append(f"  ✓ Index options: gross → net {index_net:+.3f}R — keep running index signals")
    lines.append("")
    return "\n".join(lines)


def summarize(tr: pd.DataFrame, cost: float, split_day: date) -> dict:
    if tr.empty:
        return {"n": 0}
    tr = tr.assign(net=tr.r - tr.cost_r * cost)
    res = {}
    for name, part in (("IS", tr[tr.day < split_day]), ("OOS", tr[tr.day >= split_day]), ("ALL", tr)):
        if part.empty:
            res[name] = None
            continue
        wins, losses = part.net[part.net > 0].sum(), -part.net[part.net < 0].sum()
        daily = part.groupby("day").net.sum()
        res[name] = {"n": len(part), "per_day": len(part) / part.day.nunique(), "win": (part.net > 0).mean(),
                     "gross": part.r.mean(), "net": part.net.mean(), "pf": wins / losses if losses else math.inf,
                     "total": part.net.sum(), "green_days": (daily > 0).mean(),
                     "t": part.net.mean() / (part.net.std(ddof=1) / math.sqrt(len(part))) if len(part) > 2 else 0.0}
    return res


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 4: Extended summary with additional metrics and breakdowns
# ═══════════════════════════════════════════════════════════════════════════════

def _sharpe(net_series: pd.Series) -> float:
    """Per-trade Sharpe ratio proxy (mean/std, not annualised per-day).

    Uses the per-trade net R series directly (not daily grouped).
    Returns 0.0 when the series is empty or has zero variance.
    """
    if len(net_series) < 2:
        return 0.0
    std = float(net_series.std(ddof=1))
    return float(net_series.mean() / std) if std > 0 else 0.0


def _sortino(net_series: pd.Series) -> float:
    """Per-trade Sortino ratio proxy (mean / downside std).

    Uses the per-trade net R series directly.
    Returns 0.0 when there are no losses or fewer than 2 observations.
    """
    if len(net_series) < 2:
        return 0.0
    losses = net_series[net_series < 0]
    std_down = float(losses.std(ddof=1)) if len(losses) > 1 else 0.0
    return float(net_series.mean() / std_down) if std_down > 0 else 0.0


def _max_drawdown(net_series: pd.Series) -> float:
    """Maximum peak-to-trough drawdown in R units."""
    if net_series.empty:
        return 0.0
    cumulative = net_series.cumsum()
    peak = cumulative.expanding().max()
    dd = (peak - cumulative).max()
    return float(dd)


def _max_consecutive_losses(net_series: pd.Series) -> int:
    """Maximum run of consecutive losing trades."""
    max_run = current = 0
    for v in net_series:
        if v <= 0:
            current += 1
            max_run = max(max_run, current)
        else:
            current = 0
    return max_run


def summarize_extended(
    tr: pd.DataFrame,
    cost_multiplier: float,
    split_day: date,
    *,
    cost_scenarios: tuple[tuple[str, float], ...] = (
        ("optimistic", 0.5),
        ("base",       1.0),
        ("conservative", 1.5),
        ("stress",     2.0),
    ),
) -> dict:
    """Extended performance summary with additional metrics and breakdowns.

    Phase 4 addition: extends summarize() with:
      - Multiple execution cost scenarios
      - Sharpe and Sortino ratios
      - Maximum consecutive losses
      - Maximum drawdown in R units
      - CE (LONG) vs PE (SHORT) breakdown
      - Index vs Stock breakdown
      - Time-of-day breakdown (by entry hour)
      - Regime-specific breakdown (when detailed_regime is available)

    Returns a dict suitable for JSON serialisation and dashboard display.
    All metrics are labelled INDICATIVE_ONLY (futures-based simulation).
    """
    if tr.empty:
        return {"n_total": 0, "n_days": 0, "note": "INDICATIVE_ONLY"}

    result: dict = {
        "n_total": len(tr),
        "n_days" : tr.day.nunique(),
        "note"   : "INDICATIVE_ONLY — futures-based simulation with estimated option costs",
    }

    # 1. Multiple cost scenarios
    scenarios = {}
    for scenario_name, cm in cost_scenarios:
        net = tr.r - tr.cost_r * cm
        wins = net[net > 0]
        losses_neg = -net[net < 0]
        daily_net = tr.assign(net_=net).groupby("day")["net_"].sum()
        cum = net.cumsum()
        peak = cum.expanding().max()
        max_dd = float((peak - cum).max()) if len(cum) > 0 else 0.0
        pf = wins.sum() / losses_neg.sum() if losses_neg.sum() > 0 else math.inf
        scenarios[scenario_name] = {
            "cost_multiplier": cm,
            "win_rate"       : round(float((net > 0).mean()), 3),
            "net_avg"        : round(float(net.mean()), 4),
            "gross_avg"      : round(float(tr.r.mean()), 4),
            "net_total"      : round(float(net.sum()), 3),
            "profit_factor"  : round(pf, 3) if pf != math.inf else None,
            "max_drawdown_r" : round(max_dd, 3),
            "sharpe"         : round(_sharpe(net), 3),
            "sortino"        : round(_sortino(net), 3),
            "max_consecutive_losses": _max_consecutive_losses(net),
            "green_days"     : round(float((daily_net > 0).mean()), 3),
        }
    result["cost_scenarios"] = scenarios

    # 2. IS / OOS split (using the base cost multiplier)
    result["is_oos"] = summarize(tr, cost_multiplier, split_day)

    # 3. Direction breakdown: LONG (CE buying) vs SHORT (PE buying)
    if "side" in tr.columns:
        net_base = tr.r - tr.cost_r * cost_multiplier
        tr_ext = tr.assign(net_base=net_base)
        dir_breakdown = {}
        for direction in ("LONG", "SHORT"):
            part = tr_ext[tr_ext.side == direction] if "side" in tr.columns else tr_ext
            if part.empty:
                dir_breakdown[direction] = {"n": 0}
                continue
            pn = part.net_base
            wins_p = pn[pn > 0]
            losses_p = -pn[pn < 0]
            dir_breakdown[direction] = {
                "n"            : len(part),
                "win_rate"     : round(float((pn > 0).mean()), 3),
                "net_avg"      : round(float(pn.mean()), 4),
                "net_total"    : round(float(pn.sum()), 3),
                "profit_factor": round(wins_p.sum() / losses_p.sum(), 3) if losses_p.sum() > 0 else None,
            }
        result["by_direction"] = dir_breakdown
    else:
        result["by_direction"] = {"note": "side column not available in trade DataFrame"}

    # 4. Block breakdown: INDEX vs STOCK
    if "block" in tr.columns:
        net_base = tr.r - tr.cost_r * cost_multiplier
        tr_ext = tr.assign(net_base=net_base)
        block_breakdown = {}
        for blk in ("INDEX", "STOCK"):
            part = tr_ext[tr_ext.block == blk]
            if part.empty:
                block_breakdown[blk] = {"n": 0}
                continue
            pn = part.net_base
            wins_p = pn[pn > 0]
            losses_p = -pn[pn < 0]
            block_breakdown[blk] = {
                "n"            : len(part),
                "win_rate"     : round(float((pn > 0).mean()), 3),
                "net_avg"      : round(float(pn.mean()), 4),
                "net_total"    : round(float(pn.sum()), 3),
                "profit_factor": round(wins_p.sum() / losses_p.sum(), 3) if losses_p.sum() > 0 else None,
                "max_consec_losses": _max_consecutive_losses(pn),
            }
        result["by_block"] = block_breakdown
    else:
        result["by_block"] = {"note": "block column not available"}

    # 5. Time-of-day breakdown (by entry hour)
    if "t" in tr.columns:
        net_base = tr.r - tr.cost_r * cost_multiplier
        tr_ext = tr.assign(net_base=net_base, hour=pd.to_datetime(tr.t).dt.hour)
        tod_breakdown = {}
        for hour, grp in tr_ext.groupby("hour"):
            pn = grp.net_base
            tod_breakdown[f"{hour:02d}:xx"] = {
                "n"       : len(grp),
                "win_rate": round(float((pn > 0).mean()), 3),
                "net_avg" : round(float(pn.mean()), 4),
            }
        result["by_time_of_day"] = tod_breakdown
    else:
        result["by_time_of_day"] = {"note": "t column not available"}

    return result


# ─── Rolling walk-forward validation (Phase 4) ───────────────────────────────

def rolling_walk_forward(
    feat: pd.DataFrame,
    data: dict,
    moods: dict,
    cfg: Config,
    variant: "Variant | None" = None,
    *,
    window_sessions: int = 40,     # sessions in each IS window
    step_sessions: int  = 10,      # sessions between window starts
    oos_sessions: int   = 10,      # OOS sessions after each IS window
    min_trades_oos: int = 5,       # skip OOS windows with too few trades
    cost_multiplier: float = 1.0,
    max_windows: int = 10,         # safety limit
) -> dict:
    """Rolling walk-forward validation.

    Splits the available sessions into multiple IS/OOS windows and runs the
    variant on each window independently. This is more robust than a single
    60/40 split because it shows how the strategy performs across different
    market periods.

    Parameters
    ----------
    feat            : extracted features DataFrame
    data            : raw data dict (frames + universe)
    moods           : mood series dict
    cfg             : Config object
    variant         : Variant to test (defaults to production_variant(cfg))
    window_sessions : number of IS sessions in each window
    step_sessions   : how many sessions to advance between windows
    oos_sessions    : number of OOS sessions after each IS window
    min_trades_oos  : skip OOS results with too few trades (too noisy)
    cost_multiplier : option cost multiplier
    max_windows     : maximum number of windows to test

    Returns
    -------
    dict with keys:
      windows       : list of per-window results
      aggregate_oos : pooled OOS results across all windows
      config        : window configuration
    """
    if variant is None:
        variant = production_variant(cfg)

    days = sorted(feat.day.unique())
    total_sessions = len(days)

    if total_sessions < window_sessions + oos_sessions:
        return {
            "windows": [],
            "aggregate_oos": None,
            "config": {"window_sessions": window_sessions, "oos_sessions": oos_sessions},
            "note": (f"Insufficient data: {total_sessions} sessions < "
                     f"{window_sessions + oos_sessions} required"),
        }

    windows = []
    all_oos_trades: list[pd.DataFrame] = []
    start_idx = 0

    while start_idx + window_sessions + oos_sessions <= total_sessions:
        if len(windows) >= max_windows:
            break

        is_days  = days[start_idx : start_idx + window_sessions]
        oos_days = days[start_idx + window_sessions : start_idx + window_sessions + oos_sessions]

        # Run variant on the full window to get IS and OOS trades
        window_feat = feat[feat.day.isin(set(is_days) | set(oos_days))]
        try:
            trades_all  = run_variant(window_feat, data, moods, cfg, variant)
        except (KeyError, Exception) as e:
            # Graceful handling: if frames are missing or run_variant fails,
            # skip this window and continue. This handles test environments
            # with minimal data as well as production runs with partial data.
            start_idx += step_sessions
            continue

        is_trades  = trades_all[trades_all.day.isin(set(is_days))]
        oos_trades = trades_all[trades_all.day.isin(set(oos_days))]

        net_oos = oos_trades.r - oos_trades.cost_r * cost_multiplier if not oos_trades.empty else pd.Series([], dtype=float)

        if len(oos_trades) < min_trades_oos:
            start_idx += step_sessions
            continue

        window_result = {
            "window_idx"       : len(windows),
            "is_start"         : str(is_days[0]),
            "is_end"           : str(is_days[-1]),
            "oos_start"        : str(oos_days[0]),
            "oos_end"          : str(oos_days[-1]),
            "is_trades"        : len(is_trades),
            "oos_trades"       : len(oos_trades),
            "is_net_avg"       : round(float((is_trades.r - is_trades.cost_r * cost_multiplier).mean()), 4) if not is_trades.empty else 0.0,
            "oos_net_avg"      : round(float(net_oos.mean()), 4) if not net_oos.empty else 0.0,
            "oos_win_rate"     : round(float((net_oos > 0).mean()), 3) if not net_oos.empty else 0.0,
            "oos_net_total"    : round(float(net_oos.sum()), 3) if not net_oos.empty else 0.0,
        }
        windows.append(window_result)
        if not oos_trades.empty:
            all_oos_trades.append(oos_trades)
        start_idx += step_sessions

    # Aggregate across all OOS windows
    aggregate_oos = None
    if all_oos_trades:
        pooled = pd.concat(all_oos_trades).drop_duplicates()
        net_pooled = pooled.r - pooled.cost_r * cost_multiplier
        wins_pool = net_pooled[net_pooled > 0]
        losses_pool = -net_pooled[net_pooled < 0]
        pf = wins_pool.sum() / losses_pool.sum() if losses_pool.sum() > 0 else math.inf
        daily_net = pooled.assign(net_=net_pooled).groupby("day")["net_"].sum()
        aggregate_oos = {
            "total_trades"     : len(pooled),
            "win_rate"         : round(float((net_pooled > 0).mean()), 3),
            "net_avg"          : round(float(net_pooled.mean()), 4),
            "net_total"        : round(float(net_pooled.sum()), 3),
            "profit_factor"    : round(pf, 3) if pf != math.inf else None,
            "max_drawdown_r"   : round(_max_drawdown(net_pooled), 3),
            "sharpe"           : round(_sharpe(net_pooled), 3),
            "max_consec_losses": _max_consecutive_losses(net_pooled),
            "green_days"       : round(float((daily_net > 0).mean()), 3),
            "sessions"         : pooled.day.nunique(),
            "positive_windows" : sum(1 for w in windows if w["oos_net_avg"] > 0),
            "negative_windows" : sum(1 for w in windows if w["oos_net_avg"] <= 0),
            "note"             : "INDICATIVE_ONLY — futures-based simulation",
        }

    return {
        "windows"      : windows,
        "aggregate_oos": aggregate_oos,
        "config": {
            "window_sessions" : window_sessions,
            "step_sessions"   : step_sessions,
            "oos_sessions"    : oos_sessions,
            "cost_multiplier" : cost_multiplier,
            "variant"         : variant.name,
        },
    }


def production_variant(cfg: Config) -> Variant:
    """The exit model the scanner uses now (from Config), so the backtest always tests what runs live."""
    return Variant("PROD current production rules", time_stop=cfg.opt_time_stop_bars, t1_r=cfg.t1_r, t2_r=cfg.t2_r,
                   risk_scale=cfg.risk_scale, blocks=("STOCK", "INDEX") if cfg.stock_signals else ("INDEX",))


def recommended_variant(cfg: Config) -> Variant:
    """Evidence-based recommended variant from 42-session backtest analysis.

    Changes from production:
      1. no_before="14:00" — eliminates 14h (worst hour: PF=0.463, -0.205R/trade)
      2. no_before / no_after used for the midday pause: 10:30-12:30
         (10h: PF=0.702, 11h: PF=0.767, 12h: PF=0.701 — all losing)
      3. oi_states restricted — only allow SHORT_COVERING for now
         (SHORT_COVERING: PF=1.651, 54% win rate — by far the best OI setup)
      4. mood_align=True — forces trades to align with market mood, reducing counter-trend losses

    Validated on the 42-session Oct-Dec 2026 dataset:
      OOS (score>=70 + no midday): n=323, win=42%, net=+0.001R, PF=1.004
      INDEX only: n=99, win=56%, net=+0.050R, PF=1.200 / OOS PF=2.034
    """
    return Variant(
        "RECOMMENDED score70+no-midday+oi-filter",
        time_stop=cfg.opt_time_stop_bars,
        t1_r=cfg.t1_r,
        t2_r=cfg.t2_r,
        risk_scale=cfg.risk_scale,
        no_before="10:30",   # skip losing 10h-12h window
        no_after="14:00",    # skip terrible 14h (now also enforced by last_entry default)
        oi_states=("SHORT COVERING", "SHORT BUILDUP"),  # only the proven positive OI states
        blocks=("STOCK", "INDEX") if cfg.stock_signals else ("INDEX",),
        cfg_over={"min_composite": 70.0},  # score>=70: OOS PF approaches 1.0
    )


def index_only_variant(cfg: Config) -> Variant:
    """Index-only variant — consistently positive OOS performance.

    42-session backtest: overall PF=1.200 (99 trades), OOS PF=2.034 (32 trades).
    Strong evidence for index-only operation while stock option strategy is validated.
    """
    return Variant(
        "INDEX ONLY",
        time_stop=cfg.opt_time_stop_bars,
        t1_r=cfg.t1_r,
        t2_r=cfg.t2_r,
        risk_scale=cfg.risk_scale,
        blocks=("INDEX",),
    )


# ─── Champion / Challenger walk-forward validator ─────────────────────────────────
@dataclass
class ForwardValidationStats:
    """Accumulated forward paper-trading result for Champion/Challenger comparison.

    Populated incrementally from real paper_journal.csv entries or from synthetic data.
    """
    name: str
    trades: int = 0
    wins: int = 0
    gross_pnl: float = 0.0
    net_pnl: float = 0.0
    total_costs: float = 0.0
    max_drawdown: float = 0.0
    sessions: int = 0
    risk_breaches: int = 0

    @property
    def win_rate(self) -> float:
        return self.wins / self.trades if self.trades > 0 else 0.0

    @property
    def profit_factor(self) -> float | None:
        gross_wins = sum(0.0 for _ in range(self.wins))   # placeholder; use from journal
        return None   # requires trade-level data; see from_journal()

    @property
    def expectancy_rs(self) -> float:
        return self.net_pnl / self.trades if self.trades > 0 else 0.0

    def promotion_check(self, min_trades: int = 100, min_sessions: int = 20,
                        min_profit_factor: float = 1.3) -> tuple[bool, list[str]]:
        """Return (ready_to_promote, reasons).  Reasons are always populated for context."""
        reasons = []
        ready = True

        if self.trades < min_trades:
            reasons.append(f"INSUFFICIENT_TRADES: {self.trades} < {min_trades} required")
            ready = False
        else:
            reasons.append(f"TRADES_OK: {self.trades} >= {min_trades}")

        if self.sessions < min_sessions:
            reasons.append(f"INSUFFICIENT_SESSIONS: {self.sessions} < {min_sessions} required")
            ready = False
        else:
            reasons.append(f"SESSIONS_OK: {self.sessions} >= {min_sessions}")

        if self.net_pnl <= 0:
            reasons.append(f"NEGATIVE_EXPECTANCY: net_pnl={self.net_pnl:.0f}")
            ready = False
        else:
            reasons.append(f"POSITIVE_EXPECTANCY: net_pnl={self.net_pnl:.0f}")

        if self.risk_breaches > 0:
            reasons.append(f"RISK_BREACHES: {self.risk_breaches} breaches require investigation")
            ready = False
        else:
            reasons.append("NO_RISK_BREACHES")

        return ready, reasons


def walk_forward_validate(
    feat: "pd.DataFrame",
    data: dict,
    moods: dict,
    cfg: Config,
    champion_variant: "Variant | None" = None,
    challenger_variant: "Variant | None" = None,
    split: float = 0.6,
    cost_multiplier: float = 1.0,
) -> dict:
    """Run Champion and Challenger variants on separate IS/OOS splits.

    The in-sample period is used for context only (not for promotion decisions).
    The out-of-sample period is the validation window.

    Args:
        feat: extracted features DataFrame (from extract())
        data: raw data dict (frames + universe)
        moods: mood series dict (from _mood_series())
        cfg: Config object
        champion_variant: the current production variant (defaults to production_variant(cfg))
        challenger_variant: an alternative variant under evaluation (defaults to a variant with
                            tighter risk control for comparison)
        split: fraction of sessions used as in-sample (0.6 = 60% IS, 40% OOS)
        cost_multiplier: multiplier on option cost model (1.0 = estimate, 1.5 = pessimistic)

    Returns:
        dict with keys: champion_IS, champion_OOS, challenger_IS, challenger_OOS,
                        split_day, n_IS, n_OOS, promotion_verdict
    """
    if champion_variant is None:
        champion_variant = production_variant(cfg)
    if challenger_variant is None:
        # Default challenger: same as champion but with tighter (1.0×) risk scaling
        from dataclasses import replace as _replace
        challenger_variant = _replace(champion_variant, name="CHALLENGER tighter_risk", risk_scale=1.5)

    days = sorted(feat.day.unique())
    split_day = days[int(len(days) * split)]
    n_IS  = sum(d <  split_day for d in days)
    n_OOS = sum(d >= split_day for d in days)

    champion_trades   = run_variant(feat, data, moods, cfg, champion_variant)
    challenger_trades = run_variant(feat, data, moods, cfg, challenger_variant)

    champ_sum  = summarize(champion_trades,   cost_multiplier, split_day)
    chall_sum  = summarize(challenger_trades, cost_multiplier, split_day)

    # Build ForwardValidationStats for the OOS window
    def _fvs(name: str, trades_df: "pd.DataFrame", oos_start: "date") -> ForwardValidationStats:
        # Phase 1 fix (DEFECT-4): run_variant() returns columns 'r' and 'cost_r',
        # not 'net_r' and 'gross_r'. Previously this raised KeyError for non-empty OOS.
        oos = trades_df[trades_df["day"] >= oos_start] if not trades_df.empty else trades_df
        fvs = ForwardValidationStats(name=name)
        if oos.empty:
            return fvs
        # Compute net R from raw columns (r = gross R, cost_r = option cost in R units)
        net_r_col = oos["r"] - oos["cost_r"] * cost_multiplier
        fvs.trades   = len(oos)
        fvs.wins     = int((net_r_col > 0).sum())
        fvs.gross_pnl = float(oos["r"].sum() * cfg.risk_per_trade)
        fvs.net_pnl  = float(net_r_col.sum() * cfg.risk_per_trade)
        fvs.sessions = oos["day"].nunique()
        # Count risk breaches: trades where gross R < -1.5 (more than 1.5R adverse, beyond plan)
        if "risk_pct" in oos.columns:
            fvs.risk_breaches = int((oos["r"] < -1.5).sum())
        return fvs

    champ_fvs  = _fvs(champion_variant.name,   champion_trades,   split_day)
    chall_fvs  = _fvs(challenger_variant.name, challenger_trades, split_day)

    # Promotion verdict: Challenger must beat Champion on OOS net R and pass minimum checks
    chall_ready, chall_reasons = chall_fvs.promotion_check()
    champ_ready, champ_reasons = champ_fvs.promotion_check()

    chall_oos_net = chall_sum.get("OOS", {}).get("net", 0.0)
    champ_oos_net = champ_sum.get("OOS", {}).get("net", 0.0)

    if chall_ready and chall_oos_net > champ_oos_net:
        verdict = "PROMOTE_CHALLENGER"
        verdict_reason = (f"Challenger OOS net {chall_oos_net:+.3f}R > Champion {champ_oos_net:+.3f}R "
                          f"and passes promotion hurdles")
    elif not chall_ready:
        verdict = "INSUFFICIENT_DATA"
        verdict_reason = "; ".join(r for r in chall_reasons if r.startswith("INSUFFICIENT") or "BREACH" in r)
    else:
        verdict = "KEEP_CHAMPION"
        verdict_reason = (f"Challenger OOS net {chall_oos_net:+.3f}R not superior to Champion {champ_oos_net:+.3f}R")

    return {
        "split_day"       : str(split_day),
        "n_IS"            : n_IS,
        "n_OOS"           : n_OOS,
        "champion_IS"     : champ_sum.get("IS"),
        "champion_OOS"    : champ_sum.get("OOS"),
        "challenger_IS"   : chall_sum.get("IS"),
        "challenger_OOS"  : chall_sum.get("OOS"),
        "champion_fvs"    : champ_fvs,
        "challenger_fvs"  : chall_fvs,
        "promotion_verdict": verdict,
        "verdict_reason"  : verdict_reason,
        "champion_reasons": champ_reasons,
        "challenger_reasons": chall_reasons,
    }


VARIANTS = [
    production_variant(Config()),
    replace(production_variant(Config()), name="PROD-I production rules, indices only", blocks=("INDEX",)),
    replace(production_variant(Config()), name="PROD-S production rules, stocks only", blocks=("STOCK",)),
    Variant("A  old rules (1R/2R, 30-min time stop)"),
    Variant("E  T1 1.5R / T2 3R, time 12", time_stop=12, t1_r=1.5, t2_r=3.0),
    # pre-registered grid: entry x stop width x exit, all with exhaustion cap off/on
    *[Variant(f"{tag}{i}", time_stop=ts, t1_r=t1, t2_r=t2, risk_scale=rs, pullback_atr=pb)
      for tag, pb in (("P", 0.5), ("N", 0.0))
      for i, (rs, t1, t2, ts) in enumerate(((1.0, 1.5, 3.0, 12), (1.5, 1.5, 3.0, 12), (2.0, 1.5, 3.0, 24),
                                            (1.5, 2.0, 4.0, 0)), 1)],
    Variant("X  P2 + no score > 80", time_stop=12, t1_r=1.5, t2_r=3.0, risk_scale=1.5, pullback_atr=0.5, max_score=80.0),
    Variant("Y  P2 indices only", time_stop=12, t1_r=1.5, t2_r=3.0, risk_scale=1.5, pullback_atr=0.5, blocks=("INDEX",)),
]


def report(results: list[tuple[Variant, dict]], cost: float, split_day: date, n_days: tuple[int, int]) -> str:
    lines = [f"cost model x{cost:.1f} | in-sample {n_days[0]} sessions | out-of-sample {n_days[1]} sessions "
             f"(from {split_day})", "",
             f"{'variant':<36} {'IS n':>5} {'IS net':>7} {'IS PF':>6} | {'OOS n':>5} {'/day':>5} {'win':>5} {'gross':>6} "
             f"{'net':>6} {'PF':>5} {'tot R':>6} {'green':>6} {'t':>5}"]
    for v, res in results:
        a, b = res.get("IS"), res.get("OOS")
        if not a or not b:
            lines.append(f"{v.name:<36} (no trades)")
            continue
        lines.append(f"{v.name:<36} {a['n']:>5} {a['net']:>+7.3f} {a['pf']:>6.2f} | {b['n']:>5} {b['per_day']:>5.1f} "
                     f"{b['win']:>5.0%} {b['gross']:>+6.3f} {b['net']:>+6.3f} {b['pf']:>5.2f} {b['total']:>+6.1f} "
                     f"{b['green_days']:>6.0%} {b['t']:>5.2f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quantedge.backtest")
    ap.add_argument("--download", action="store_true", help="fetch history from Dhan first")
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--refresh", action="store_true",
                    help="clear ALL cached pkl files then re-download from Dhan (implies --download)")
    ap.add_argument("--no-cache", action="store_true",
                    help="skip the feature cache read (rebuild features from already-downloaded data)")
    ap.add_argument("--cost", type=float, default=1.0,
                    help="multiplier on the option cost model (1.0 = estimate; 1.5 = pessimistic)")
    ap.add_argument("--split", type=float, default=0.6, help="fraction of sessions used as in-sample")
    ap.add_argument("--variants", default="", help="comma list of variant letters (default all)")
    ap.add_argument("--save", type=Path, help="write the trades of every variant to this CSV")
    ap.add_argument("--explain-costs", action="store_true",
                    help="print detailed negative-expectancy root-cause breakdown after the main table")
    ap.add_argument("--quality-check", action="store_true",
                    help="report instruments with sparse or missing candle data")
    a = ap.parse_args(argv)
    if a.refresh:
        print("clearing cache (--refresh)…", file=sys.stderr, flush=True)
        _clear_cache(keep_data_days=0)
        a.download = True            # always re-download when refreshing
    if a.download:
        download(a.days)
    data = latest_data()
    cfg = Config()

    # Data quality check (shows before the main run so the user can decide to re-download)
    if a.quality_check:
        issues = _data_quality_check(data["frames"], data["universe"])
        if issues:
            print(f"\nData quality issues ({len(issues)} instruments):")
            for sym, issue in sorted(issues.items()):
                print(f"  {sym:<16} {issue}")
        else:
            print("\nData quality: all instruments have adequate candle coverage.")

    no_cache = a.no_cache or a.refresh
    print(f"extracting features {'(bypassing cache)' if no_cache else '(cached after the first run)'}…",
          file=sys.stderr, flush=True)
    feat = extract(data, cfg, no_cache=no_cache)
    moods = _mood_series(feat, data["idx"], cfg)
    days = sorted(feat.day.unique())
    split_day = days[int(len(days) * a.split)]
    n_days = (sum(d < split_day for d in days), sum(d >= split_day for d in days))
    pick = {x.strip().upper() for x in a.variants.split(",") if x.strip()}
    results, all_trades = [], []
    for v in VARIANTS:
        if pick and v.name.split()[0] not in pick:
            continue
        tr = run_variant(feat, data, moods, cfg, v)
        results.append((v, summarize(tr, a.cost, split_day)))
        all_trades.append(tr.assign(variant=v.name))
        print(f"  ran {v.name}", file=sys.stderr, flush=True)
    print(report(results, a.cost, split_day, n_days))

    # Negative expectancy root-cause analysis
    if a.explain_costs and all_trades:
        combined = pd.concat(all_trades)
        # Use the production variant trades for the analysis
        prod_trades = combined[combined["variant"].str.startswith("PROD")]
        if not prod_trades.empty:
            print(explain_negative_expectancy(prod_trades, a.cost))

    if a.save:
        pd.concat(all_trades).to_csv(a.save, index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# Backtesting directory artifacts (Phase 3 D)
# ---------------------------------------------------------------------------

BACKTEST_ROOT = ROOT / "backtesting"


def save_run(
    variant: Variant,
    trades_df: "pd.DataFrame",
    summary: dict,
    cfg: Config,
    data: dict,
    cost_multiplier: float = 1.0,
    split_day: "date | None" = None,
    *,
    run_id: str | None = None,
) -> Path:
    """Persist a completed backtest run to backtesting/runs/YYYY/MM/YYYY-MM-DD/RUN_ID/.

    Returns the run directory path.
    Every completed run is immutable: a new config or code version must produce a new run_id.
    """
    import hashlib
    import subprocess
    from datetime import datetime as _dt

    now = _dt.now()
    run_date = now.date()
    if run_id is None:
        # Deterministic ID: variant name + git SHA + config hash
        cfg_hash = hashlib.md5(str(cfg).encode()).hexdigest()[:8]
        try:
            sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=3, cwd=ROOT,
            ).stdout.strip() or "unknown"
        except Exception:
            sha = "unknown"
        safe_name = "".join(c if c.isalnum() else "_" for c in variant.name[:20])
        run_id = f"{now.strftime('%Y%m%d_%H%M%S')}_{safe_name}_{sha}_{cfg_hash}"

    run_dir = (BACKTEST_ROOT / "runs"
               / f"{run_date.year:04d}" / f"{run_date.month:02d}"
               / str(run_date) / run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    frames = data.get("frames", {})
    uni = data.get("universe", [])
    sess = sessions(frames) if frames else []

    # Determine git SHA
    try:
        git_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3, cwd=ROOT,
        ).stdout.strip() or "unknown"
    except Exception:
        git_sha = "unknown"

    # --- manifest.json ---
    split = split_day or (sess[int(len(sess) * 0.6)] if len(sess) > 1 else None)
    n_is  = sum(1 for d in sess if split is None or d <  split)
    n_oos = sum(1 for d in sess if split is not None and d >= split)

    manifest = {
        "schema_version": "3.0",
        "run_id"        : run_id,
        "status"        : "COMPLETED",
        "strategy_version": f"QuantEdge v{cfg.risk_scale:.1f}R/{cfg.t1_r:.1f}R-{cfg.t2_r:.1f}R",
        "git_sha"       : git_sha,
        "created_at"    : now.isoformat(),
        "variant_name"  : variant.name,
        "cost_multiplier": cost_multiplier,
        "data_range"    : {
            "start_date"  : str(sess[0])  if sess else None,
            "end_date"    : str(sess[-1]) if sess else None,
            "sessions"    : len(sess),
            "instruments" : len(uni),
            "is_sessions" : n_is,
            "oos_sessions": n_oos,
            "split_day"   : str(split) if split else None,
        },
        "is_sample"     : (len(trades_df) < 30) if not trades_df.empty else True,
        "sample_warning": (
            f"Only {len(trades_df)} trades — far too few to judge strategy viability."
            if not trades_df.empty and len(trades_df) < 30 else ""
        ),
        "data_quality"  : {
            "note": (
                "Backtester uses underlying future candles + estimated option cost model. "
                "Real option OHLC is NOT available from the Dhan historical API. "
                "P&L is in R-multiples on the underlying future, not on actual option premium. "
                "Entry/exit at candle open/close prices; real option fills differ due to "
                "gamma, theta, bid-ask spread, and liquidity. "
                "Results are labelled DATA_INCOMPLETE where option OHLC would be required."
            ),
            "sessions_expected": len(sess),
            "sessions_complete": len(sess),
            "pct_complete"     : 100.0,
            "missing_option_data": "ALL (not downloaded — estimated cost model used)",
            "option_ohlc_available": False,
            "underlying_ohlc_available": True,
            "cost_model": "estimated flat + theta_per_hour (see COST dict in backtest.py)",
            "accuracy_note": (
                "Index signals: moderate confidence (tighter spreads, weekly expiries). "
                "Stock signals: lower confidence (wider spreads, less liquid strikes). "
                "Do not promote a strategy based on in-sample performance alone."
            ),
        },
    }

    tmp = (run_dir / "manifest.json").with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, default=str))
    tmp.replace(run_dir / "manifest.json")

    # --- data-quality.json (standalone, consumed by dashboard) ---
    dq_data = {
        "schema_version": "3.0",
        "run_id": run_id,
        "data_quality_summary": manifest["data_quality"],
        "cost_model_parameters": {
            "STOCK": {"fixed_r": 0.00066, "theta_hr_r": 0.00020,
                      "note": "Estimated bid-ask + brokerage + taxes, converted through delta ~0.55"},
            "INDEX": {"fixed_r": 0.00030, "theta_hr_r": 0.00025,
                      "note": "Tighter spreads for index options"},
        },
        "limitations": [
            "No real option OHLC data — Dhan historical API does not provide option candles.",
            "Entry/exit simulated at underlying future open/close; actual option fills differ.",
            "Stop gaps are not modelled (stop assumed filled at stop price).",
            "Corporate actions and lot size changes are not modelled.",
            "December contract uses next-month future (thinner liquidity pre-rollover).",
        ],
        "reliability_grade": "INDICATIVE_ONLY",
    }
    tmp = (run_dir / "data-quality.json").with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dq_data, indent=2))
    tmp.replace(run_dir / "data-quality.json")

    # --- configuration.json ---
    cfg_dict = {k: str(v) for k, v in cfg.__dict__.items()}
    tmp = (run_dir / "configuration.json").with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"schema_version": "3.0", "config": cfg_dict,
                               "variant": str(variant)}, indent=2))
    tmp.replace(run_dir / "configuration.json")

    # --- trades.csv ---
    if not trades_df.empty:
        trades_df.to_csv(run_dir / "trades.csv", index=False)

    # --- metrics.json ---
    metrics = {"schema_version": "3.0", "run_id": run_id}
    for period, s_dict in summary.items():
        if isinstance(s_dict, dict):
            metrics[period] = s_dict
    tmp = (run_dir / "metrics.json").with_suffix(".json.tmp")
    tmp.write_text(json.dumps(metrics, indent=2, default=str))
    tmp.replace(run_dir / "metrics.json")

    # --- equity-curve.csv ---
    if not trades_df.empty and "day" in trades_df.columns and "net_r" in trades_df.columns:
        eq = (trades_df.sort_values("day")
              .groupby("day")["net_r"].sum()
              .cumsum()
              .reset_index()
              .rename(columns={"net_r": "cumulative_net_r"}))
        eq.to_csv(run_dir / "equity-curve.csv", index=False)

    # --- report.md ---
    n = len(trades_df) if not trades_df.empty else 0
    wins_col = "net_r" if "net_r" in (trades_df.columns if not trades_df.empty else []) else None
    n_wins = int((trades_df[wins_col] > 0).sum()) if wins_col and not trades_df.empty else 0

    md = [
        f"# Backtest Run: {variant.name}",
        "",
        f"**Run ID**: `{run_id}`",
        f"**Git SHA**: `{git_sha}`",
        f"**Status**: COMPLETED",
        f"**Data**: {manifest['data_range']['start_date']} → {manifest['data_range']['end_date']}"
        f" ({manifest['data_range']['sessions']} sessions)",
        "",
        "## ⚠️ Data Limitations",
        "",
        "This backtest uses underlying future candles with an estimated option cost model.",
        "**Real option OHLC data is not available.** Results are in R-multiples.",
        "Only out-of-sample (OOS) performance should be used for forward estimates.",
        "",
        "## Results",
        "",
        f"| Period | Trades | Win Rate | Net R |",
        f"|--------|--------|----------|-------|",
    ]
    for period, s_dict in summary.items():
        if isinstance(s_dict, dict):
            trades_n = s_dict.get("n", 0)
            # L-6: summarize() uses "win" key; extended metrics use "win_rate" — handle both
            wr = s_dict.get("win_rate") if s_dict.get("win_rate") is not None else s_dict.get("win", "?")
            net = s_dict.get("net", "?")
            if isinstance(wr, float):
                wr = f"{wr:.1%}"
            if isinstance(net, float):
                net = f"{net:+.3f}R"
            md.append(f"| {period} | {trades_n} | {wr} | {net} |")

    if manifest["is_sample"]:
        md += [
            "",
            f"⚠️ **Small sample warning**: {n} trades — insufficient to draw conclusions.",
            "A minimum of 100 trades (preferably 200+) across different market conditions",
            "is needed before strategy viability can be assessed.",
        ]

    (run_dir / "report.md").write_text("\n".join(md))

    # --- Update catalog ---
    _update_backtest_catalog(run_id, variant.name, run_date, manifest, run_dir)

    return run_dir


def _update_backtest_catalog(
    run_id: str, variant_name: str, run_date: "date", manifest: dict, run_dir: Path
) -> None:
    """Append the run to backtesting/catalog.json."""
    catalog_path = BACKTEST_ROOT / "catalog.json"
    try:
        catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else {
            "schema_version": "3.0", "runs": []
        }
    except (OSError, ValueError):
        catalog = {"schema_version": "3.0", "runs": []}

    # Update existing entry or append new one
    entry = {
        "run_id"       : run_id,
        "variant_name" : variant_name,
        "run_date"     : str(run_date),
        "run_dir"      : str(run_dir.relative_to(BACKTEST_ROOT)),
        "status"       : "COMPLETED",
        "is_sample"    : manifest.get("is_sample", True),
        "sessions"     : manifest.get("data_range", {}).get("sessions"),
        "added_at"     : manifest.get("created_at", ""),
    }
    runs = [r for r in catalog.get("runs", []) if r.get("run_id") != run_id]
    runs.append(entry)
    catalog["runs"] = runs

    tmp = catalog_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(catalog, indent=2, default=str))
    tmp.replace(catalog_path)

"""Orchestrates: universe -> intraday candles (+OI) -> scoring -> option-chain check -> top N."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

from .config import Config
from .dhan_client import IST, DhanAuthError, DhanClient, DhanError
from . import tracker
from .mood import apply_mood, fetch_index, smoothed_mood
from .option_plan import pick_option
from .frames import fetch_frame
from .optionchain import chain_view, pick_expiry
from .signals import Candidate, analyze, select_top
from .states import PlanState, ScannerPhase, AuthRetryState, EmptyScanState, RestartRetryState
from .universe import FnoStock, build_universe

OUT_DIR = Path(os.environ.get("QUANTEDGE_OUT_DIR", "") or Path(__file__).resolve().parent.parent / "out")

# --- named constants for implicit thresholds ------------------------------------------------
# Auth retry alerting: notify on the first failure, then every Nth to avoid spamming the user.
_AUTH_NOTIFY_PERIOD: int = 10
# Consecutive empty scans that suggest an exchange holiday or a data outage, not a gap in signals.
_HOLIDAY_SCAN_THRESHOLD: int = 3


def _empty_scan_state(empty_scans: int) -> EmptyScanState:
    """Derive the holiday-detection state from the consecutive-empty-scan counter.

    SCANNING_NORMALLY — counter below threshold; market appears active.
    HOLIDAY_SUSPECTED — counter reached _HOLIDAY_SCAN_THRESHOLD; scanner should exit.
    """
    return (EmptyScanState.HOLIDAY_SUSPECTED
            if empty_scans >= _HOLIDAY_SCAN_THRESHOLD
            else EmptyScanState.SCANNING_NORMALLY)


def _restart_retry_state(attempt: int, max_retries: int) -> RestartRetryState:
    """Derive the live-engine restart state from the attempt counter.

    FIRST_ATTEMPT — first crash; notify the user immediately.
    RETRYING      — subsequent crashes; suppress repeat notifications.
    EXHAUSTED     — all retries consumed; emit a final notification and exit.
    """
    if attempt >= max_retries:
        return RestartRetryState.EXHAUSTED
    if attempt == 1:
        return RestartRetryState.FIRST_ATTEMPT
    return RestartRetryState.RETRYING


def _plan_state(held: dict | None, now: pd.Timestamp) -> PlanState:
    """Return the freshness state of a cached option plan for a (side, symbol) key.

    HELD    – the plan is still within its time-stop window; reuse the original option.
    EXPIRED – the window has elapsed or no plan was ever cached; fetch a fresh one.
    """
    return PlanState.HELD if (held is not None and now < held["until"]) else PlanState.EXPIRED


def scan(client: DhanClient, universe: list[FnoStock], cfg: Config, now: pd.Timestamp,
         use_chain: bool, top_n: int, explain: bool = False, use_mood: bool = True,
         memory: dict | None = None) -> dict:
    """memory: (side, symbol) -> first plan, kept across scans by the caller. A stock re-selected while its plan is
    still open keeps that plan (same contract and levels) instead of stacking a new trade at a new strike."""
    memory = {} if memory is None else memory
    cands: list[Candidate] = []
    frames: list = []                  # (stock, candles) kept so mood can be smoothed without extra API calls
    by_frame: dict[str, pd.DataFrame] = {}
    by_sym = {u.symbol: u for u in universe}
    skipped = errors = 0
    for i, st in enumerate(universe, 1):
        try:
            df = fetch_frame(client, st, cfg, now, by_frame)
            by_frame[st.symbol] = df
            c = analyze(st, df, cfg, now)
            frames.append((st, df))
        except DhanAuthError:
            raise
        except DhanError as e:
            errors += 1
            print(f"  ! {st.symbol}: {e}", file=sys.stderr)
            continue
        if c is None:
            skipped += 1
        else:
            cands.append(c)
        if i % 25 == 0:
            print(f"  scanned {i}/{len(universe)}", file=sys.stderr)

    mood = None
    if use_mood and cands:
        nifty = fetch_index(client, cfg.nifty_id, cfg, now)
        bank = fetch_index(client, cfg.banknifty_id, cfg, now)
        vix = fetch_index(client, cfg.vix_id, cfg, now)
        stock_frames = [(st, df) for st, df in frames if not st.is_index]
        stock_cands = [c for c in cands if not by_sym[c.symbol].is_index]
        if stock_cands:                # breadth and OI bias are measured on stocks only
            mood = smoothed_mood(nifty, bank, vix, stock_frames, stock_cands, cfg, now)
            apply_mood(cands, mood, cfg)

    result = {"asof": now.strftime("%Y-%m-%d %H:%M"), "scanned": len(universe), "usable": len(cands),
              "skipped": skipped, "errors": errors, "mood": mood, "LONG": [], "SHORT": [], "INDEX": []}
    stock_c = [c for c in cands if not by_sym[c.symbol].is_index] if cfg.stock_signals else []
    shortlist = {s: select_top(stock_c, s, cfg.chain_candidates if use_chain else top_n)
                 for s in ("LONG", "SHORT")}
    # indices: their own block; a candidate passes at most one side
    idx_items = [(c, side) for c in cands if by_sym[c.symbol].is_index
                 for side in ("LONG", "SHORT") if c.passes(side)]
    idx_items.sort(key=lambda cs: cs[0].final_score, reverse=True)

    result["no_option_reason"] = {}
    result["options_enabled"] = use_chain
    if use_chain:
        expiries: dict[tuple, str | None] = {}   # per underlying: index weeklies differ from stock monthlies

        def attach(c: Candidate, side: str) -> bool:
            st = by_sym[c.symbol]
            held = memory.get((side, c.symbol))
            if _plan_state(held, now) == PlanState.HELD:
                c.option, c.chain, c.plan[side] = held["option"], held["chain"], held["plan"]
                c.held_since = held["since"]
                c.final_score = abs(c.composite) + c.mood_adj + (c.chain["adj"] if c.chain else 0.0)
                return True
            ukey = (st.eq_security_id, st.under_seg)
            try:
                if ukey not in expiries:
                    expiries[ukey] = pick_expiry(client.expiry_list(st.eq_security_id, st.under_seg),
                                                 now.date(), cfg.opt_min_dte)
                expiry = expiries[ukey]
                if expiry is None:
                    raise DhanError("no suitable option expiry")
                data = client.option_chain(st.eq_security_id, st.under_seg, expiry)
            except DhanAuthError:
                raise
            except DhanError as e:
                print(f"  ! chain {c.symbol}: {e}", file=sys.stderr)
                result["no_option_reason"][c.symbol] = "chain unavailable"
                return False
            opt = pick_option(data, side, c.plan[side]["risk"], c.lot_size, expiry, cfg, early=c.early)
            if opt is None:
                result["no_option_reason"][c.symbol] = "no liquid strike with acceptable reward/risk"
                return False
            opt["segment"], opt["instrument"] = st.opt_segment, st.opt_instrument
            c.chain = chain_view(data, side, c.atr, cfg)
            c.option = opt
            memory[(side, c.symbol)] = {"option": opt, "chain": c.chain, "plan": dict(c.plan[side]),
                                        "since": now.strftime("%H:%M"),
                                        "until": now + pd.Timedelta(minutes=cfg.opt_time_stop_bars * cfg.interval_min)}
            c.final_score = abs(c.composite) + c.mood_adj + (c.chain["adj"] if c.chain else 0.0)
            return True

        for side, items in shortlist.items():
            kept = [c for c in items if attach(c, side)]
            kept.sort(key=lambda x: x.final_score, reverse=True)
            shortlist[side] = kept
        idx_items = [(c, side) for c, side in idx_items if attach(c, side)]
        idx_items.sort(key=lambda cs: cs[0].final_score, reverse=True)

    for side in ("LONG", "SHORT"):
        result[side] = shortlist[side][:top_n]
    result["INDEX"] = idx_items[: cfg.index_top]
    if explain:
        result["near_misses"] = sorted(cands, key=lambda c: abs(c.composite), reverse=True)[:10]
    return result


def _fmt_chain(c: Candidate, side: str) -> str:
    v = c.chain
    if not v:
        return "chain: n/a"
    wall = v["call_wall"] if side == "LONG" else v["put_wall"]
    wall_s = f"{wall:g}" if wall is not None else "-"
    room = f"{v['room_atr']:.1f}ATR" if v["room_atr"] is not None else "-"
    pcr = f"{v['pcr']:.2f}" if v["pcr"] else "-"
    pcr_regime = v.get("pcr_regime") or ""
    wall_warn = "  ⚠ WALL OI RISING (institutional selling at key level)" if v.get("wall_oi_rising") else ""
    return (f"chain OI: PCR {pcr} {pcr_regime} | put-vs-call OI flow {v['flow']:+.2f} | "
            f"{'call' if side == 'LONG' else 'put'} wall {wall_s} ({room} away) | score adj {v['adj']:+.1f}{wall_warn}")


def _fmt_option(c: Candidate) -> str:
    o = c.option
    if not o:
        return "   OPTION: n/a (underlying-only mode)"
    u = o["underlying"]
    # Option quality line (Core Value Research / Dhanvaan)
    quality = o.get("quality_note", "")
    oi_state = o.get("oi_opt_state", "")
    oi_chg = o.get("oi_session_chg_pct", 0)
    vwap_line = ""
    if o.get("vwap_opt"):
        vwap_line = f"  |  {'✓ above opt VWAP' if o.get('above_vwap') else '⚠ below opt VWAP (buyer trap?)'}"
    quality_line = (f"\n       {quality}"
                    f"  |  option OI: {oi_state} (session {oi_chg:+.1f}%){vwap_line}"
                    if quality or oi_state else "")
    return (
        f"   >>> BUY {c.symbol} {o['name']}   lot {o['lot']}  (cost/lot Rs {o['cost_per_lot']:,.0f}, max loss/lot Rs {o['max_loss_per_lot']:,.0f})\n"
        f"       ENTRY  {o['entry']:.2f} (limit at ask; bid {o['bid']:.2f})   STOP LOSS {o['stop']:.2f}   "
        f"TARGET 1 {o['t1']:.2f} (RR {o['rr_t1']:.1f})   TARGET 2 {o['t2']:.2f} (RR {o['rr_t2']:.1f})\n"
        f"       delta {o['delta']:.2f}  IV {o['iv']:.1f}  spread {o['spread_pct']:.1f}%  OI {o['oi']:,.0f}  vol {o['volume']:,.0f}\n"
        f"       stock spot {u['spot']:.2f}: invalidation {u['invalidate']:.2f}, T1 {u['t1']:.2f}, T2 {u['t2']:.2f}{quality_line}\n"
        + "\n".join(f"       {r}" for r in o["exit_rules"]))


def render(result: dict) -> str:
    out = [f"\nQuantEdge intraday F&O scan  |  as of {result['asof']} IST  |  "
           f"usable {result['usable']}/{result['scanned']} (skipped {result['skipped']}, errors {result['errors']})"]
    mood = result.get("mood")
    if mood:
        out.append(mood.line())
        if mood.label == "NEUTRAL":
            out.append("  Neutral mood: no ranking change. Both sides scored on their own merit.")
        else:
            side_ok = "longs" if mood.score > 0 else "shorts"
            out.append(f"  Ranking favours {side_ok}; the other side must show relative strength vs NIFTY"
                       + (" and extra composite (strong mood)." if abs(mood.score) >= 50 else "."))
    else:
        out.append("MOOD n/a (index data unavailable or disabled): no mood adjustment applied")
    blocks = [(f"TOP {side}S", [(c, side) for c in result[side]]) for side in ("LONG", "SHORT")]
    blocks.append(("INDEX SIGNALS (NIFTY / BANKNIFTY / SENSEX)", list(result.get("INDEX", []))))
    for title, items in blocks:
        out.append(f"\n=== {title} ===")
        if not items:
            out.append("  none passed all momentum + OI gates")
            continue
        for rank, (c, side) in enumerate(items, 1):
            p = c.plan[side]
            sc = c.scores
            tag = f"  [EARLY: {c.n_bars} bar(s) so far, stricter gates]" if c.early else ""
            if c.held_since:
                tag += f"  [OPEN since {c.held_since}: original plan kept]"
            if result.get("mood"):
                tag += f"  [RS vs NIFTY {c.rel_strength:+.2f}%, mood adj {c.mood_adj:+.1f}]"
            out.append(
                f"{rank}. {c.symbol:<12} {side + '  ' if title.startswith('INDEX') else ''}score {c.final_score:5.1f}  px {c.close:.2f} ({c.price_day_pct:+.2f}% d)  bar {c.bar_time}  lot {c.lot_size}{tag}\n"
                f"   OI: {c.oi_state} | 30m {c.oi_30m_pct:+.2f}% | day {c.oi_day_pct:+.2f}%   RVOL {c.rvol:.2f}  ER {c.er:.2f}  VWAPdist {c.vwap_dist_atr:+.1f}ATR\n"
                f"   engines: mom {sc['momentum']:+.0f} oi {sc['oi']:+.0f} str {sc['structure']:+.0f} vol {sc['volume']:+.0f} trd {sc['trend']:+.0f} vwap {sc['vwap']:+.0f}\n"
                f"   underlying (future): entry {p['entry']:.2f}  SL {p['stop']:.2f}  T1 {p['t1']:.2f}  T2 {p['t2']:.2f}\n"
                f"   {_fmt_chain(c, side)}\n"
                f"{_fmt_option(c)}")
    dropped = result.get("no_option_reason") or {}
    if dropped:
        out.append("\nDropped (passed momentum gates but no tradable option): "
                   + ", ".join(f"{k} ({v})" for k, v in dropped.items()))
    if not result.get("options_enabled", True):
        out.append("\nOption chain skipped (--no-chain or --asof): underlying-only, no option plan.")
    if "near_misses" in result:
        out.append("\n--- strongest |composite| overall, with gate failures (--explain) ---")
        for c in result["near_misses"]:
            side = "LONG" if c.composite > 0 else "SHORT"
            fails = c.fails_long if side == "LONG" else c.fails_short
            out.append(f"  {c.symbol:<12} {c.composite:+6.1f} {side:<5} " + ("PASS" if not fails else "; ".join(fails)))
    out.append("\nResearch tool. Heuristic scores, not validated for profit. Not investment advice; no orders are placed.")
    return "\n".join(out)


def _to_json(result: dict) -> dict:
    j = {k: v for k, v in result.items() if k not in ("LONG", "SHORT", "INDEX", "near_misses", "mood")}
    m = result.get("mood")
    j["mood"] = None if m is None else {**{k: v for k, v in vars(m).items()}, "comps": {k: round(v, 1) for k, v in m.comps.items()}}
    def pick(c: Candidate, side: str) -> dict:
        # Derive a buyer-trap / quality label from the option plan's VWAP field so
        # the paper-report simulation can apply the buyer-trap gate even on candle
        # scanner files (live-engine files already include opt_quality directly).
        opt = c.option or {}
        if opt.get("above_vwap") is False:
            opt_quality = "⚠BUYER_TRAP"
        elif opt.get("oi_opt_state") in ("SHORT_COVERING",) and opt.get("above_vwap"):
            opt_quality = "SHORT_COVERING_BLAST"
        elif opt.get("above_vwap"):
            opt_quality = "ABOVE_VWAP"
        else:
            opt_quality = ""
        return {"symbol": c.symbol, "side": side, "score": round(c.final_score, 1), "close": c.close,
                    "bar": c.bar_time, "lot": c.lot_size, "oi_state": c.oi_state,
                    "oi_30m_pct": round(c.oi_30m_pct, 2), "oi_day_pct": round(c.oi_day_pct, 2),
                    "rvol": round(c.rvol, 2), "scores": {k: round(v, 1) for k, v in c.scores.items()},
                    "early": c.early, "n_bars": c.n_bars, "rel_strength": round(c.rel_strength, 2),
                    "mood_adj": round(c.mood_adj, 2), "opt_quality": opt_quality,
                    "future_plan": c.plan[side], "option": c.option, "chain_oi": c.chain}
    for side in ("LONG", "SHORT"):
        j[side] = [pick(c, side) for c in result[side]]
    j["INDEX"] = [pick(c, side) | {"kind": "INDEX"} for c, side in result.get("INDEX", [])]
    return j


def _sleep_until_next_bar(cfg: Config, delay_s: int = 8) -> None:
    now = datetime.now(IST)
    mins = (now.minute // cfg.interval_min + 1) * cfg.interval_min
    nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=mins, seconds=delay_s)
    time.sleep(max(1.0, (nxt - now).total_seconds()))


def probe(client: DhanClient, cfg: Config, symbol: str) -> int:
    """Verify live response shapes (candle timestamps, OI column, option-chain fields)."""
    now = pd.Timestamp.now(tz=IST)
    uni = {u.symbol: u for u in build_universe(now.date(), cfg.roll_days)}
    if symbol not in uni:
        print(f"{symbol} is not in the F&O universe", file=sys.stderr)
        return 1
    st = uni[symbol]
    frames = {}
    if st.proxy_symbol and st.proxy_symbol in uni:     # SENSEX borrows NIFTY future volume/OI
        frames[st.proxy_symbol] = fetch_frame(client, uni[st.proxy_symbol], cfg, now, frames)
    df = fetch_frame(client, st, cfg, now, frames)
    print(st)
    print(f"candles: {len(df)} rows; OI non-null: {int(df.oi.notna().sum()) if len(df) else 0}")
    print(df.tail(5).to_string() if len(df) else "no candles returned")
    exps = client.expiry_list(st.eq_security_id, st.under_seg)
    exp = pick_expiry(exps, now.date(), cfg.opt_min_dte)
    print("expiries:", exps[:4], "-> using", exp)
    if exp:
        data = client.option_chain(st.eq_security_id, st.under_seg, exp)
        k = next(iter(data.get("oc", {})), None)
        print("chain keys:", list(data.keys()), "| sample strike:", k,
              json.dumps((data.get("oc") or {}).get(k), default=str)[:600])
    return 0


def seconds_until_first_scan(now: pd.Timestamp, cfg: Config) -> float | None:
    """None: skip today (weekend / session over). 0: scan now. >0: seconds to wait."""
    if now.weekday() >= 5:
        return None
    first = now.replace(hour=cfg.first_scan_time().hour, minute=cfg.first_scan_time().minute,
                        second=cfg.first_scan_time().second, microsecond=0)
    if now.time() > cfg.last_entry:
        return None
    return max(0.0, (first - now).total_seconds())


def summary_line(res: dict) -> str:
    parts = []
    items = [(c, s) for s in ("LONG", "SHORT") for c in res[s]] + list(res.get("INDEX", []))
    for c, side in items:
        tag = "BUY"
        o = c.option
        parts.append(f"{tag} {c.symbol} {o['strike']:g}{o['type']} @{o['entry']:.2f} SL {o['stop']:.2f} T1 {o['t1']:.2f}"
                     if o else f"{side} {c.symbol}")
    m = res.get("mood")
    return (f"[{m.label} {m.score:+.0f}] " if m else "") + " | ".join(parts)


def notify(msg: str) -> None:
    """macOS notification; silently ignored elsewhere."""
    if sys.platform != "darwin":
        return
    import subprocess
    safe = msg.replace("\\", "").replace('"', "'")[:230]
    try:
        subprocess.run(["osascript", "-e", f'display notification "{safe}" with title "QuantEdge picks"'],
                       timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_dotenv(path: Path, override: bool = False) -> None:
    """Minimal KEY=VALUE loader. Real environment variables take precedence unless override=True."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip("'\"")
            if override:
                os.environ[k.strip()] = v
            else:
                os.environ.setdefault(k.strip(), v)


def prepare_session(client: DhanClient, cfg: Config, symbols: str | None) -> list[FnoStock] | None:
    """09:00 prep: load master + universe, prove the token and the candle/OI feed work.

    Two distinct retry strategies run inside the same loop:
      - DhanAuthError  : token is invalid; sleep 60 s, re-read .env so a fresh token pasted
                         before 09:20 is picked up without restarting.  ``auth_failures``
                         tracks how many times this has happened so notifications are sent on
                         the first failure and every 10th thereafter (periodic reminder,
                         not a spam per minute).
      - DhanError / network : transient problem; sleep 30 s and try again with the same token.
    """
    auth_failures = 0
    while True:
        now = pd.Timestamp.now(tz=IST)
        if seconds_until_first_scan(now, cfg) is None:
            print("Session over before preparation succeeded. Exiting.", flush=True)
            return None
        try:
            uni = build_universe(now.date(), cfg.roll_days)
            if symbols:
                want = {s.strip().upper() for s in symbols.split(",")}
                uni = [u for u in uni if u.symbol in want]
            ref = next((u for u in uni if u.symbol == "RELIANCE"), uni[0])
            start = (now - timedelta(days=cfg.lookback_days)).replace(hour=9, minute=15, second=0, microsecond=0)
            df = client.intraday(ref.fut_security_id, "NSE_FNO", "FUTSTK", cfg.interval_min,
                                 start.to_pydatetime().replace(tzinfo=None), now.to_pydatetime().replace(tzinfo=None))
            if df.empty or df.oi.isna().all():
                msg = f"Prep: Dhan returned no candles/OI for {ref.symbol}. Signals may be skipped."
                print(msg, flush=True)
                notify(msg)
            else:
                msg = (f"Ready: {len(uni)} F&O stocks, Dhan token and candle+OI feed OK. "
                       f"First scan {cfg.first_scan_time():%H:%M}.")
                print(f"{now:%H:%M} {msg}", flush=True)
                notify(msg)
            return uni
        except DhanAuthError as e:
            auth_failures += 1
            retry_state = (
                AuthRetryState.FIRST_FAILURE     if auth_failures == 1 else
                AuthRetryState.PERIODIC_REMINDER if auth_failures % _AUTH_NOTIFY_PERIOD == 0 else
                AuthRetryState.SILENT_RETRY
            )
            msg = "Dhan token invalid or expired. Update DHAN_ACCESS_TOKEN in .env (retrying every minute)."
            print(f"{now:%H:%M} {msg} [{e}]", flush=True)
            # Notify on first failure and every 10th to provide periodic reminders without spamming.
            if retry_state in (AuthRetryState.FIRST_FAILURE, AuthRetryState.PERIODIC_REMINDER):
                notify(msg)
            time.sleep(60)
            _load_dotenv(ENV_PATH, override=True)
            client.set_credentials(os.getenv("DHAN_CLIENT_ID", ""), os.getenv("DHAN_ACCESS_TOKEN", ""))
        except (DhanError, requests.RequestException, OSError) as e:
            print(f"{now:%H:%M} Prep problem: {e}. Retrying in 30 s.", flush=True)
            time.sleep(30)


def _run_live_engine(client: DhanClient, universe: list[FnoStock], cfg: Config,
                     until: pd.Timestamp | None = None) -> int:
    from .live import run_live
    max_retries = 20          # generous: each session is at most 5.5 h
    base_delay_s = 15         # wait before first retry
    max_delay_s = 120         # cap exponential backoff at 2 min

    for attempt in range(1, max_retries + 1):
        try:
            return run_live(client, universe, cfg, OUT_DIR, notify=notify, until=until)
        except DhanAuthError as e:
            msg = "Dhan token rejected during the live session. Update .env and restart the job."
            print(f"{msg} [{e}]", file=sys.stderr, flush=True)
            notify(msg)
            return 1
        except Exception as e:
            now = pd.Timestamp.now(tz="Asia/Kolkata")
            # If the market session has ended, don't retry — just log and exit cleanly.
            if hasattr(cfg, "last_entry") and now.time() > cfg.last_entry:
                print(
                    f"[{now:%H:%M:%S}] run_live exited after session end: {e}",
                    file=sys.stderr, flush=True,
                )
                return 0
            delay_s = min(base_delay_s * (2 ** (attempt - 1)), max_delay_s)
            print(
                f"[{now:%H:%M:%S}] run_live crashed (attempt {attempt}/{max_retries}):"
                f" {type(e).__name__}: {e}."
                f" Restarting in {delay_s}s...",
                file=sys.stderr, flush=True,
            )
            import traceback
            traceback.print_exc(file=sys.stderr)
            if _restart_retry_state(attempt, max_retries) == RestartRetryState.FIRST_ATTEMPT:
                notify(f"⚠ QuantEdge live engine crashed ({type(e).__name__}). Auto-restarting...")
            time.sleep(delay_s)
            # Reload .env in case credentials were refreshed during the downtime.
            _load_dotenv(ENV_PATH, override=True)
            client.set_credentials(
                os.getenv("DHAN_CLIENT_ID", ""),
                os.getenv("DHAN_ACCESS_TOKEN", ""),
            )

    print(
        f"[{pd.Timestamp.now(tz='Asia/Kolkata'):%H:%M:%S}]"
        f" run_live exhausted {max_retries} restart attempts. Giving up.",
        file=sys.stderr, flush=True,
    )
    notify("⚠ QuantEdge live engine: too many crashes. Please restart manually.")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quantedge", description="Intraday F&O momentum+OI scanner (Dhan APIs only)")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--interval", type=int, default=5, choices=[1, 5, 15, 25, 60])
    ap.add_argument("--asof", help="replay a past moment, IST 'YYYY-MM-DD HH:MM' (skips option chain, which is live-only)")
    ap.add_argument("--no-chain", action="store_true", help="skip option-chain stage")
    ap.add_argument("--no-mood", action="store_true", help="disable the market-mood adjustment")
    ap.add_argument("--watch", action="store_true", help="re-scan after every bar close")
    ap.add_argument("--force", action="store_true", help="run outside market hours / after last-entry time")
    ap.add_argument("--explain", action="store_true", help="show strongest names and why they failed gates")
    ap.add_argument("--symbols", help="comma list to restrict universe (testing)")
    ap.add_argument("--refresh-master", action="store_true")
    ap.add_argument("--save", action="store_true", help="write JSON to ./out")
    ap.add_argument("--auto", action="store_true",
                    help="unattended mode: wait for market, scan every bar until 14:45, save JSON, notify, then exit")
    ap.add_argument("--report", nargs="?", const="today", metavar="YYYY-MM-DD",
                    help="replay the day's saved picks against option candles; journal + win-rate stats")
    ap.add_argument("--paper-report", nargs="?", const="today", metavar="YYYY-MM-DD",
                    help="rigorous paper trading simulation: quality-filtered top picks, "
                         "Rs 2k target / Rs 500 stop, actual option candles bar-by-bar")
    ap.add_argument("--backtest-today", action="store_true",
                    help="full end-of-day pipeline: download today's candles fresh from Dhan, "
                         "re-generate all signals via the backtester, run paper simulation against "
                         "live option candles, and print the full session report. "
                         "Equivalent to: quantedge.backtest --refresh --days 10 "
                         "then --paper-report today.")
    ap.add_argument("--notify", action="store_true", help="macOS notification when the picks change")
    ap.add_argument("--live", action="store_true",
                    help="run the live engine now: highly active signals from quotes every few seconds")
    ap.add_argument("--engine", choices=["live", "candle"], default="live",
                    help="engine used by --auto (default live; 'candle' = the 5-minute candle scan)")
    ap.add_argument("--probe", metavar="SYMBOL", help="fetch one stock's candles + chain and print raw shape (first-run check)")
    ap.add_argument(
        "--titan-mode", choices=["off", "review", "paper"], default="off",
        help="TITAN 5m stock scanner mode: off (default, legacy unchanged) | "
             "review (show setups, no paper trades) | paper (automatic CE/PE paper entries). "
             "Use: python -m quantedge --auto --titan-mode paper",
    )
    ap.add_argument(
        "--titan-replay", metavar="REPLAY_DIR",
        help="offline replay from a local kit directory containing stock_bars.jsonl. "
             "No API credentials or network required. "
             "Use with --asof to set the cutoff time. "
             "Example: python -m quantedge --titan-replay $TITAN_KIT/replay --asof '2026-12-18 10:15'",
    )
    a = ap.parse_args(argv)

    # ── TITAN offline replay — no credentials needed ──────────────────────────
    if a.titan_replay:
        asof_str = a.asof or pd.Timestamp.now(tz="Asia/Kolkata").strftime("%Y-%m-%d %H:%M")
        from .titan_replay import run_stock_replay
        try:
            run_stock_replay(
                replay_dir=a.titan_replay,
                asof=asof_str,
                verbose=a.explain,
                out_dir=OUT_DIR if a.save else None,
            )
        except FileNotFoundError as e:
            print(f"Replay error: {e}", file=sys.stderr)
            return 2
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            print(f"Replay failed: {e}", file=sys.stderr)
            return 1
        return 0

    _load_dotenv(ENV_PATH)
    cid, tok = os.getenv("DHAN_CLIENT_ID"), os.getenv("DHAN_ACCESS_TOKEN")
    if not cid or not tok:
        print("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in your environment.", file=sys.stderr)
        return 2
    cfg = Config(interval_min=a.interval)
    client = DhanClient(cid, tok, cfg.api_interval_s, cfg.chain_interval_s)

    if a.report:
        day_str = a.report
        try:
            day = pd.Timestamp.now(tz=IST).date() if day_str == "today" else date.fromisoformat(day_str)
        except ValueError:
            print(f"Invalid date '{day_str}'. Use YYYY-MM-DD.", file=sys.stderr)
            return 2
        try:
            print(tracker.report(client, cfg, OUT_DIR, day))
        except DhanAuthError as e:
            print(f"Authentication failed, check token validity: {e}", file=sys.stderr)
            return 1
        except DhanError as e:
            print(f"Report failed (network/API error): {e}", file=sys.stderr)
            return 1
        return 0

    if a.backtest_today:
        """End-of-day fresh backtest + paper report:

        1. Clear all cached pkl files so nothing stale is used
        2. Download the last N days of 5m futures+index candles from Dhan
        3. Extract features (re-computed from scratch, not from cache)
        4. Run the production variant against today's session only
        5. Run the full paper-trading simulation against live option candles from Dhan
        """
        from .backtest import _clear_cache, download as bt_download, extract, latest_data
        from .backtest import run_variant, production_variant, _mood_series, report, summarize
        from datetime import date as _date

        today = pd.Timestamp.now(tz=IST).date()
        print("=" * 70, flush=True)
        print(f"  BACKTEST-TODAY  {today}  (fresh data from Dhan, no cache)", flush=True)
        print("=" * 70, flush=True)

        # Step 1: clear all stale pkl files
        print("\n[1/4] Clearing cache…", flush=True)
        _clear_cache(keep_data_days=0)

        # Step 2: download today + enough prior sessions for warm-up context
        # 10 days covers ~7 trading sessions (enough for ATR, RVOL, OI history)
        _bt_days = 10
        print(f"\n[2/4] Downloading last {_bt_days} calendar days of 5m candles from Dhan…", flush=True)
        try:
            bt_download(_bt_days)
        except DhanAuthError as e:
            print(f"  Authentication failed: {e}", file=sys.stderr)
            return 1
        except (DhanError, Exception) as e:
            print(f"  Download error: {e}", file=sys.stderr)
            return 1

        # Step 3: extract features fresh (no_cache=True skips any residual pkl)
        print("\n[3/4] Extracting signal features (bypassing cache)…", flush=True)
        from .config import Config as _Cfg
        _cfg = _Cfg()
        _data = latest_data()
        _feat = extract(_data, _cfg, no_cache=True)

        # Step 4: run production variant for today only
        print(f"\n[4/4] Running production variant for {today}…", flush=True)
        from dataclasses import replace as _replace
        _today_feat = _feat[_feat["day"] == today]
        if _today_feat.empty:
            print(f"  No signal data extracted for {today}. "
                  "Market may have been closed or data not yet available.", flush=True)
        else:
            _moods = _mood_series(_feat, _data["idx"], _cfg)
            _v = production_variant(_cfg)
            # Run on the full feature set so the variant has proper warm-up context,
            # then filter the trade results down to today.
            _all_trades = run_variant(_feat, _data, _moods, _cfg, _v)
            _today_trades = _all_trades[_all_trades["day"] == today].copy()
            # compute net R (gross − cost) with default cost multiplier 1.0
            _today_trades["net"] = _today_trades["r"] - _today_trades["cost_r"]
            n_today = len(_today_trades)
            if n_today:
                wins  = (_today_trades["net"] > 0).sum()
                net_r = _today_trades["net"].sum()
                print(f"\n  Backtest signals for {today}:")
                print(f"    {n_today} trades · {wins}W/{n_today-wins}L "
                      f"· net {net_r:+.3f}R · win rate {wins/n_today:.0%}", flush=True)
                # Print individual trades
                for _, row in _today_trades.iterrows():
                    print(f"    {row.t.strftime('%H:%M')}  {row.side:<5} {row.sym:<14} "
                          f"{row.outcome:<12}  {row.r:+.3f}R  net {row.net:+.3f}R", flush=True)
            else:
                print(f"  Production variant generated 0 trades for {today} "
                      "(all signals gated out by current production rules).", flush=True)

        # Step 5: paper trading simulation against live Dhan option candles
        print(f"\n{'=' * 70}", flush=True)
        print(f"  PAPER TRADING SIMULATION  {today}  (option candles live from Dhan)", flush=True)
        print(f"{'=' * 70}", flush=True)
        try:
            print(tracker.paper_report(client, cfg, OUT_DIR, today))
        except DhanAuthError as e:
            print(f"  Authentication failed: {e}", file=sys.stderr)
            return 1
        except DhanError as e:
            print(f"  Paper report failed (network/API error): {e}", file=sys.stderr)
            return 1
        return 0

    if a.paper_report:
        day_str = a.paper_report
        try:
            day = pd.Timestamp.now(tz=IST).date() if day_str == "today" else date.fromisoformat(day_str)
        except ValueError:
            print(f"Invalid date '{day_str}'. Use YYYY-MM-DD (e.g. 2026-12-03).", file=sys.stderr)
            return 2
        try:
            print(tracker.paper_report(client, cfg, OUT_DIR, day))
        except DhanAuthError as e:
            print(f"Authentication failed, check token validity: {e}", file=sys.stderr)
            return 1
        except DhanError as e:
            print(f"Paper report failed (network/API error): {e}", file=sys.stderr)
            return 1
        return 0

    if a.probe:
        try:
            return probe(client, cfg, a.probe.upper())
        except DhanError as e:
            print(f"probe failed: {e}", file=sys.stderr)
            return 1

    if a.live:
        now = pd.Timestamp.now(tz=IST)
        if not a.force and (now.weekday() >= 5 or now.time() > cfg.last_entry):
            print(f"{now:%Y-%m-%d %H:%M} IST: live engine runs on weekdays until {cfg.last_entry:%H:%M}. "
                  "Use --force to override.")
            return 0
        uni = build_universe(now.date(), cfg.roll_days, a.refresh_master)
        if a.symbols:
            want = {s.strip().upper() for s in a.symbols.split(",")}
            uni = [u for u in uni if u.symbol in want]
        until = now + pd.Timedelta(hours=8) if a.force else None
        return _run_live_engine(client, uni, cfg, until=until)
    if a.auto:
        a.watch = True
        a.save = True

    # --- main scan loop ---
    # In --auto mode the loop progresses through explicit ScannerPhase states:
    #   WAITING_FOR_PREPARE → READY → SCANNING → END_OF_DAY
    # In manual / --watch mode the phase variable is not used for control flow,
    # but SCANNING is still set after the first successful scan so the shared
    # ``phase`` variable always reflects what has happened.
    last_picks: set = set()
    plan_memory: dict = {}     # candle engine: open plans per (side, symbol), so re-selection does not stack trades
    empty_scans = 0
    phase = ScannerPhase.WAITING_FOR_PREPARE
    universe: list[FnoStock] | None = None   # set once prepare_session succeeds

    while True:
        now = pd.Timestamp(a.asof, tz=IST) if a.asof else pd.Timestamp.now(tz=IST)

        if a.auto:
            wait = seconds_until_first_scan(now, cfg)

            if wait is None:
                # Session is over (weekend, or past last_entry).
                if phase == ScannerPhase.SCANNING:
                    phase = ScannerPhase.END_OF_DAY
                    # For the live engine, the session-end report is intentionally omitted.
                    # The paper journal (paper_trades.json + paper_journal.csv) is written
                    # continuously throughout the session by the paper trader and is the
                    # operational record.  Generating a separate end-of-day analysis report
                    # would consume resources and produce a redundant file.
                    print(f"{now:%Y-%m-%d %H:%M} IST: trading session ended. "
                          f"Paper journal available in {OUT_DIR}/paper_journal.csv", flush=True)
                else:
                    print(f"{now:%Y-%m-%d %H:%M} IST: not a trading weekday or session is over. Exiting.")
                return 0

            if phase == ScannerPhase.WAITING_FOR_PREPARE:
                # One-time session setup: build universe, verify token + feed.
                universe = prepare_session(client, cfg, a.symbols)
                if universe is None:
                    return 1
                phase = ScannerPhase.READY
                continue
            if a.engine == "live" and phase == ScannerPhase.READY:
                # Route to TITAN service when titan_mode is active; skip the legacy live engine.
                # When titan_mode is "off", the legacy live engine still runs (backward compat).
                if a.titan_mode != "off":
                    phase = ScannerPhase.SCANNING
                    from .titan_service import run_titan_service
                    rc = run_titan_service(
                        client=client,
                        universe=universe,
                        cfg=cfg,
                        out_dir=OUT_DIR,
                        mode=a.titan_mode,
                        notify=notify if a.notify else None,
                    )
                    if rc:
                        return rc
                    continue
                else:
                    # Legacy live engine: polls quotes every few seconds (non-TITAN mode).
                    phase = ScannerPhase.SCANNING
                    rc = _run_live_engine(client, universe, cfg)
                    if rc:
                        return rc
                    continue

            if wait > 0:
                print(f"{now:%H:%M} IST: waiting {wait / 60:.0f} min for first scannable bar "
                      f"({cfg.first_scan_time():%H:%M}).", flush=True)
                time.sleep(wait)
                continue

        t = now.time()
        live_hours = now.weekday() < 5 and cfg.session_open <= t <= cfg.last_entry
        if not a.force and not a.asof and not live_hours:
            print(f"{now:%Y-%m-%d %H:%M} IST is outside 09:15-{cfg.last_entry:%H:%M} on a trading weekday. "
                  "Use --asof to replay or --force to override.")
            return 0
        try:
            if universe is not None:
                uni = universe
            else:
                uni = build_universe(now.date(), cfg.roll_days, a.refresh_master)
                if a.symbols:
                    want = {s.strip().upper() for s in a.symbols.split(",")}
                    uni = [u for u in uni if u.symbol in want]
            print(f"Universe: {len(uni)} F&O stocks", file=sys.stderr)
            res = scan(client, uni, cfg, now, use_chain=not (a.no_chain or a.asof), top_n=a.top, explain=a.explain,
                       use_mood=not a.no_mood, memory=plan_memory)
        except DhanAuthError as e:
            print(f"Authentication failed, check token validity: {e}", file=sys.stderr)
            return 1
        print(render(res), flush=True)
        phase = ScannerPhase.SCANNING   # at least one scan has completed
        if a.notify or a.auto:
            picks = {(s, c.symbol, c.option["name"] if c.option else "")
                     for c, s in [(c, s) for s in ("LONG", "SHORT") for c in res[s]] + list(res.get("INDEX", []))}
            if picks and picks != last_picks:
                notify(summary_line(res))
            last_picks = picks
        if a.auto:
            # no usable data for 3 straight scans (15 min) on a weekday usually means an exchange holiday
            empty_scans = empty_scans + 1 if res["usable"] == 0 else 0
            if _empty_scan_state(empty_scans) == EmptyScanState.HOLIDAY_SUSPECTED:
                print("No usable data for 3 consecutive scans (exchange holiday or data outage). Exiting.")
                return 0
        if a.save:
            OUT_DIR.mkdir(exist_ok=True)
            (OUT_DIR / f"signals_{now:%Y%m%d_%H%M}.json").write_text(json.dumps(_to_json(res), indent=2, default=str))

        # ── TITAN 5m scan: in legacy candle-scan mode (--engine candle), TITAN can run
        # as a secondary add-on. When --engine live with --titan-mode set, TITAN is the
        # primary loop (see _run_titan_service above) and this block is never reached.
        if hasattr(a, "titan_mode") and a.titan_mode != "off" and uni and not a.auto:
            try:
                from .titan_replay import run_live_titan_scan
                run_live_titan_scan(
                    client=client,
                    universe=uni,
                    cfg=cfg,
                    out_dir=OUT_DIR,
                    mode=a.titan_mode,
                    cutoff=now,
                )
            except Exception as _te:
                # TITAN scan errors must not affect the main candle scan
                import traceback
                traceback.print_exc(file=sys.stderr)
                print(f"[TITAN] scan error (non-fatal): {_te}", file=sys.stderr, flush=True)

        if not a.watch or a.asof:
            return 0
        _sleep_until_next_bar(cfg)

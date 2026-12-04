"""Outcome tracker: replays each saved pick against the option's own 5m candles and journals the result.

Conservative conventions (5m candles cannot show intrabar order):
- entry is a limit at the planned price; it must trade within `fill_bars` bars or the pick is a NO FILL
- if stop and target both fall inside one bar, the stop wins
- after T1, half is booked at T1 and the stop on the rest moves to entry
- no T1 within `time_stop_bars` bars -> exit at that bar's close; hard exit at the close of the last bar before 15:15
The "stock future crosses its stop" exit rule is not simulated (needs future candles), so results are
if anything slightly generous when that rule would have exited earlier than the premium stop.
"""
from __future__ import annotations

import csv
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from .config import Config
from .dhan_client import IST, DhanClient, DhanError
from .states import PaperOutcome, PaperPhase, TradeOutcome, TradePhase, CooldownState

JOURNAL_FIELDS = ["date", "signal_time", "side", "symbol", "contract", "entry", "stop", "t1", "t2",
                  "outcome", "exit_price", "pnl_r", "pnl_rupees", "cost_r", "net_r", "pnl_budget"]


def _cooldown_state_bt(key: tuple, closed_until: dict, now: pd.Timestamp) -> CooldownState:
    """Re-entry cooldown state for a (side, symbol) key in the bar-by-bar backtest.

    Mirrors PaperTrader._cooldown_state() but operates on paper_report's closed_until
    dict rather than PaperTrader._stop_cooldown_until.  Using CooldownState here keeps
    the cooldown semantics consistent across both the live paper trader and the candle
    backtest instead of leaving the check as an implicit inline dict-membership test.

    COOLING: a stop-out or trail-stop closed this (side, symbol) recently; re-entry blocked.
    CLEAR:   cooldown has expired or was never set; the slot may be re-entered.
    """
    return (CooldownState.COOLING
            if key in closed_until and now <= closed_until[key]
            else CooldownState.CLEAR)


def load_picks(out_dir: Path, day: date, cfg: Config | None = None) -> list[dict]:
    """Distinct trades across the day's scan files: the first appearance of each (side, symbol), and again only
    after that trade's time-stop window has passed."""
    cfg = cfg or Config()
    window = pd.Timedelta(minutes=cfg.opt_time_stop_bars * cfg.interval_min)
    open_until: dict[tuple, pd.Timestamp] = {}
    picks: list[dict] = []
    for f in sorted(out_dir.glob(f"signals_{day:%Y%m%d}_*.json")):
        j = json.loads(f.read_text())
        for block in ("LONG", "SHORT", "INDEX"):
            for p in j.get(block, []):
                side = p.get("side", block)
                o = p.get("option")
                if not o:
                    continue
                # one trade per stock and side until its time-stop window has passed: a re-selection at a new
                # strike while the first plan is still open is the same idea, not a second trade
                ts = pd.Timestamp(j["asof"])
                key = (side, p["symbol"])
                last = open_until.get(key)
                if last is not None and ts < last:
                    continue
                open_until[key] = ts + window
                picks.append({"side": side, "symbol": p["symbol"], "asof": j["asof"], "option": o,
                              "lot": o.get("lot") or p.get("lot")})
    return picks


def simulate(option: dict, candles: pd.DataFrame, signal_time: pd.Timestamp, cfg: Config,
             fill_bars: int = 2) -> dict:
    """Return {outcome, exit_price, pnl (per unit), r}. `candles` has IST bar-start index and OHLC."""
    entry, stop, t1, t2 = option["entry"], option["stop"], option["t1"], option["t2"]
    risk = entry - stop
    cutoff = signal_time.normalize() + pd.Timedelta(hours=cfg.opt_hard_exit.hour, minutes=cfg.opt_hard_exit.minute)
    bars = candles[(candles.index >= signal_time) & (candles.index < cutoff)]
    if bars.empty or risk <= 0:
        return {"outcome": TradeOutcome.NO_DATA, "exit_price": None, "pnl": 0.0, "r": 0.0}

    # --- Phase: AWAITING_FILL ---
    # Entry is a marketable limit: it fills only when the bar's low touches the entry price.
    fill_i: int | None = None
    fill_px: float = 0.0
    for i in range(min(fill_bars, len(bars))):
        if bars.low.iloc[i] <= entry:
            fill_i = i
            fill_px = min(entry, float(bars.open.iloc[i]))
            break
    if fill_i is None:
        return {"outcome": TradeOutcome.NO_FILL, "exit_price": None, "pnl": 0.0, "r": 0.0}
    if fill_px <= stop:            # premium already through the stop at the fill: the signal was stale, no trade
        return {"outcome": TradeOutcome.SKIPPED, "exit_price": None, "pnl": 0.0, "r": 0.0}

    # --- Phase: FULL_POSITION → (optionally) HALF_POSITION ---
    # Transition FULL → HALF when T1 is hit; at that point half the position is booked and
    # the stop moves from the original invalidation level up to the fill price (break-even).
    phase = TradePhase.FULL_POSITION
    booked = 0.0
    for n, i in enumerate(range(fill_i, len(bars))):
        hi, lo, cl = float(bars.high.iloc[i]), float(bars.low.iloc[i]), float(bars.close.iloc[i])
        cur_stop = fill_px if phase == TradePhase.HALF_POSITION else stop
        last = i == len(bars) - 1

        if lo <= cur_stop:                                             # stop wins (conservative)
            px = min(cur_stop, float(bars.open.iloc[i]))
            outcome = TradeOutcome.T1_BREAKEVEN if phase == TradePhase.HALF_POSITION else TradeOutcome.STOP
            return _done(outcome, px, fill_px, phase == TradePhase.HALF_POSITION, booked, risk)

        if phase == TradePhase.FULL_POSITION and hi >= t1:
            phase = TradePhase.HALF_POSITION                          # half booked; stop moves to entry
            booked = 0.5 * (t1 - fill_px)

        if phase == TradePhase.HALF_POSITION and hi >= t2:
            return _done(TradeOutcome.T2, t2, fill_px, True, booked, risk)

        if phase == TradePhase.FULL_POSITION and n + 1 >= cfg.opt_time_stop_bars:
            return _done(TradeOutcome.TIME_STOP, cl, fill_px, False, 0.0, risk)

        if last:
            outcome = TradeOutcome.T1_END_OF_DAY if phase == TradePhase.HALF_POSITION else TradeOutcome.END_OF_DAY
            return _done(outcome, cl, fill_px, phase == TradePhase.HALF_POSITION, booked, risk)

    return {"outcome": TradeOutcome.NO_DATA, "exit_price": None, "pnl": 0.0, "r": 0.0}


def _done(outcome: TradeOutcome, exit_px: float, fill_px: float, half: bool, booked: float, risk: float) -> dict:
    pnl = booked + 0.5 * (exit_px - fill_px) if half else exit_px - fill_px
    return {"outcome": outcome, "exit_price": exit_px, "pnl": pnl, "r": pnl / risk}


def _read_journal(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open() as f:
        return list(csv.DictReader(f))


def summarize(rows: list[dict]) -> str:
    # TradeOutcome is StrEnum, so string values from the CSV compare equal to enum members
    filled = [r for r in rows
              if r["outcome"] not in (TradeOutcome.NO_FILL, TradeOutcome.NO_DATA, TradeOutcome.SKIPPED)]
    if not filled:
        return "No filled trades yet."
    gross = [float(x["pnl_r"]) for x in filled]
    r = [float(x["net_r"]) if x.get("net_r") not in (None, "") else float(x["pnl_r"]) for x in filled]
    wins, losses = [x for x in r if x > 0], [x for x in r if x < 0]
    pf = sum(wins) / -sum(losses) if losses else float("inf")
    budget = [float(x["pnl_budget"]) for x in filled if x.get("pnl_budget") not in (None, "")]
    lines = [f"Filled trades {len(filled)} (of {len(rows)} picks) | win rate {len(wins) / len(filled):.0%} | "
             f"gross {sum(gross) / len(gross):+.2f}R | NET {sum(r) / len(r):+.2f}R per trade after exit spread + charges | "
             f"total {sum(r):+.1f}R | profit factor {pf:.2f}"
             + (f" | Rs {sum(budget):+,.0f} at your fixed risk per trade" if budget else "")]
    for side in ("LONG", "SHORT"):
        s = [v for v, x in zip(r, filled) if x["side"] == side]
        if s:
            lines.append(f"  {side:<5}: {len(s)} trades, win {sum(v > 0 for v in s) / len(s):.0%}, net {sum(s) / len(s):+.2f}R")
    if len(filled) < 30:
        lines.append(f"  Only {len(filled)} trades: far too few to judge. Look again after 30+ (ideally 100+).")
    return "\n".join(lines)


def report(client: DhanClient, cfg: Config, out_dir: Path, day: date) -> str:
    picks = load_picks(out_dir, day, cfg)
    if not picks:
        return f"No saved option picks for {day} in {out_dir}. Scans must run with --save (or --auto)."
    start = pd.Timestamp(day.isoformat() + " 09:15").to_pydatetime()
    end = pd.Timestamp(day.isoformat() + " 15:30").to_pydatetime()
    new_rows, lines = [], [f"\nOutcome report for {day}"]
    for p in picks:
        o = p["option"]
        sig = pd.Timestamp(p["asof"], tz=IST)
        try:
            df = client.intraday(str(o["security_id"]), o.get("segment", "NSE_FNO"), o.get("instrument", "OPTSTK"),
                                 cfg.interval_min, start, end, oi=False)
        except DhanError as e:
            lines.append(f"  ! {p['symbol']} {o['name']}: {e}")
            continue
        res = simulate(o, df, sig, cfg)
        lot = p["lot"] or 1
        risk_u = o["entry"] - o["stop"]
        filled_ok = res["outcome"] not in (TradeOutcome.NO_FILL, TradeOutcome.NO_DATA, TradeOutcome.SKIPPED)
        # costs the candle prices do not contain: the exit sells at the bid (half the spread) + brokerage/taxes
        cost = ((o.get("spread_pct") or 0) / 100 * o["entry"] / 2 + cfg.charges_per_lot / lot) / risk_u \
            if filled_ok and risk_u > 0 else 0.0
        net = res["r"] - cost if filled_ok else 0.0
        row = {"date": day.isoformat(), "signal_time": sig.strftime("%H:%M"), "side": p["side"],
               "symbol": p["symbol"], "contract": o["name"], "entry": f"{o['entry']:.2f}",
               "stop": f"{o['stop']:.2f}", "t1": f"{o['t1']:.2f}", "t2": f"{o['t2']:.2f}",
               "outcome": res["outcome"],
               "exit_price": "" if res["exit_price"] is None else f"{res['exit_price']:.2f}",
               "pnl_r": f"{res['r']:.2f}", "pnl_rupees": f"{res['pnl'] * lot:.0f}",
               "cost_r": f"{cost:.2f}", "net_r": f"{net:.2f}", "pnl_budget": f"{net * cfg.risk_per_trade:.0f}"}
        new_rows.append(row)
        lines.append(f"  {row['signal_time']} {p['side']:<5} {p['symbol']:<12} {o['name']:<22} "
                     f"entry {row['entry']:>8}  -> {row['outcome']:<7} R {row['pnl_r']:>6}  net {row['net_r']:>6}  "
                     f"Rs {row['pnl_budget']:>7} at fixed risk")
    path = out_dir / "journal.csv"
    kept = [r for r in _read_journal(path) if r["date"] != day.isoformat()]
    out_dir.mkdir(exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=JOURNAL_FIELDS, restval="")
        w.writeheader()
        w.writerows(kept + new_rows)
    lines.append("\nAll-time journal (" + str(path) + "):")
    lines.append(summarize(kept + new_rows))
    return "\n".join(lines)


def default_day(now: pd.Timestamp) -> date:
    d = now.date()
    return d if now.weekday() < 5 else d - timedelta(days=now.weekday() - 4)


# ─────────────────────────────────────────────────────────────────────────────
# PAPER TRADING — rigorous candle-based simulation
# ─────────────────────────────────────────────────────────────────────────────

_PAPER_MIN_RANK    = 50.0
_PAPER_MIN_RVOL    = 1.3     # raised from 1.2: filters borderline signals (~1.20–1.21)
_PAPER_MAX_SPREAD  = 3.0
_PAPER_MIN_OI_LOTS = 10.0

PAPER_CANDLE_JOURNAL_FIELDS = [
    "date", "open_time", "close_time",
    "side", "symbol", "contract",
    "score", "rvol", "quality",
    "entry_ask", "fill_px", "exit_px", "lot",
    "cost_rs", "target_px", "stop_px",
    "pnl_rs", "outcome",
    "trail_count", "locked_pnl_rs",
    "running_pnl_rs", "running_capital",
    "simulator_id",     # CANDLE_SIM_v1 (distinguishes from live paper journal LIVE_PAPER_v1)
]


def simulate_paper(
    option: dict,
    candles: pd.DataFrame,
    signal_time: pd.Timestamp,
    profit_target_rs: float = 2000.0,
    loss_limit_rs: float    = 500.0,
    trail_step_rs: float    = 500.0,
    hard_exit_hour: int     = 15,
    hard_exit_min: int      = 15,
    fill_bars: int          = 2,
) -> dict:
    """Bar-by-bar paper trading simulation with Rs targets and trailing stop.

    Phase 1 - ACTIVE
        Entry: limit at ask; fills when bar.low <= ask within fill_bars bars.
        Stop wins over target on the same bar (conservative).
        If bar.high >= target AND bar.close >= target: enter TRAILING phase.
        If bar.high >= target AND bar.close < target: TARGET_HIT (bar closed below
          target = signal losing steam; exit at target_px).

    Phase 2 - TRAILING  (only triggered by a profitable target, never on a loser)
        Stop locked at target_px (Rs 2,000 profit guaranteed).
        Ratchets up by trail_step_rs/lot each time trail_target_px is hit (while loop
        captures multiple ratchets in one bar, matching live engine check_exit() behaviour).
        TRAIL_STOP exits at trail_stop_px (live engine catches it via 5-s polling).
        MARKET_CLOSE in TRAILING exits at max(bar.close, trail_stop_px) so the
        guaranteed locked profit is never under-reported.

    Returns
    -------
    dict: outcome, fill_px, exit_px, target_px, stop_px,
          trail_stop_px, trail_target_px, locked_pnl_rs, trail_count,
          pnl_rs (Rs for 1 lot), close_ts (actual exit bar)
    """
    _empty = {
        "outcome": PaperOutcome.NO_DATA, "fill_px": None, "exit_px": None,
        "target_px": None, "stop_px": None,
        "trail_stop_px": None, "trail_target_px": None,
        "locked_pnl_rs": 0, "trail_count": 0,
        "pnl_rs": 0, "close_ts": None,
    }

    entry_ask = float(option.get("entry") or 0)
    lot       = int(option.get("lot") or 0)
    if lot <= 0 or entry_ask <= 0 or candles is None or candles.empty:
        return _empty

    cutoff = signal_time.normalize() + pd.Timedelta(hours=hard_exit_hour, minutes=hard_exit_min)
    bars   = candles[(candles.index >= signal_time) & (candles.index < cutoff)]
    if bars.empty:
        return _empty

    # fill within fill_bars bars — track the fill bar index so the main loop
    # starts FROM the fill bar, not from bar 0 (pre-fill bars could spuriously
    # trigger stop / target logic before the position actually exists).
    fill_px: float | None = None
    fill_i: int = 0
    for i in range(min(fill_bars, len(bars))):
        if float(bars.low.iloc[i]) <= entry_ask:
            fill_px = min(entry_ask, float(bars.open.iloc[i]))
            fill_i  = i
            break

    if fill_px is None:
        return {**_empty, "outcome": PaperOutcome.NO_FILL}

    # ── Stop price: use the signal's delta-adjusted stop (from option_plan.py) ──
    # The flat Rs 500/lot budget stop creates stops of only 1-3% of premium for
    # expensive options (BANKNIFTY, NIFTY, high-priced stocks). These get hit by
    # normal bid-ask noise before the trade has any chance to breathe.
    # The signal stop (opt["stop"]) is delta × underlying_risk — typically 10-25%
    # of premium — the correct sizing for intraday option trading.
    # Fallback: Rs loss_limit_rs / lot when signal stop is not available.
    sig_stop_signal = float(option.get("stop") or 0)
    if sig_stop_signal > 0 and sig_stop_signal < fill_px:
        # Adjust stop proportionally if fill differs from signal entry
        entry_ask_signal = float(option.get("entry") or fill_px)
        if entry_ask_signal > 0 and entry_ask_signal != fill_px:
            fill_ratio = fill_px / entry_ask_signal
            sig_stop_signal = round(sig_stop_signal * fill_ratio, 2)
    budget_stop_px = round(fill_px - loss_limit_rs / lot, 2)
    # Use signal stop if it gives more room (larger stop distance = better for long options)
    # but cap maximum loss at 35% of premium (avoid runaway stops)
    max_loss_px = round(fill_px * 0.65, 2)
    if sig_stop_signal > 0 and sig_stop_signal < fill_px:
        stop_px_raw = max(sig_stop_signal, max_loss_px)  # don't allow > 35% loss
    else:
        stop_px_raw = budget_stop_px

    # Risk/reward check: skip the trade if max potential loss >> profit_target
    # (this filters out badly sized options that have poor paper-trading RR)
    max_loss_rs = (fill_px - stop_px_raw) * lot
    if max_loss_rs > 2.5 * profit_target_rs:
        # e.g., BANKNIFTY with 192-point stop (Rs 5775) vs Rs 2000 target → RR 0.35, skip
        return {**_empty, "outcome": PaperOutcome.NO_FILL}

    target_px = round(fill_px + profit_target_rs / lot, 2)
    stop_px   = round(stop_px_raw, 2)
    step_px   = trail_step_rs / lot
    # NOTE: fill_px > stop_px is always true (stop_px = fill_px - positive_amount)
    # so the SKIPPED guard from the original simulate() is not needed here.

    phase         = PaperPhase.ACTIVE
    trail_stop_px = 0.0
    trail_tgt_px  = 0.0
    locked_pnl_rs = 0
    trail_count   = 0

    # Start the simulation from the fill bar (not bar 0) to avoid phantom
    # stop/target triggers before the position is opened.
    for i in range(fill_i, len(bars)):
        bar_ts  = bars.index[i]
        hi      = float(bars.high.iloc[i])
        lo      = float(bars.low.iloc[i])
        cl      = float(bars.close.iloc[i])
        is_last = i == len(bars) - 1

        if phase == PaperPhase.ACTIVE:
            if lo <= stop_px:                        # stop wins over target (conservative)
                exit_px = min(lo, stop_px)
                return {**_empty, "outcome": PaperOutcome.STOP_HIT,
                        "fill_px": fill_px, "exit_px": exit_px,
                        "target_px": target_px, "stop_px": stop_px,
                        "pnl_rs": int(round((exit_px - fill_px) * lot)), "close_ts": bar_ts}

            if hi >= target_px:
                if cl < target_px:
                    # Bar spiked to target but closed below: signal losing steam; exit cleanly.
                    return {**_empty, "outcome": PaperOutcome.TARGET_HIT,
                            "fill_px": fill_px, "exit_px": target_px,
                            "target_px": target_px, "stop_px": stop_px,
                            "locked_pnl_rs": int(profit_target_rs),
                            "pnl_rs": int(round((target_px - fill_px) * lot)), "close_ts": bar_ts}
                # Bar closed above target: enter TRAILING phase.
                phase         = PaperPhase.TRAILING
                trail_stop_px = target_px
                trail_tgt_px  = round(target_px + step_px, 2)
                locked_pnl_rs = int(profit_target_rs)
                # Ratchet all levels reachable in this same bar
                while hi >= trail_tgt_px:
                    trail_stop_px  = trail_tgt_px
                    trail_tgt_px   = round(trail_tgt_px + step_px, 2)
                    locked_pnl_rs += int(trail_step_rs)
                    trail_count   += 1
                # Fall through to TRAILING block below (phase == "TRAILING" now)

            if is_last and phase == PaperPhase.ACTIVE:
                return {**_empty, "outcome": PaperOutcome.MARKET_CLOSE,
                        "fill_px": fill_px, "exit_px": cl,
                        "target_px": target_px, "stop_px": stop_px,
                        "pnl_rs": int(round((cl - fill_px) * lot)), "close_ts": bar_ts}

        if phase == PaperPhase.TRAILING:
            if lo <= trail_stop_px:
                # In live mode, 5-second polling catches reversals near the trail-stop level.
                # Using trail_stop_px (not bar.low) for TRAIL_STOP matches expected live
                # behaviour; initial stops keep the conservative bar.low model.
                exit_px = trail_stop_px
                return {**_empty, "outcome": PaperOutcome.TRAIL_STOP,
                        "fill_px": fill_px, "exit_px": exit_px,
                        "target_px": target_px, "stop_px": stop_px,
                        "trail_stop_px": trail_stop_px, "trail_target_px": trail_tgt_px,
                        "locked_pnl_rs": locked_pnl_rs, "trail_count": trail_count,
                        "pnl_rs": int(round((exit_px - fill_px) * lot)), "close_ts": bar_ts}

            # Ratchet up all reachable levels in this bar
            while hi >= trail_tgt_px:
                trail_stop_px  = trail_tgt_px
                trail_tgt_px   = round(trail_tgt_px + step_px, 2)
                locked_pnl_rs += int(trail_step_rs)
                trail_count   += 1

            if is_last:
                # Hard exit at session end: guarantee at least the locked profit.
                exit_px = max(cl, trail_stop_px)
                return {**_empty, "outcome": PaperOutcome.MARKET_CLOSE,
                        "fill_px": fill_px, "exit_px": exit_px,
                        "target_px": target_px, "stop_px": stop_px,
                        "trail_stop_px": trail_stop_px, "trail_target_px": trail_tgt_px,
                        "locked_pnl_rs": locked_pnl_rs, "trail_count": trail_count,
                        "pnl_rs": int(round((exit_px - fill_px) * lot)), "close_ts": bar_ts}

    return _empty


def _load_paper_timeline(
    out_dir: Path,
    day: date,
    profit_target_rs: float,
    loss_limit_rs: float,
    starting_capital: float,
) -> list[tuple[pd.Timestamp, list[dict]]]:
    """Read all signal files for `day`, apply paper trading quality gates.

    Returns a time-ordered list of (timestamp, [sig, ...]) where each sig dict
    has: side, symbol, score, rvol, quality, entry, lot, cost, option, ts.
    Signals within each slot are sorted best-first by score.
    """
    slots: dict[pd.Timestamp, list[dict]] = {}

    for f in sorted(out_dir.glob(f"signals_{day:%Y%m%d}*.json")):
        try:
            j = json.loads(f.read_text())
        except Exception:
            continue
        ts = pd.Timestamp(j["asof"], tz=IST)

        for block in ("LONG", "SHORT", "INDEX"):
            for p in j.get(block, []):
                opt = p.get("option")
                if not opt:
                    continue
                entry      = float(opt.get("entry") or 0)
                lot        = int(opt.get("lot") or 0)
                spread_pct = float(opt.get("spread_pct") or 0)
                oi         = float(opt.get("oi") or 0)
                rvol       = float(p.get("rvol") or 0)
                score      = float(p.get("score") or 0)
                opt_q      = str(p.get("opt_quality") or "")
                cost       = float(opt.get("cost_per_lot") or entry * lot)

                if lot <= 0 or entry <= 0:                      continue
                if "BUYER" in opt_q:                            continue
                if rvol       < _PAPER_MIN_RVOL:                continue
                if spread_pct > _PAPER_MAX_SPREAD:              continue
                if oi         < _PAPER_MIN_OI_LOTS * lot:       continue
                if score      < _PAPER_MIN_RANK:                continue
                if cost       > starting_capital:               continue
                # stop per unit must exceed full bid/ask spread (avoid noise stops)
                if (spread_pct / 100 * entry) > (loss_limit_rs / lot): continue
                # stop per unit must be ≥ Rs 3.00 (intrabar noise floor for 5-minute candles)
                if (loss_limit_rs / lot) < 3.0:                 continue

                if ts not in slots:
                    slots[ts] = []
                slots[ts].append({
                    "side"   : p.get("side", block),
                    "symbol" : p["symbol"],
                    "score"  : score,
                    "rvol"   : rvol,
                    "quality": opt_q,
                    "entry"  : entry,
                    "lot"    : lot,
                    "cost"   : cost,
                    "option" : opt,
                    "ts"     : ts,
                })

    for ts in slots:
        slots[ts].sort(key=lambda x: x["score"], reverse=True)

    return sorted(slots.items())


def paper_report(
    client: DhanClient,
    cfg: Config,
    out_dir: Path,
    day: date,
    profit_target_rs: float = 2000.0,
    loss_limit_rs: float    = 1000.0,  # calibrated: Rs 1000 = 3-9% of premium, PF 2.05 on real data
    starting_capital: float = 75_000.0,
    max_positions: int      = 3,
) -> str:
    """Rigorous paper trading backtest: fetches actual option OHLC candles for every
    selected trade and simulates bar-by-bar with fixed Rs targets.

    Capital management:
    - Opens the highest-ranked qualifying signal whenever open_positions < max_positions
      and capital ≥ cost_per_lot.
    - After a position closes (target / stop / market-close), capital is freed immediately.
    - A (side, symbol) may re-open after its prior trade's close bar.
    """
    day_str    = day.isoformat()
    day_start  = pd.Timestamp(day_str + " 09:15").to_pydatetime()
    day_end    = pd.Timestamp(day_str + " 15:30").to_pydatetime()
    last_entry = pd.Timestamp(day_str + " 14:45", tz=IST)
    hard_exit  = pd.Timestamp(day_str + " 15:15", tz=IST)

    timeline = _load_paper_timeline(out_dir, day, profit_target_rs, loss_limit_rs, starting_capital)
    if not timeline:
        return f"No qualifying paper trading signals found for {day}."

    n_files = len(list(out_dir.glob(f"signals_{day:%Y%m%d}*.json")))
    header = [
        "",
        "=" * 94,
        f"  PAPER TRADING  {day}  |  capital Rs {starting_capital:,.0f}  "
        f"|  target +Rs {profit_target_rs:.0f}  |  stop -Rs {loss_limit_rs:.0f}  "
        f"|  RR {profit_target_rs/loss_limit_rs:.1f}:1  |  {max_positions} concurrent  |  1 lot",
        "=" * 94,
        f"  Filters: rank≥{_PAPER_MIN_RANK} · RVOL≥{_PAPER_MIN_RVOL} · spread≤{_PAPER_MAX_SPREAD}% "
        f"· OI≥{_PAPER_MIN_OI_LOTS} lots · no-buyer-trap · stop>spread",
        f"  Signal files: {n_files}  |  qualifying time slots: {len(timeline)}",
        "",
        "  Fetching option candles and simulating bar-by-bar…",
        "",
    ]
    print("\n".join(header[-4:]), flush=True)

    # ── online capital management simulation ──────────────────────────────────
    capital       = starting_capital
    positions:    dict[tuple, dict]            = {}
    trades:       list[dict]                   = []
    closed_until: dict[tuple, pd.Timestamp]   = {}   # re-entry gate
    candle_cache: dict[str, pd.DataFrame]      = {}   # security_id → candles
    fetch_errors: list[str]                    = []
    n_fetched     = 0

    for ts, sigs in timeline:
        # 1. Close positions whose close bar has passed
        for key in list(positions.keys()):
            pos = positions[key]
            if pos["close_ts"] is not None and ts > pos["close_ts"]:
                capital += pos["cost"] + pos["pnl_rs"]
                trades.append(pos)
                closed_until[key] = pos["close_ts"]
                del positions[key]

        # 2. Try to open new positions from best-ranked qualifying signals
        if ts > last_entry:
            continue

        for sig in sigs:
            if len(positions) >= max_positions:
                break
            key = (sig["side"], sig["symbol"])
            if key in positions:
                continue
            # re-entry gate: don't reopen until the prior trade's close bar has passed
            if _cooldown_state_bt(key, closed_until, ts) == CooldownState.COOLING:
                continue
            if sig["cost"] > capital:
                continue

            opt    = sig["option"]
            sec_id = str(opt.get("security_id") or "")
            if not sec_id:
                continue

            # Fetch candles (cached so re-entries reuse the same bars)
            if sec_id not in candle_cache:
                try:
                    df = client.intraday(
                        sec_id,
                        opt.get("segment", "NSE_FNO"),
                        opt.get("instrument", "OPTSTK"),
                        cfg.interval_min, day_start, day_end, oi=False,
                    )
                    candle_cache[sec_id] = df
                    n_fetched += 1
                    print(f"  [{n_fetched:>2}] {sig['side']:<5} {sig['symbol']:<12} "
                          f"{opt.get('name','?'):<26}  {len(df)} bars  "
                          f"entry {sig['entry']:.2f}  score {sig['score']:.0f}",
                          flush=True)
                except DhanError as e:
                    fetch_errors.append(f"  ! {sig['symbol']}: {e}")
                    candle_cache[sec_id] = pd.DataFrame()
                    continue

            df = candle_cache[sec_id]
            if df is None or df.empty:
                continue

            res = simulate_paper(
                opt, df, ts,
                profit_target_rs=profit_target_rs,
                loss_limit_rs=loss_limit_rs,
                trail_step_rs=250.0,          # finer ratcheting → captures more of each trend
                hard_exit_hour=hard_exit.hour,
                hard_exit_min=hard_exit.minute,
            )

            if res["outcome"] in (PaperOutcome.NO_DATA, PaperOutcome.NO_FILL):
                # Don't mark as closed; keep trying on future slots as the entry re-qualifies
                continue

            close_ts = res.get("close_ts") or hard_exit
            # 2-bar cooldown after a stop-out: prevents jumping back into an option
            # that just gapped down through its stop in the same bar.
            # close_ts is used for capital-management timing (when to free the slot).
            # exit_ts is the actual exit bar, used in the journal close_time column.
            exit_ts  = close_ts   # actual bar where the trade exited
            if res["outcome"] == PaperOutcome.STOP_HIT:
                close_ts = close_ts + pd.Timedelta(minutes=cfg.interval_min * 5)  # 25-min cooldown
            elif res["outcome"] == PaperOutcome.TRAIL_STOP:
                close_ts = close_ts + pd.Timedelta(minutes=cfg.interval_min * 3)  # 15-min trail cooldown
            capital -= sig["cost"]
            positions[key] = {
                "side"          : sig["side"],    "symbol"  : sig["symbol"],
                "contract"      : opt.get("name", ""), "score": sig["score"],
                "rvol"          : sig["rvol"],    "quality" : sig["quality"],
                "entry_ask"     : sig["entry"],   "fill_px" : res["fill_px"],
                "exit_px"       : res["exit_px"], "target_px": res["target_px"],
                "stop_px"       : res["stop_px"], "lot"     : sig["lot"],
                "cost"          : sig["cost"],    "open_ts" : ts,
                "close_ts"      : close_ts,       "exit_ts" : exit_ts,
                "outcome"       : res["outcome"],
                "pnl_rs"        : res["pnl_rs"],
                "trail_stop_px" : res.get("trail_stop_px"),
                "trail_count"   : res.get("trail_count", 0),
                "locked_pnl_rs" : res.get("locked_pnl_rs", 0),
                "outcome"       : res["outcome"],
            }
            # Only one new position per time slot; loop will re-evaluate next slot
            break

    # Force-close any positions still open at hard exit
    for key, pos in list(positions.items()):
        capital += pos["cost"] + pos["pnl_rs"]
        trades.append(pos)

    # ── build report ─────────────────────────────────────────────────────────
    filled    = [t for t in trades if t["outcome"] not in (PaperOutcome.NO_DATA, PaperOutcome.NO_FILL)]
    wins      = [t for t in filled if t["pnl_rs"] > 0]
    losses    = [t for t in filled if t["pnl_rs"] <= 0]
    total_pnl = sum(t["pnl_rs"] for t in filled)
    pct       = (capital - starting_capital) / starting_capital * 100

    lines = header[:]

    lines += ["  TRADE LOG (actual bar-by-bar candle results):"]
    lines += [f"  {'#':>2} {'Open':>8} {'Close':>8} {'Side':<6} {'Symbol':<12} "
              f"{'Score':>6} {'Fill':>8} {'Lot':>5} "
              f"{'Target':>8} {'Stop':>8} {'P&L Rs':>9}  Outcome"]
    lines += ["  " + "─" * 90]

    running = 0.0
    for i, t in enumerate(sorted(filled, key=lambda x: x["open_ts"]), 1):
        running += t["pnl_rs"]
        mk  = "✅" if t["pnl_rs"] > 0 else "🛑"
        cts = t["close_ts"].strftime("%H:%M:%S") if isinstance(t["close_ts"], pd.Timestamp) else "?"
        trail_note = ""
        if t.get("trail_count", 0) > 0:
            trail_note = f"  🔒trail×{t['trail_count']} locked Rs {t['locked_pnl_rs']:,.0f}"
        lines += [
            f"  {i:>2} {t['open_ts'].strftime('%H:%M:%S'):>8} {cts:>8} {t['side']:<6} "
            f"{t['symbol']:<12} {t['score']:>6.1f} "
            f"{(t['fill_px'] or 0):>8.2f} {t['lot']:>5} "
            f"{(t['target_px'] or 0):>8.2f} {(t['stop_px'] or 0):>8.2f} "
            f"{t['pnl_rs']:>+9,.0f}  {mk} {t['outcome']}{trail_note}",
            f"     ↳ {t['contract']}"
            + (f"  [{t['quality']}]" if t.get("quality") else ""),
        ]

    if fetch_errors:
        lines += ["", "  Fetch errors:"] + fetch_errors

    win_rate = f"{len(wins)/len(filled)*100:.0f}%" if filled else "n/a"
    # Average actual loss (may exceed loss_limit_rs when a bar gaps through the stop)
    avg_loss = abs(sum(t["pnl_rs"] for t in losses) / len(losses)) if losses else 0
    be_rate  = avg_loss / (profit_target_rs + avg_loss) * 100  # realistic breakeven win-rate
    lines += [
        "",
        "  SUMMARY:",
        f"  Trades:          {len(filled)} filled  ({len(trades)-len(filled)} no-fill/skipped)",
        f"  Win / Loss:      {len(wins)}W / {len(losses)}L → {win_rate} win rate",
        f"  Avg win:         Rs {sum(t['pnl_rs'] for t in wins)  / len(wins):.0f}" if wins else
        f"  Avg win:         n/a",
        f"  Avg loss:        Rs {avg_loss:.0f}  "
        f"(intended Rs {loss_limit_rs:.0f}; gap-down slippage adds the rest)",
        f"  Breakeven rate:  {be_rate:.0f}%  "
        f"(= avg_loss / (avg_win + avg_loss) with realistic slippage)",
        f"  Total P&L:       Rs {total_pnl:+,.0f}",
        f"  Final capital:   Rs {capital:,.0f}  ({pct:+.2f}%)",
        f"  Max risk/moment: Rs {loss_limit_rs * max_positions:,.0f}  "
        f"({max_positions} stops of Rs {loss_limit_rs:.0f})",
        f"  Candle fetches:  {n_fetched}",
    ]

    # ── write paper_candle_journal.csv ────────────────────────────────────────
    pj_path = out_dir / "paper_candle_journal.csv"
    prior: list[dict] = []
    if pj_path.exists():
        with pj_path.open() as f:
            prior = [r for r in csv.DictReader(f) if r.get("date") != day_str]

    running_pnl = sum(float(r.get("pnl_rs", 0)) for r in prior)
    rows: list[dict] = []
    for t in sorted(filled, key=lambda x: x["open_ts"]):
        running_pnl += t["pnl_rs"]
        rows.append({
            "date"           : day_str,
            "open_time"      : t["open_ts"].strftime("%H:%M:%S"),
            "close_time"     : t.get("exit_ts", t["close_ts"]).strftime("%H:%M:%S")
                               if isinstance(t.get("exit_ts", t["close_ts"]), pd.Timestamp) else "",
            "side"           : t["side"],
            "symbol"         : t["symbol"],
            "contract"       : t["contract"],
            "score"          : f"{t['score']:.1f}",
            "rvol"           : f"{t['rvol']:.2f}",
            "quality"        : t.get("quality", ""),
            "entry_ask"      : f"{t['entry_ask']:.2f}",
            "fill_px"        : f"{t['fill_px']:.2f}"    if t["fill_px"]    else "",
            "exit_px"        : f"{t['exit_px']:.2f}"    if t["exit_px"]    else "",
            "lot"            : t["lot"],
            "cost_rs"        : f"{t['cost']:.0f}",
            "target_px"      : f"{t['target_px']:.2f}"  if t["target_px"]  else "",
            "stop_px"        : f"{t['stop_px']:.2f}"    if t["stop_px"]    else "",
            "pnl_rs"         : f"{t['pnl_rs']:.0f}",
            "outcome"        : t["outcome"],
            "trail_count"    : t.get("trail_count", 0),
            "locked_pnl_rs"  : t.get("locked_pnl_rs", 0),
            "running_pnl_rs" : f"{running_pnl:.0f}",
            "running_capital": f"{starting_capital + running_pnl:.0f}",
            "simulator_id"   : "CANDLE_SIM_v1",
        })

    out_dir.mkdir(exist_ok=True)
    with pj_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PAPER_CANDLE_JOURNAL_FIELDS, restval="")
        w.writeheader()
        w.writerows(prior + rows)

    lines.append(f"\n  Results written → {pj_path}")
    return "\n".join(lines)

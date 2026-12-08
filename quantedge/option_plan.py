"""Pick the option contract to BUY and build an entry / stop / target plan in premium terms.

Core Value Research / Dhanvaan signal-quality rules applied here:
  • Spot breakout + option premium BELOW its session VWAP → Buyer Trap → skip the strike.
  • Rising call/put OI from prior session at this strike → new shorts entering → penalise rank.
  • OI UNWINDING (session OI < previous session OI) → Short-Covering Blast → preferred rank.
  • Option premium ABOVE its session VWAP → momentum confirmed → preferred rank.
"""
from __future__ import annotations

from datetime import date, datetime

from .config import Config
from .optionchain import _f
from .states import OptionOIState
from .dhan_client import IST


def _oi_opt_state(s: float, oi_chg: float) -> OptionOIState:
    """OI state for the specific option contract.

    s > 0  → we are BUYING a CE (long signal)
    s < 0  → we are BUYING a PE (short signal)
    """
    if s > 0:
        return OptionOIState.SHORT_COVERING if oi_chg < 0 else OptionOIState.NEW_SHORT_ENTRY
    return OptionOIState.SHORT_BUILDUP if oi_chg > 0 else OptionOIState.LONG_UNWINDING


def pick_option(data: dict, side: str, risk: float, lot: int, expiry: str, cfg: Config,
                early: bool = False) -> dict | None:
    """LONG → buy CE, SHORT → buy PE.  `risk` is the underlying stop distance (1R).

    Strike selection (ranked, lower = better):
        rank = |delta − target_delta|
             + 0.02 × spread_pct
             − 0.08 × max(0, vwap_premium)   # bonus: option above its own session VWAP
             − 0.05 × (1 if oi_direction_ok)  # bonus: OI dynamics aligned (short-covering etc.)

    Buyer-trap filter (Core Value Research):
        If the exchange-reported average_price (session VWAP) is available and the current
        premium is MORE than opt_vwap_trap_thr (2 %) below it, the strike is skipped.
        This filters longs where institutions have already sold the option down.

    Returns None when no strike is liquid enough or T1 reward/risk is poor after spread and theta.
    """
    oc = data.get("oc") or {}
    spot = _f(data, "last_price")
    if not oc or spot <= 0 or risk <= 0:
        return None
    s = 1.0 if side == "LONG" else -1.0
    key = "ce" if s > 0 else "pe"
    # Defensive: skip non-numeric strike keys to prevent crashes on malformed data
    parsed_rows = []
    for k, v in oc.items():
        try:
            parsed_rows.append((float(k), v or {}))
        except (ValueError, TypeError):
            continue
    rows = sorted(parsed_rows, key=lambda kv: kv[0])
    if not rows:
        return None
    atm_i = min(range(len(rows)), key=lambda i: abs(rows[i][0] - spot))
    lo, hi = max(0, atm_i - cfg.opt_strike_window), min(len(rows), atm_i + cfg.opt_strike_window + 1)

    best = None
    for k, leg in rows[lo:hi]:
        o = leg.get(key) or {}
        bid, ask, ltp = _f(o, "top_bid_price"), _f(o, "top_ask_price"), _f(o, "last_price")
        if bid <= 0 or ask <= 0 or ask < bid:
            continue
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        oi, vol = _f(o, "oi"), _f(o, "volume")
        min_vol = cfg.opt_min_vol_lots * lot * (cfg.opt_early_vol_factor if early else 1.0)
        if spread > cfg.opt_max_spread_pct or oi < cfg.opt_min_oi_lots * lot or vol < min_vol:
            continue

        # ── BUYER TRAP FILTER (Dhanvaan / Core Value Research) ───────────────────
        # average_price from Dhan's option chain = session VWAP of this option contract.
        # If the premium is significantly below its own VWAP, smart money has been
        # selling it down.  Retail entering here gets trapped.
        vwap_opt = _f(o, "average_price")
        if cfg.opt_vwap_trap_thr > 0 and vwap_opt > 0:
            if ltp < vwap_opt * (1 - cfg.opt_vwap_trap_thr):
                continue   # buyer trap: skip this strike

        # ── OI DIRECTION (Core Value Research OI Secret) ─────────────────────────
        # Compare current OI to the previous session's OI.
        # For CE (long): OI falling = SHORT COVERING = best; OI rising = new shorts = risky.
        # For PE (short): OI rising = SHORT BUILDUP = best; OI falling = long unwinding = ok.
        prev_oi = _f(o, "previous_oi")
        oi_session_chg = (oi - prev_oi) / prev_oi if prev_oi > 0 else 0.0
        oi_ok = (oi_session_chg < 0) if s > 0 else (oi_session_chg >= 0)

        # VWAP premium: how far above the session VWAP is the premium?
        # Positive = option above VWAP = "Short-Covering Blast" territory
        vwap_prem = (ltp / vwap_opt - 1) if vwap_opt > 0 else 0.0
        above_vwap = bool(vwap_opt > 0 and ltp >= vwap_opt)

        g = o.get("greeks") or {}
        delta = abs(_f(g, "delta")) or max(0.05, min(0.95, 0.5 + 0.5 * s * (spot - k) / (0.05 * spot)))
        gamma, theta = abs(_f(g, "gamma")), abs(_f(g, "theta"))

        # Rank: lower = preferred.
        # Prefer delta close to target + tight spread + option above VWAP + good OI direction.
        rank = (abs(delta - cfg.opt_target_delta)
                + 0.02 * spread
                - 0.08 * max(0.0, vwap_prem)      # reward being above own VWAP
                - (0.05 if oi_ok else 0.0))        # reward favorable OI direction

        if best is None or rank < best[0]:
            best = (rank, k, o, bid, ask, ltp, spread, oi, vol, delta, gamma, theta,
                    vwap_opt, oi_session_chg, oi_ok, above_vwap, prev_oi)

    if best is None:
        return None

    (_, k, o, bid, ask, ltp, spread, oi, vol, delta, gamma, theta,
     vwap_opt, oi_session_chg, oi_ok, above_vwap, prev_oi) = best

    oi_opt_state = _oi_opt_state(s, oi_session_chg)
    quality_note = ("✓ SHORT-COVERING BLAST" if oi_ok and above_vwap else
                    "✓ short covering" if oi_ok else
                    "✓ above VWAP" if above_vwap else
                    "⚠ new shorts + below VWAP")

    entry = ask
    adverse = delta * risk
    loss = min(adverse, entry * cfg.opt_max_loss_pct / 100)
    drag = theta * cfg.opt_hold_hours / 6.25
    m1, m2 = cfg.t1_r * risk, cfg.t2_r * risk
    t1 = entry + delta * m1 + 0.5 * gamma * m1 * m1 - drag
    t2 = entry + delta * m2 + 0.5 * gamma * m2 * m2 - drag
    if loss <= 0 or entry - loss <= 0 or t1 <= entry:
        return None
    rr1 = (t1 - entry) / loss
    if rr1 < cfg.opt_min_rr:
        return None

    typ = "CE" if s > 0 else "PE"
    loss_per_lot = loss * lot
    # Use the minimum of signal_lot_budget_rs and risk_per_trade for backward compatibility:
    # Setting either one alone controls the lot sizing. The canonical field is
    # signal_lot_budget_rs; risk_per_trade is a backward-compat alias.
    _budget_a = getattr(cfg, "signal_lot_budget_rs", cfg.risk_per_trade)
    _budget_b = cfg.risk_per_trade
    lot_budget = min(_budget_a, _budget_b) if _budget_a and _budget_b else (_budget_a or _budget_b or 5000.0)
    lots = int(lot_budget // loss_per_lot) if loss_per_lot > 0 else 0

    return {
        "name": f"{date.fromisoformat(expiry[:10]):%d %b %Y} {k:g} {typ}",
        "type": typ, "strike": k, "expiry": expiry[:10], "security_id": o.get("security_id"), "lot": lot,
        "entry": entry, "stop": entry - loss, "t1": t1, "t2": t2,
        "rr_t1": rr1, "rr_t2": (t2 - entry) / loss,
        "ltp": ltp, "bid": bid, "ask": ask, "spread_pct": spread, "oi": oi, "volume": vol,
        "iv": _f(o, "implied_volatility"), "delta": delta, "gamma": gamma, "theta": theta,
        "cost_per_lot": entry * lot, "max_loss_per_lot": loss_per_lot,
        "lots": lots, "risk_rupees": lots * loss_per_lot,
        "risk_budget": lot_budget,  # canonical budget used for lot sizing (signal_lot_budget_rs)
        # ── option quality (Dhanvaan / Core Value Research) ──────────────────────
        "oi_opt_state": oi_opt_state,          # OptionOIState: SHORT_COVERING / NEW_SHORT_ENTRY / SHORT_BUILDUP / LONG_UNWINDING
        "oi_session_chg_pct": round(oi_session_chg * 100, 2),  # % change vs prior session
        "vwap_opt": vwap_opt if vwap_opt > 0 else None,        # option's session VWAP (from exchange avg_price)
        "above_vwap": above_vwap,              # True = option premium above its session VWAP
        "quality_note": quality_note,
        "underlying": {"spot": spot, "invalidate": spot - s * risk, "t1": spot + s * cfg.t1_r * risk,
                       "t2": spot + s * cfg.t2_r * risk},
        "exit_rules": [
            f"size: {lots} lot(s) = Rs {lots * loss_per_lot:,.0f} at risk (budget Rs {cfg.risk_per_trade:,.0f})"
            if lots else f"1 lot risks Rs {loss_per_lot:,.0f}, above your Rs {cfg.risk_per_trade:,.0f} budget: skip it",
            f"book half at T1 ({cfg.t1_r:g}R) and move the stop to entry; exit the rest at T2 ({cfg.t2_r:g}R)",
            f"exit all if a 5m close of the underlying goes {'below' if s > 0 else 'above'} its stop",
            f"time stop: no T1 within {cfg.opt_time_stop_bars} bars ({cfg.opt_time_stop_bars * cfg.interval_min} min), exit",
            f"hard exit by {cfg.opt_hard_exit:%H:%M}",
            f"option quality: {quality_note}  (OI {oi_opt_state}, session {oi_session_chg*100:+.1f}%)",
        ],
        # L-7: use IST-aware ISO format consistently (matches live.py which also uses IST ISO)
        "plan_time": datetime.now(tz=IST).isoformat(),
    }

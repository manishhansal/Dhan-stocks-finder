"""Option-chain OI context for shortlisted candidates (Dhan /optionchain snapshot)."""
from __future__ import annotations

from datetime import date

from .config import Config


def pick_expiry(expiries: list[str], today: date, min_days: int = 0) -> str | None:
    """Nearest expiry at least min_days away (avoids expiry-week gamma/theta)."""
    valid = sorted(e for e in expiries if e and (date.fromisoformat(e[:10]) - today).days >= min_days)
    return valid[0] if valid else None


def _f(d: dict | None, *keys: str) -> float:
    for k in keys:
        v = (d or {}).get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return 0.0


def chain_view(data: dict, side: str, atr: float, cfg: Config) -> dict | None:
    """Summarise OI structure around spot and return a bounded score adjustment.

    Additions (Core Value Research):
    • wall_oi_rising: True when OI is BUILDING at the opposing wall — institutional selling at a key
      level.  When True the adjustment is penalised an extra -0.3 × chain_max_adj.
    • pcr_regime: 'BULLISH' (PCR > 1.5), 'NEUTRAL', or 'BEARISH' (PCR < 0.7).
    """
    oc = data.get("oc") or {}
    spot = _f(data, "last_price")
    if not oc or spot <= 0:
        return None
    rows = sorted(((float(k), v or {}) for k, v in oc.items()), key=lambda kv: kv[0])
    strikes = [k for k, _ in rows]
    atm_i = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
    lo, hi = max(0, atm_i - cfg.atm_window), min(len(rows), atm_i + cfg.atm_window + 1)

    ce_chg = pe_chg = 0.0
    for _, leg in rows[lo:hi]:
        ce, pe = leg.get("ce"), leg.get("pe")
        ce_chg += _f(ce, "oi") - _f(ce, "previous_oi")
        pe_chg += _f(pe, "oi") - _f(pe, "previous_oi")
    denom = abs(ce_chg) + abs(pe_chg)
    flow = (pe_chg - ce_chg) / denom if denom > 0 else 0.0

    tot_ce = sum(_f(l.get("ce"), "oi") for _, l in rows)
    tot_pe = sum(_f(l.get("pe"), "oi") for _, l in rows)
    pcr = tot_pe / tot_ce if tot_ce > 0 else None

    # PCR regime (Core Value Research: rising call OI at resistance = heavy institutional selling)
    if pcr is None:
        pcr_regime = None
    elif pcr > 1.5:
        pcr_regime = "BULLISH"   # more put OI than call OI; market hedged downside; supports bulls
    elif pcr < 0.7:
        pcr_regime = "BEARISH"   # heavy call OI relative to puts; institutional call sellers dominate
    else:
        pcr_regime = "NEUTRAL"

    above = [(k, _f(l.get("ce"), "oi")) for k, l in rows if k >= spot]
    below = [(k, _f(l.get("pe"), "oi")) for k, l in rows if k <= spot]
    best_above = max(above, key=lambda x: x[1], default=(None, 0))
    call_wall = best_above[0] if best_above[1] > 0 else None
    best_below = max(below, key=lambda x: x[1], default=(None, 0))
    put_wall = best_below[0] if best_below[1] > 0 else None

    s = 1.0 if side == "LONG" else -1.0

    # ── Wall OI rising detection (Core Value Research) ───────────────────────────
    # Rising OI at the opposing wall = institutions actively selling options there.
    # For longs:  call wall OI > prior session by 5 %+ = heavy call sellers at resistance
    # For shorts: put wall OI > prior session by 5 %+ = heavy put sellers at support
    wall_oi_rising = False
    if cfg.opt_wall_oi_guard:
        wall_k = call_wall if s > 0 else put_wall
        if wall_k is not None:
            # Find the strike entry — the oc keys are float-formatted strings
            wall_leg = None
            for raw_k, v in oc.items():
                if abs(float(raw_k) - wall_k) < 0.5:
                    wall_leg = v
                    break
            if wall_leg is not None:
                oleg = (wall_leg.get("ce") or {}) if s > 0 else (wall_leg.get("pe") or {})
                wall_oi   = _f(oleg, "oi")
                wall_prev = _f(oleg, "previous_oi")
                if wall_prev > 0 and wall_oi > wall_prev * 1.05:
                    wall_oi_rising = True  # institutional selling at the wall

    wall = call_wall if s > 0 else put_wall
    room = abs(wall - spot) / atr if wall is not None and atr > 0 else None
    adj = 0.6 * cfg.chain_max_adj * s * flow
    if room is not None:
        adj += -0.4 * cfg.chain_max_adj if room < 1.0 else 0.2 * cfg.chain_max_adj if room >= 2.5 else 0.0
    # Penalise wall OI rising (Core Value Research: institutional selling at key level)
    if wall_oi_rising:
        adj -= 0.3 * cfg.chain_max_adj
    adj = max(-cfg.chain_max_adj, min(cfg.chain_max_adj, adj))

    atm_leg = rows[atm_i][1].get("ce" if s > 0 else "pe")
    bid, ask, ltp = _f(atm_leg, "top_bid_price"), _f(atm_leg, "top_ask_price"), _f(atm_leg, "last_price")
    spread_pct = (ask - bid) / ((ask + bid) / 2) * 100 if bid > 0 and ask > 0 else None
    return {
        "spot": spot, "pcr": pcr, "pcr_regime": pcr_regime, "flow": flow,
        "call_wall": call_wall, "put_wall": put_wall, "room_atr": room, "adj": adj,
        "wall_oi_rising": wall_oi_rising,
        "option": {
            "type": "CE" if s > 0 else "PE", "strike": strikes[atm_i], "ltp": ltp,
            "oi": _f(atm_leg, "oi"), "volume": _f(atm_leg, "volume"),
            "iv": _f(atm_leg, "implied_volatility"), "spread_pct": spread_pct,
        },
    }

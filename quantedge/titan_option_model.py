# -*- coding: utf-8 -*-
"""TITAN option premium simulation model — Tier-2 / Tier-3 backtest evidence.

When contemporaneous option OHLC data are unavailable (Dhan does not serve
historical expired single-stock option chains), this module provides a
modeled option premium estimate based on:

  1. Black-Scholes approximation using underlying price and ATR as IV proxy.
  2. Realistic bid-ask spread model (wider for smaller stocks, tighter for liquid).
  3. Time-decay (theta) based on days-to-expiry.
  4. Adverse slippage fraction on entry and exit.

EVIDENCE TIER LABELLING (master prompt §8)
------------------------------------------
All results produced by this module are labelled TIER_3_MODELED.
They are NEVER presented as TIER_2_EXECUTION (which requires contemporaneous
option OHLC + depth data).

Usage::
    from quantedge.titan_option_model import estimate_option_pnl, OptionSimResult

    result = estimate_option_pnl(
        side=1,                   # +1 BUY signal (CE), -1 SELL signal (PE)
        underlying_entry=100.0,
        underlying_exit=103.5,
        atr=2.0,                  # used as IV proxy
        dte_entry=15,             # days to expiry at entry
        dte_exit=15,              # same day: intraday trade
        lot_size=500,
    )
    print(result.net_pnl_rs, result.evidence_tier)   # → modeled premium P&L
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

# Evidence tier constant — never change this to TIER_2 without actual option data
EVIDENCE_TIER = "TIER_3_MODELED"

# Adverse slippage model: fraction of spread applied on entry / exit
_ENTRY_SLIP_FRAC = 0.5
_EXIT_SLIP_FRAC = 0.5

# Minimum tick for option premium (NSE stock options)
_OPT_TICK = 0.05

# Spread model: % of premium
_SPREAD_LIQUID_PCT = 0.03     # 3%  — liquid stocks (ATR > 5)
_SPREAD_ILLIQUID_PCT = 0.08   # 8%  — thin stocks (ATR <= 2)


def _bs_call_approx(spot: float, strike: float, sigma: float, t_yr: float) -> float:
    """Black-Scholes call approximation using the standard normal.

    Uses scipy.stats.norm if available; otherwise falls back to pure-python erf.
    """
    if t_yr <= 0 or sigma <= 0 or spot <= 0 or strike <= 0:
        return max(spot - strike, 0.0)
    r = 0.06   # approximate Indian risk-free rate
    try:
        from scipy.stats import norm
        d1 = (math.log(spot / strike) + (r + 0.5 * sigma ** 2) * t_yr) / (sigma * math.sqrt(t_yr))
        d2 = d1 - sigma * math.sqrt(t_yr)
        price = (spot * norm.cdf(d1)
                 - strike * math.exp(-r * t_yr) * norm.cdf(d2))
    except ImportError:
        # Fallback: Bachelier approximation (linear, faster)
        price = max(spot - strike, 0.0) + sigma * spot * math.sqrt(t_yr / (2 * math.pi))
    return max(price, 0.0)


def _bs_put_approx(spot: float, strike: float, sigma: float, t_yr: float) -> float:
    """Black-Scholes put via put-call parity."""
    r = 0.06
    call = _bs_call_approx(spot, strike, sigma, t_yr)
    put = call - spot + strike * math.exp(-r * t_yr)
    return max(put, 0.0)


def _iv_from_atr(atr: float, spot: float, days_in_year: int = 252) -> float:
    """Estimate daily annualised IV from ATR (Wilder 14-period).

    ATR ≈ 1.5 × daily close-to-close σ for most stocks.
    Convert to annualised: σ_ann = (ATR / 1.5) / spot × sqrt(252).
    """
    if spot <= 0 or atr <= 0:
        return 0.30   # floor: 30% IV
    daily_sigma = atr / (1.5 * spot)
    ann_iv = daily_sigma * math.sqrt(days_in_year)
    return max(0.15, min(ann_iv, 2.0))   # clip 15%–200%


def _spread_pct(atr: float) -> float:
    """Return bid-ask spread as a fraction of premium."""
    if atr > 5.0:
        return _SPREAD_LIQUID_PCT
    if atr > 2.0:
        return _SPREAD_LIQUID_PCT + (_SPREAD_ILLIQUID_PCT - _SPREAD_LIQUID_PCT) * (5.0 - atr) / 3.0
    return _SPREAD_ILLIQUID_PCT


def _round_tick(price: float, tick: float = _OPT_TICK) -> float:
    return round(round(price / tick) * tick, 4)


@dataclass
class OptionSimResult:
    """Result of one modeled option trade."""
    side: int                    # +1 CE (long signal), -1 PE (short signal)
    option_type: str             # "CE" or "PE"
    underlying_entry: float
    underlying_exit: float
    strike: float
    dte_entry: int               # days to expiry at entry
    sigma_entry: float           # annualised IV used
    premium_entry_mid: float     # mid-price at entry
    premium_entry_fill: float    # entry fill (ask + slippage)
    premium_exit_mid: float      # mid-price at exit
    premium_exit_fill: float     # exit fill (bid - slippage)
    lot_size: int
    n_lots: int
    gross_pnl_rs: float
    fees_rs: float
    net_pnl_rs: float
    underlying_r: float          # (exit - entry) / stop_distance (for Tier-1 comparison)
    evidence_tier: str = EVIDENCE_TIER
    model_note: str = (
        "Black-Scholes with ATR-based IV proxy. "
        "Results are directional estimates, NOT confirmed fills."
    )


def estimate_option_pnl(
    side: Literal[1, -1],
    underlying_entry: float,
    underlying_exit: float,
    atr: float,
    dte_entry: int = 15,
    dte_exit: int | None = None,
    lot_size: int = 100,
    n_lots: int = 1,
    stop_distance: float | None = None,
) -> OptionSimResult:
    """Estimate option P&L for one TITAN trade using the premium model.

    Parameters
    ----------
    side             : +1 for BUY signal (buy CE), -1 for SELL signal (buy PE)
    underlying_entry : underlying price at TITAN entry
    underlying_exit  : underlying price at exit
    atr              : ATR at entry (Wilder 14-period)
    dte_entry        : days to expiry at entry (default 15)
    dte_exit         : days to expiry at exit (default = dte_entry, same-day)
    lot_size         : option lot size
    n_lots           : number of lots (always 1 for TITAN paper)
    stop_distance    : used for underlying_r calculation (default = 1.2 × ATR)

    Returns
    -------
    OptionSimResult with net_pnl_rs and evidence_tier=TIER_3_MODELED
    """
    if dte_exit is None:
        dte_exit = dte_entry  # intraday: same day

    opt_type = "CE" if side == 1 else "PE"

    # ATM strike (round to nearest 50 for stocks, nearest 100 for high-price)
    if underlying_entry >= 500:
        strike_step = 50.0
    elif underlying_entry >= 200:
        strike_step = 10.0
    else:
        strike_step = 5.0
    strike = round(underlying_entry / strike_step) * strike_step

    # IV estimate from ATR
    sigma = _iv_from_atr(atr, underlying_entry)
    t_entry = dte_entry / 365.0
    t_exit = max(dte_exit / 365.0, 1 / 365.0)   # at least 1 day to avoid 0

    # Entry premium (mid)
    if side == 1:
        prem_entry_mid = _bs_call_approx(underlying_entry, strike, sigma, t_entry)
        prem_exit_mid = _bs_call_approx(underlying_exit, strike, sigma, t_exit)
    else:
        prem_entry_mid = _bs_put_approx(underlying_entry, strike, sigma, t_entry)
        prem_exit_mid = _bs_put_approx(underlying_exit, strike, sigma, t_exit)

    # Spread model
    sp = _spread_pct(atr)
    half_spread = prem_entry_mid * sp / 2.0

    # Fill model: entry at ask + slip, exit at bid - slip
    prem_entry_fill = _round_tick(
        prem_entry_mid + half_spread * (1.0 + _ENTRY_SLIP_FRAC)
    )
    prem_exit_fill = _round_tick(
        max(prem_exit_mid - half_spread * (1.0 + _EXIT_SLIP_FRAC), _OPT_TICK)
    )

    # P&L
    units = lot_size * n_lots
    gross = (prem_exit_fill - prem_entry_fill) * units

    # Fees estimate: STT on sell + brokerage
    stt = prem_exit_fill * units * 0.00025
    brokerage = 40.0
    other = 30.0
    fees = round(stt + brokerage + other, 2)
    net = round(gross - fees, 2)

    # Underlying R
    sd = stop_distance if stop_distance and stop_distance > 0 else 1.2 * atr
    underlying_r = round(side * (underlying_exit - underlying_entry) / sd, 4) if sd > 0 else 0.0

    return OptionSimResult(
        side=side,
        option_type=opt_type,
        underlying_entry=underlying_entry,
        underlying_exit=underlying_exit,
        strike=strike,
        dte_entry=dte_entry,
        sigma_entry=round(sigma, 4),
        premium_entry_mid=round(prem_entry_mid, 2),
        premium_entry_fill=round(prem_entry_fill, 2),
        premium_exit_mid=round(prem_exit_mid, 2),
        premium_exit_fill=round(prem_exit_fill, 2),
        lot_size=lot_size,
        n_lots=n_lots,
        gross_pnl_rs=round(gross, 2),
        fees_rs=fees,
        net_pnl_rs=net,
        underlying_r=underlying_r,
    )

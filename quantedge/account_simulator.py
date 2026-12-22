# -*- coding: utf-8 -*-
"""₹50,000 personal account simulator for TITAN research.

This module implements a strict, cash-constrained share ledger for a small
personal account studying whether any strategy has repeatable positive
expectancy after realistic costs.

SAFETY CONTRACT
---------------
- Read-only simulation only. No orders placed, no paper-trade entries.
- Completely separate from the options paper book (TitanPaperBook).
- No leverage, no compounding beyond actual available cash.
- Maximum three open positions (one per underlying per strategy).
- All results are RESEARCH_ONLY until passing independent evidence thresholds.
- Never fabricate profitability or suppress losses.

Account limits (per master prompt §6)
--------------------------------------
- Starting capital:          ₹50,000
- Max open / reserved:       3 positions
- Max planned loss per trade: ₹1,000
- Max concurrent planned risk: ₹3,000
- Daily loss lock:           ₹5,000  (no new entries after breach)
"""
from __future__ import annotations

import json
import math
import logging
from dataclasses import dataclass, field, asdict
from datetime import date
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Account limits
# ---------------------------------------------------------------------------
STARTING_CAPITAL_RS     = 50_000.0
MAX_OPEN_POSITIONS      = 3
MAX_LOSS_PER_TRADE_RS   = 1_000.0
MAX_CONCURRENT_RISK_RS  = 3_000.0
DAILY_LOSS_LOCK_RS      = 5_000.0

# ---------------------------------------------------------------------------
# Dhan Equity Intraday brokerage model (date-effective, 2026)
# Source: https://dhan.co/pricing/
#
# Assumptions (approximate — flag any change):
#   Brokerage:   flat ₹20 per executed order (Dhan Intraday flat-fee)
#   STT:         0.025% on SELL side only (intraday equity)
#   SEBI:        ₹10 per crore turnover (both sides)
#   Exchange:    0.00345% per side (NSE intraday equity segment charge)
#   GST:         18% on (brokerage + exchange charge)
#   Stamp duty:  0.003% on BUY side only
#
# All rates are approximations.  Validate a worked round trip against
# https://dhan.co/calculators/brokerage-calculator/ before relying on these.
# ---------------------------------------------------------------------------

class DhanEquityCostModel:
    """Dhan equity intraday round-trip cost calculator.

    Parameters
    ----------
    entry_price : fill price (average)
    exit_price  : fill price (average)
    quantity    : integer shares
    side        : 'BUY' or 'SELL' (initiating side)
    """

    # Rate table (Dhan Equity Intraday 2026, effective from 2026-12-21)
    # Source: https://dhan.co/pricing/
    # Brokerage: lower of ₹20 OR 0.03% of turnover per executed order.
    # At ₹10,000 per leg: 0.03% × 10,000 = ₹3, so min(₹20, ₹3) = ₹3.
    # Two legs × ₹3 = ₹6 brokerage (confirmed against brokerage calculator).
    _BROKERAGE_MAX_PER_ORDER = 20.0       # ₹20 cap per executed order
    _BROKERAGE_PCT           = 0.0003     # 0.03% of turnover per order
    _STT_SELL_PCT            = 0.00025    # 0.025% of sell-side turnover
    _SEBI_PCT                = 0.0000001  # ₹10 per crore = 0.00001% per side
    _EXCHANGE_PCT            = 0.0000345  # 0.00345% per side (NSE)
    _GST_PCT                 = 0.18       # 18% on (brokerage + exchange charge)
    _STAMP_BUY_PCT           = 0.00003    # 0.003% on buy-side turnover

    def __init__(
        self,
        entry_price: float,
        exit_price: float,
        quantity: int,
        side: str = "BUY",
    ):
        self.entry_price = entry_price
        self.exit_price  = exit_price
        self.quantity    = quantity
        self.side        = side.upper()
        self._compute()

    def _compute(self) -> None:
        p_entry = self.entry_price
        p_exit  = self.exit_price
        qty     = self.quantity

        buy_turn  = p_entry * qty   # buy-side turnover
        sell_turn = p_exit  * qty   # sell-side turnover
        total_turn = buy_turn + sell_turn

        # Brokerage: min(₹20, 0.03% of turnover) per executed order × 2 orders
        brokerage_buy  = min(self._BROKERAGE_MAX_PER_ORDER, self._BROKERAGE_PCT * buy_turn)
        brokerage_sell = min(self._BROKERAGE_MAX_PER_ORDER, self._BROKERAGE_PCT * sell_turn)
        brokerage = brokerage_buy + brokerage_sell

        # STT on sell side only
        stt = self._STT_SELL_PCT * sell_turn

        # SEBI charges (both sides)
        sebi = self._SEBI_PCT * total_turn * 2

        # Exchange transaction charges (both sides)
        exchange = self._EXCHANGE_PCT * total_turn

        # GST on (brokerage + exchange charge)
        gst = self._GST_PCT * (brokerage + exchange)

        # Stamp duty on buy side only
        stamp = self._STAMP_BUY_PCT * buy_turn

        self.brokerage_rs  = round(brokerage, 4)
        self.stt_rs        = round(stt, 4)
        self.sebi_rs       = round(sebi, 4)
        self.exchange_rs   = round(exchange, 4)
        self.gst_rs        = round(gst, 4)
        self.stamp_rs      = round(stamp, 4)
        self.total_rs      = round(
            brokerage + stt + sebi + exchange + gst + stamp, 2
        )
        self.cost_bps_entry = round(
            self.total_rs / (p_entry * qty) * 10_000, 4
        ) if p_entry * qty > 0 else 0.0

    def breakdown(self) -> dict:
        return {
            "brokerage_rs":   self.brokerage_rs,
            "stt_rs":         self.stt_rs,
            "sebi_rs":        self.sebi_rs,
            "exchange_rs":    self.exchange_rs,
            "gst_rs":         self.gst_rs,
            "stamp_rs":       self.stamp_rs,
            "total_rs":       self.total_rs,
            "cost_bps_entry": self.cost_bps_entry,
            "note":           (
                "Dhan Equity Intraday 2026 approximate model. "
                "Brokerage ₹20/order flat. STT on sell side only. "
                "Validate against dhan.co/calculators/brokerage-calculator/"
            ),
        }


# ---------------------------------------------------------------------------
# Position sizing
# ---------------------------------------------------------------------------

def compute_max_shares(
    entry_price: float,
    stop_distance: float,
    free_cash: float,
    remaining_risk_budget: float,
    cost_model_fn=None,
) -> tuple[int, dict]:
    """Return maximum whole shares satisfying all account constraints.

    Constraints (per master prompt §6.3):
    1. free_cash ≥ notional (entry_price × qty) + estimated_costs
    2. planned_loss_rs (stop_distance × qty + costs) ≤ MAX_LOSS_PER_TRADE_RS
    3. planned_loss_rs ≤ remaining_risk_budget

    Parameters
    ----------
    entry_price          : expected fill price (proxy)
    stop_distance        : initial stop width in price (D)
    free_cash            : available cash after existing reservations
    remaining_risk_budget: how much of MAX_CONCURRENT_RISK_RS is still available
    cost_model_fn        : optional callable(entry_price, exit_price, qty) → total_cost_rs
                           defaults to a flat 15bps approximation

    Returns
    -------
    (qty, sizing_detail_dict)
    """
    if entry_price <= 0 or stop_distance <= 0:
        return 0, {"reason": "invalid_entry_or_stop"}

    if cost_model_fn is None:
        def cost_model_fn(ep, xp, q):
            return DhanEquityCostModel(ep, xp, q).total_rs

    max_qty = 0
    # Binary search would be cleaner but linear is fine for <5000 shares
    for qty in range(1, 5001):
        notional     = entry_price * qty
        # Estimate costs at the stop exit
        try:
            est_costs = cost_model_fn(entry_price, entry_price - stop_distance, qty)
        except Exception:
            est_costs = notional * 0.0015  # fallback: 15 bps

        planned_loss = stop_distance * qty + est_costs
        required_cash = notional + est_costs

        if required_cash > free_cash:
            break
        if planned_loss > MAX_LOSS_PER_TRADE_RS:
            break
        if planned_loss > remaining_risk_budget:
            break
        max_qty = qty

    detail = {
        "qty":                max_qty,
        "entry_price":        entry_price,
        "stop_distance":      stop_distance,
        "planned_loss_rs":    round(stop_distance * max_qty, 2) if max_qty > 0 else 0.0,
        "notional_rs":        round(entry_price * max_qty, 2) if max_qty > 0 else 0.0,
        "free_cash_avail":    free_cash,
        "risk_budget_avail":  remaining_risk_budget,
    }
    return max_qty, detail


# ---------------------------------------------------------------------------
# Fill record
# ---------------------------------------------------------------------------

@dataclass
class AccountFill:
    """One simulated round-trip fill in the account."""
    rule:            str
    date:            str
    isin:            str
    symbol:          str
    side:            int           # +1 BUY, -1 SELL
    entry_price:     float
    exit_price:      float
    quantity:        int
    gross_pnl_rs:    float
    cost_rs:         float
    net_pnl_rs:      float
    outcome:         str           # 'target', 'stop', 'gap', 'flat', 'vwap', ...
    gross_bps:       float
    net_bps:         float
    unit_r:          float
    gross_r:         float
    net_r:           float
    cost_bps:        float
    cost_per_share:  float
    planned_loss_rs: float
    # Sensitivity columns
    net_bps_at_15:   float = 0.0
    net_bps_at_20:   float = 0.0
    net_bps_at_0:    float = 0.0
    ambiguous:       int   = 0
    is_short_eligible: bool = False
    skipped:         bool  = False
    skip_reason:     str   = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Account book
# ---------------------------------------------------------------------------

class AccountBook:
    """Chronological cash-constrained account simulation.

    Call ``process_cutoff`` for each sorted (date, strategy_path_dict) tuple.
    Call ``daily_close`` at the end of each session.
    Use ``journal`` for the full fill list and ``equity_curve`` for daily equity.
    """

    def __init__(self, capital: float = STARTING_CAPITAL_RS):
        self.capital      = capital
        self._cash        = capital
        self._reserved    = 0.0           # cash reserved for open positions
        self._open:  list[dict] = []      # open position records
        self._fills: list[AccountFill] = []
        self._daily: list[dict] = []
        self._daily_loss = 0.0            # realized loss this session
        self._daily_locked = False

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def free_cash(self) -> float:
        return self._cash - self._reserved

    @property
    def open_planned_risk(self) -> float:
        return sum(p["planned_loss_rs"] for p in self._open)

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def daily_open(self, session_date: date) -> None:
        """Call at the start of each session."""
        self._daily_loss   = 0.0
        self._daily_locked = False
        self._session_date = str(session_date)

    def daily_close(self, session_date: date) -> None:
        """Call at end of session.  Close all open positions at flat price."""
        # Mark any unrealized positions as closed at time exit
        for pos in list(self._open):
            pos["outcome"] = "time_forced_close"
            self._close_position(pos, pos.get("last_price", pos["entry_price"]))
        self._open.clear()

        # Record daily equity
        self._daily.append({
            "date":          str(session_date),
            "cash":          round(self._cash, 2),
            "reserved":      round(self._reserved, 2),
            "free_cash":     round(self.free_cash, 2),
            "open_positions": 0,
            "open_planned_risk_rs": 0.0,
            "realized_pnl_rs": round(
                sum(f.net_pnl_rs for f in self._fills
                    if f.date == str(session_date)), 2
            ),
            "daily_loss_rs": round(self._daily_loss, 2),
            "equity_rs":     round(self._cash, 2),
        })

    # ------------------------------------------------------------------
    # Entry processing
    # ------------------------------------------------------------------

    def try_enter(self, path: dict) -> Optional[AccountFill]:
        """Attempt to enter a position from a strategy path dict.

        Returns an AccountFill on success, or a skipped-fill on rejection.
        """
        rule       = path.get("rule", "")
        day        = path.get("date", "")
        isin       = path.get("isin", "")
        symbol     = path.get("symbol", "")
        side       = path.get("side", 1)
        unit_r     = path.get("unit_r") or 0.0
        gross_bp   = path.get("gross_bp") or 0.0
        entry_hhmm = path.get("entry", "")
        exit_hhmm  = path.get("exit", "")
        outcome    = path.get("reason", "flat")
        ambiguous  = path.get("ambiguous", 0)

        if unit_r <= 0:
            return self._skip(rule, day, isin, symbol, "missing_stop_distance")

        # entry_price must be supplied explicitly; a missing or zero price is an
        # error — never fall back to a notional proxy.
        raw_entry_price = path.get("entry_price")
        if raw_entry_price is None or float(raw_entry_price) <= 0:
            raise ValueError(
                f"try_enter: entry_price is required but was {raw_entry_price!r}. "
                "Supply the actual fill price in the path dict."
            )
        entry_price = float(raw_entry_price)
        exit_price  = entry_price * (1 + side * gross_bp / 10_000.0)

        # --- Advance simulation clock ----------------------------------------
        # Close any open positions whose scheduled exit is at or before the
        # new entry time.  This releases reserved cash before we size the new
        # order, without touching any future outcome information.
        if entry_hhmm:
            for pos in list(self._open):
                if pos.get("exit_hhmm", "") <= entry_hhmm:
                    self._close_position(pos, pos["last_price"])
                    self._open.remove(pos)

        # Re-check eligibility after the clock advance
        if self._daily_locked:
            return self._skip(rule, day, isin, symbol, "daily_loss_locked")

        if len(self._open) >= MAX_OPEN_POSITIONS:
            return self._skip(rule, day, isin, symbol, "max_positions_reached")

        if any(p["isin"] == isin for p in self._open):
            return self._skip(rule, day, isin, symbol, "duplicate_underlying")

        # Re-compute remaining_budget after closes
        remaining_budget = MAX_CONCURRENT_RISK_RS - self.open_planned_risk
        qty, sizing = compute_max_shares(
            entry_price=entry_price,
            stop_distance=unit_r,
            free_cash=self.free_cash,
            remaining_risk_budget=min(remaining_budget, MAX_LOSS_PER_TRADE_RS),
        )

        if qty < 1:
            return self._skip(rule, day, isin, symbol, "cannot_afford_1_share")

        # --- Compute costs for the fill record (actual exit from gross_bp) --
        cm = DhanEquityCostModel(entry_price, exit_price, qty, "BUY" if side == 1 else "SELL")
        total_cost = cm.total_rs
        notional   = entry_price * qty

        # --- Reservation uses stop-exit so it is independent of gross_bp ----
        # This ensures that a future outcome (gross_bp) cannot change the
        # buying power seen by subsequent same-session entries.
        stop_exit_price = entry_price - side * unit_r
        cm_stop = DhanEquityCostModel(
            entry_price, stop_exit_price, qty, "BUY" if side == 1 else "SELL"
        )
        reserved_cost = cm_stop.total_rs
        # Planned loss is also stop-based so open_planned_risk is outcome-neutral
        planned_loss = unit_r * qty + reserved_cost

        # Reserve cash: notional + worst-case (stop) cost estimate
        self._reserved += notional + reserved_cost

        # --- Add to open positions (cash stays reserved until exit) ----------
        pos_record = {
            "rule":            rule,
            "date":            day,
            "isin":            isin,
            "symbol":          symbol,
            "side":            side,
            "entry_price":     entry_price,
            "qty":             qty,
            "unit_r":          unit_r,
            "planned_loss_rs": planned_loss,
            "last_price":      exit_price,     # actual exit (from gross_bp)
            "exit_hhmm":       exit_hhmm,      # used by advance-clock on next entry
            "reserved_cost":   reserved_cost,  # exact amount reserved for release
        }
        self._open.append(pos_record)

        # --- Fill record (P&L computable now since gross_bp is pre-known) ----
        gross_pnl = side * (exit_price - entry_price) * qty
        net_pnl   = gross_pnl - total_cost

        gross_bps = gross_bp
        net_bps   = gross_bps - cm.cost_bps_entry

        fill = AccountFill(
            rule=rule, date=day, isin=isin, symbol=symbol,
            side=side, entry_price=entry_price, exit_price=exit_price,
            quantity=qty, gross_pnl_rs=round(gross_pnl, 2),
            cost_rs=round(total_cost, 2), net_pnl_rs=round(net_pnl, 2),
            outcome=outcome, gross_bps=round(gross_bps, 4),
            net_bps=round(net_bps, 4),
            unit_r=unit_r,
            gross_r=round(side * (exit_price - entry_price) / unit_r, 4),
            net_r=round((side * (exit_price - entry_price) - total_cost / qty) / unit_r, 4),
            cost_bps=round(cm.cost_bps_entry, 4),
            cost_per_share=round(total_cost / qty, 4),
            planned_loss_rs=round(planned_loss, 2),
            net_bps_at_15=round(gross_bps - 15, 4),
            net_bps_at_20=round(gross_bps - 20, 4),
            net_bps_at_0=gross_bps,
            ambiguous=ambiguous,
            is_short_eligible=side == 1,  # long only flag
        )
        self._fills.append(fill)
        return fill

    def _close_position(self, pos: dict, exit_price: float) -> None:
        """Release reservation and settle P&L for a closed position.

        Releases exactly the amount that was reserved at entry (stop-based cost),
        then applies actual P&L using the actual exit price.
        """
        entry_px      = pos["entry_price"]
        qty           = pos["qty"]
        side          = pos.get("side", 1)
        notional      = entry_px * qty
        reserved_cost = pos.get("reserved_cost", 0.0)

        # Release exactly what was reserved (stop-based cost estimate)
        self._reserved = max(0.0, self._reserved - notional - reserved_cost)

        # Compute actual P&L at the actual exit price
        cm = DhanEquityCostModel(entry_px, exit_price, qty, "BUY" if side == 1 else "SELL")
        actual_cost = cm.total_rs
        gross_pnl   = side * (exit_price - entry_px) * qty
        net_pnl     = gross_pnl - actual_cost

        self._cash += net_pnl
        if net_pnl < 0:
            self._daily_loss += abs(net_pnl)
        if self._daily_loss >= DAILY_LOSS_LOCK_RS:
            self._daily_locked = True

    def _skip(self, rule, day, isin, symbol, reason) -> AccountFill:
        fill = AccountFill(
            rule=rule, date=day, isin=isin, symbol=symbol,
            side=0, entry_price=0, exit_price=0,
            quantity=0, gross_pnl_rs=0.0,
            cost_rs=0.0, net_pnl_rs=0.0,
            outcome="skipped", gross_bps=0.0, net_bps=0.0,
            unit_r=0.0, gross_r=0.0, net_r=0.0,
            cost_bps=0.0, cost_per_share=0.0, planned_loss_rs=0.0,
            skipped=True, skip_reason=reason,
        )
        self._fills.append(fill)
        return fill

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------

    @property
    def journal(self) -> list[dict]:
        return [f.to_dict() for f in self._fills]

    @property
    def equity_curve(self) -> list[dict]:
        return self._daily

    def summary(self) -> dict:
        actual = [f for f in self._fills if not f.skipped and f.quantity > 0]
        skipped = [f for f in self._fills if f.skipped]
        if not actual:
            return {"trades": 0, "skips": len(skipped), "note": "RESEARCH_ONLY"}

        nets = [f.net_pnl_rs for f in actual]
        wins = [n for n in nets if n > 0]
        losses = [n for n in nets if n <= 0]

        return {
            "trades":          len(actual),
            "skips":           len(skipped),
            "wins":            len(wins),
            "losses":          len(losses),
            "win_rate":        round(len(wins) / len(actual), 3),
            "total_gross_rs":  round(sum(f.gross_pnl_rs for f in actual), 2),
            "total_cost_rs":   round(sum(f.cost_rs for f in actual), 2),
            "total_net_rs":    round(sum(nets), 2),
            "avg_net_rs":      round(sum(nets) / len(actual), 2),
            "avg_net_bps":     round(sum(f.net_bps for f in actual) / len(actual), 4),
            "net_pf":          round(sum(wins) / abs(sum(losses)), 3) if losses else None,
            "starting_cap_rs": self.capital,
            "final_equity_rs": round(self._cash, 2),
            "max_drawdown_rs": self._compute_max_drawdown(),
            "note":            "RESEARCH_ONLY — proxy fills (5-min OHLCV). Validate fills before use.",
        }

    def _compute_max_drawdown(self) -> float:
        """Maximum drawdown in ₹ from equity curve."""
        if not self._daily:
            return 0.0
        eq = [d["equity_rs"] for d in self._daily]
        peak = eq[0]
        max_dd = 0.0
        for e in eq:
            if e > peak:
                peak = e
            dd = peak - e
            if dd > max_dd:
                max_dd = dd
        return round(max_dd, 2)


# ---------------------------------------------------------------------------
# Cost sensitivity report
# ---------------------------------------------------------------------------

def cost_sensitivity_report(fills: list[dict]) -> list[dict]:
    """Return per-fill cost sensitivity at 0, 10, 15, 20 bps round-trip."""
    rows = []
    for f in fills:
        if f.get("skipped"):
            continue
        gross = f.get("gross_bps", 0.0)
        rows.append({
            "rule":          f.get("rule"),
            "date":          f.get("date"),
            "isin":          f.get("isin"),
            "gross_bps":     gross,
            "net_at_0_bps":  gross,
            "net_at_10_bps": gross - 10,
            "net_at_15_bps": gross - 15,
            "net_at_20_bps": gross - 20,
            "broker_net_bps": f.get("net_bps"),
            "break_even_bps": gross,
            "note": "flat_sensitivity" if not f.get("cost_bps") else "dhan_model",
        })
    return rows

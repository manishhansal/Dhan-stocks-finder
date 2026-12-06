"""Live trading risk manager.

Completely independent of the paper trading risk controls.
Every live trade entry must pass all gates in this module before an order is submitted.

Risk is evaluated at multiple points:
1. System enable time (all configured limits validated)
2. Before every entry (all gates checked atomically)
3. After partial fills (exposure recalculated)
4. During position monitoring (ongoing checks)
5. Before emergency actions (validate before executing)

Design rules:
- Never auto-increase risk after a loss.
- Never use broker balance directly — only use the configured live allocation.
- Unrealized P&L is included in daily loss calculation.
- All rejected trades are logged with machine-readable reasons.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, date
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd

from .dhan_client import IST
from .live_config import LiveConfig
from .states import LiveRejectionReason

if TYPE_CHECKING:
    from .live_trader import LiveTrade


@dataclass
class RiskCheckResult:
    """Result of a risk gate evaluation."""
    allowed: bool
    rejection_reason: LiveRejectionReason | None = None
    details: dict = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.allowed

    @property
    def reason_str(self) -> str:
        return str(self.rejection_reason) if self.rejection_reason else ""


def _risk_ok() -> RiskCheckResult:
    return RiskCheckResult(allowed=True)


def _risk_reject(reason: LiveRejectionReason, **details) -> RiskCheckResult:
    return RiskCheckResult(allowed=False, rejection_reason=reason, details=details)


class LiveRiskManager:
    """Centralised risk control for live trading.

    Thread-safety: all public methods are safe to call from a single thread.
    For multi-threaded use, callers must hold an external lock.
    """

    def __init__(self, live_config: LiveConfig, reports_dir: Path, log=print):
        self.cfg = live_config
        self._reports_dir = reports_dir
        self._log = log

        # Running daily counters (reset at session start)
        self._daily_trades: int = 0
        self._daily_orders: int = 0
        self._daily_realized_pnl: float = 0.0
        self._daily_unrealized_pnl: float = 0.0
        self._session_date: str = ""

        # Paper-trade IDs already processed this session
        self._processed_paper_ids: set[str] = set()

        # Event log (in-memory buffer; flushed to disk on each event)
        self._events: list[dict] = []

    # ── Session lifecycle ────────────────────────────────────────────────────────

    def begin_session(self, session_date: str) -> None:
        """Reset daily counters for a new trading session."""
        self._session_date = session_date
        self._daily_trades = 0
        self._daily_orders = 0
        self._daily_realized_pnl = 0.0
        self._daily_unrealized_pnl = 0.0
        self._processed_paper_ids = set()

    def update_pnl(self, realized_pnl: float, unrealized_pnl: float) -> None:
        """Update running P&L totals (called by LiveTrader on each poll)."""
        self._daily_realized_pnl = realized_pnl
        self._daily_unrealized_pnl = unrealized_pnl

    def record_trade_opened(self, paper_trade_id: str) -> None:
        self._daily_trades += 1
        self._processed_paper_ids.add(paper_trade_id)

    def record_order_placed(self) -> None:
        self._daily_orders += 1

    def record_realized_pnl(self, net_pnl: float) -> None:
        self._daily_realized_pnl += net_pnl

    # ── Core eligibility gate ────────────────────────────────────────────────────

    def check_entry_eligible(
        self,
        paper_trade_id: str,
        signal_id: str,
        security_id: str,
        entry_px: float,
        lot_size: int,
        n_lots: int,
        stop_px: float,
        quote_age_s: float,
        spread_pct: float,
        available_funds: float,
        required_margin: float,
        open_live_positions: int,
        total_open_risk_rs: float,
        live_capital_deployed: float,
        live_trading_enabled: bool,
        is_emergency_stop: bool,
        is_reconciliation_blocked: bool,
        now: "pd.Timestamp",
    ) -> RiskCheckResult:
        """Run all entry eligibility gates. Returns the first failure (all-or-nothing).

        Call order is from most-critical to least-critical.
        """
        # 1. System state gates
        if not live_trading_enabled:
            return _risk_reject(LiveRejectionReason.LIVE_TRADING_DISABLED)

        if is_emergency_stop:
            return _risk_reject(LiveRejectionReason.EMERGENCY_STOP)

        if is_reconciliation_blocked:
            return _risk_reject(LiveRejectionReason.RECONCILIATION_REQUIRED)

        # 2. Session time gate
        now_time = now.time()
        if now_time >= self.cfg.last_entry_time:
            return _risk_reject(
                LiveRejectionReason.AFTER_ENTRY_CUTOFF,
                now_time=str(now_time),
                cutoff=str(self.cfg.last_entry_time),
            )

        # 3. Quote quality gates
        if quote_age_s > self.cfg.max_quote_age_s:
            return _risk_reject(
                LiveRejectionReason.STALE_QUOTE,
                quote_age_s=round(quote_age_s, 1),
                max_allowed=self.cfg.max_quote_age_s,
            )

        if spread_pct > self.cfg.max_spread_pct:
            return _risk_reject(
                LiveRejectionReason.EXCESSIVE_SPREAD,
                spread_pct=round(spread_pct, 2),
                max_allowed=self.cfg.max_spread_pct,
            )

        # 4. Duplicate prevention
        if paper_trade_id in self._processed_paper_ids:
            return _risk_reject(
                LiveRejectionReason.DUPLICATE_PAPER_TRADE,
                paper_trade_id=paper_trade_id,
            )

        # 5. Daily limits
        daily_total_pnl = (
            self._daily_realized_pnl
            + self.cfg.unrealized_loss_weight * min(0.0, self._daily_unrealized_pnl)
        )
        if daily_total_pnl <= -self.cfg.max_daily_loss_rs:
            return _risk_reject(
                LiveRejectionReason.DAILY_LOSS_LIMIT,
                daily_pnl=round(daily_total_pnl, 2),
                limit=-self.cfg.max_daily_loss_rs,
            )

        if self._daily_trades >= self.cfg.max_trades_per_day:
            return _risk_reject(
                LiveRejectionReason.MAX_POSITIONS_REACHED,
                daily_trades=self._daily_trades,
                max_trades=self.cfg.max_trades_per_day,
            )

        # 6. Position count gate
        if open_live_positions >= self.cfg.max_concurrent_positions:
            return _risk_reject(
                LiveRejectionReason.MAX_POSITIONS_REACHED,
                open_positions=open_live_positions,
                max_positions=self.cfg.max_concurrent_positions,
            )

        # 7. Capital gates
        trade_premium = entry_px * lot_size * n_lots
        if trade_premium > self.cfg.max_premium_per_trade_rs:
            return _risk_reject(
                LiveRejectionReason.INSUFFICIENT_CAPITAL,
                trade_premium=round(trade_premium, 2),
                max_premium=self.cfg.max_premium_per_trade_rs,
            )

        remaining_live_capacity = self.cfg.max_live_capital_rs - live_capital_deployed
        if trade_premium > remaining_live_capacity:
            return _risk_reject(
                LiveRejectionReason.INSUFFICIENT_CAPITAL,
                trade_premium=round(trade_premium, 2),
                remaining_capacity=round(remaining_live_capacity, 2),
            )

        # 8. Margin gate
        if required_margin > available_funds:
            return _risk_reject(
                LiveRejectionReason.INSUFFICIENT_MARGIN,
                required_margin=round(required_margin, 2),
                available_funds=round(available_funds, 2),
            )

        # 9. Per-trade risk gate
        planned_risk = abs(entry_px - stop_px) * lot_size * n_lots
        if planned_risk > self.cfg.max_risk_per_trade_rs:
            return _risk_reject(
                LiveRejectionReason.RISK_BUDGET_EXCEEDED,
                planned_risk=round(planned_risk, 2),
                max_risk=self.cfg.max_risk_per_trade_rs,
            )

        # 10. Aggregate risk gate
        if self.cfg.max_aggregate_risk_rs > 0:
            new_total_risk = total_open_risk_rs + planned_risk
            if new_total_risk > self.cfg.max_aggregate_risk_rs:
                return _risk_reject(
                    LiveRejectionReason.AGGREGATE_RISK_CAP,
                    total_risk_after=round(new_total_risk, 2),
                    max_aggregate=self.cfg.max_aggregate_risk_rs,
                )

        return _risk_ok()

    # ── Quantity sizing ─────────────────────────────────────────────────────────

    def calculate_live_lots(
        self,
        entry_px: float,
        stop_px: float,
        lot_size: int,
        paper_n_lots: int,
        available_funds: float,
        live_capital_deployed: float,
    ) -> tuple[int, str]:
        """Calculate the maximum lots we can safely place.

        Returns (n_lots, reason_if_zero).
        Result is always a valid non-negative integer.
        A result of 0 means the trade should be rejected.
        """
        if entry_px <= 0 or lot_size <= 0:
            return 0, "INVALID_ENTRY_PRICE"

        cost_per_lot = entry_px * lot_size
        risk_per_lot = abs(entry_px - stop_px) * lot_size

        # Method 1: by capital allocation
        remaining_capacity = self.cfg.max_live_capital_rs - live_capital_deployed
        lots_by_capital = int(min(
            self.cfg.max_premium_per_trade_rs,
            remaining_capacity,
        ) // cost_per_lot) if cost_per_lot > 0 else 0

        # Method 2: by risk budget
        lots_by_risk = int(self.cfg.max_risk_per_trade_rs // risk_per_lot) if risk_per_lot > 0 else lots_by_capital

        # Method 3: by available margin/funds
        lots_by_funds = int(available_funds // cost_per_lot) if cost_per_lot > 0 else 0

        # Method 4: by freeze quantity limit
        lots_by_freeze = self.cfg.freeze_quantity // lot_size

        # Method 5: by order quantity limit
        lots_by_max_qty = self.cfg.max_quantity_per_order // lot_size

        # Minimum of all constraints, capped by paper quantity
        n_lots = min(
            paper_n_lots,
            lots_by_capital,
            lots_by_risk,
            lots_by_funds,
            lots_by_freeze,
            lots_by_max_qty,
        )

        if n_lots <= 0:
            if cost_per_lot > self.cfg.max_premium_per_trade_rs:
                return 0, LiveRejectionReason.ZERO_LOTS_AFFORDABLE
            if cost_per_lot > remaining_capacity:
                return 0, LiveRejectionReason.INSUFFICIENT_CAPITAL
            if risk_per_lot > self.cfg.max_risk_per_trade_rs:
                return 0, LiveRejectionReason.RISK_BUDGET_EXCEEDED
            return 0, LiveRejectionReason.ZERO_LOTS_AFFORDABLE

        return max(1, n_lots), ""

    # ── Risk event logging ──────────────────────────────────────────────────────

    def log_rejection(
        self,
        paper_trade_id: str,
        signal_id: str,
        reason: LiveRejectionReason,
        details: dict,
        now: "pd.Timestamp",
    ) -> None:
        """Write a rejection event to the JSONL risk log."""
        event = {
            "schema_version"  : "1.0",
            "event_id"        : str(uuid.uuid4()),
            "event_type"      : "ENTRY_REJECTED",
            "timestamp_ist"   : now.isoformat(),
            "timestamp_utc"   : now.tz_convert("UTC").isoformat(),
            "session_date"    : now.strftime("%Y-%m-%d"),
            "paper_trade_id"  : paper_trade_id,
            "signal_id"       : signal_id,
            "rejection_reason": str(reason),
            "details"         : details,
        }
        self._write_event(event, now)
        self._log(f"  ⛔ LIVE REJECT [{reason}] paper_trade={paper_trade_id[:8]}")

    def log_risk_event(
        self,
        event_type: str,
        details: dict,
        now: "pd.Timestamp",
        paper_trade_id: str = "",
    ) -> None:
        """Write a risk event to the JSONL log."""
        event = {
            "schema_version": "1.0",
            "event_id"      : str(uuid.uuid4()),
            "event_type"    : event_type,
            "timestamp_ist" : now.isoformat(),
            "timestamp_utc" : now.tz_convert("UTC").isoformat(),
            "session_date"  : now.strftime("%Y-%m-%d"),
            "paper_trade_id": paper_trade_id,
            "details"       : details,
        }
        self._write_event(event, now)

    def _write_event(self, event: dict, now: "pd.Timestamp") -> None:
        """Append an event to the daily risk-events JSONL file."""
        try:
            day = now.strftime("%Y-%m-%d")
            year = now.strftime("%Y")
            month = now.strftime("%m")
            path = (
                self._reports_dir
                / year / month / day
                / "risk-events.jsonl"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(event, default=str) + "\n")
        except OSError:
            pass  # risk logging failure must never block trading

    # ── Status ──────────────────────────────────────────────────────────────────

    def daily_summary(self) -> dict:
        """Return current daily risk metrics for the dashboard."""
        daily_total_pnl = (
            self._daily_realized_pnl
            + self.cfg.unrealized_loss_weight * min(0.0, self._daily_unrealized_pnl)
        )
        return {
            "session_date"           : self._session_date,
            "daily_realized_pnl_rs"  : round(self._daily_realized_pnl, 2),
            "daily_unrealized_pnl_rs": round(self._daily_unrealized_pnl, 2),
            "daily_total_pnl_rs"     : round(daily_total_pnl, 2),
            "daily_loss_limit_rs"    : -self.cfg.max_daily_loss_rs,
            "daily_limit_active"     : daily_total_pnl <= -self.cfg.max_daily_loss_rs,
            "daily_trades"           : self._daily_trades,
            "daily_orders"           : self._daily_orders,
            "max_trades_per_day"     : self.cfg.max_trades_per_day,
            "max_orders_per_day"     : self.cfg.max_orders_per_day,
            "max_concurrent"         : self.cfg.max_concurrent_positions,
            "max_risk_per_trade_rs"  : self.cfg.max_risk_per_trade_rs,
            "max_aggregate_risk_rs"  : self.cfg.max_aggregate_risk_rs,
            "max_live_capital_rs"    : self.cfg.max_live_capital_rs,
            "max_premium_per_trade_rs": self.cfg.max_premium_per_trade_rs,
        }

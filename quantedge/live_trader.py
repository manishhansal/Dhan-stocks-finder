"""Live trading command queue processor and session lifecycle integration.

This module provides the command queue processor that live_trader exposes
so run_live can bridge dashboard control actions to the LiveTrader instance.
The command queue is a JSONL file written by dashboard.do_POST().
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, TYPE_CHECKING

import pandas as pd

from .dhan_client import IST, DhanAuthError, DhanError
from .dhan_trading_client import DhanTradingClient, FundLimits, BrokerPosition
from .live_config import LiveConfig
from .live_execution import LiveOrderManager, OrderRecord
from .live_risk import LiveRiskManager, RiskCheckResult
from .states import (
    LiveOrderState, LiveTradeState, ReconciliationState,
    LiveTradingStatus, LiveRejectionReason,
    ReconciliationGateState, FundDataState,
)

if TYPE_CHECKING:
    from .papertrader import PaperPosition


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz=IST)


# ── Live trade record ────────────────────────────────────────────────────────────

@dataclass
class LiveTrade:
    """Complete lifecycle record for one live trade (mirrored from one paper trade)."""

    # Identity
    live_trade_id: str
    paper_trade_id: str
    signal_id: str
    strategy_version: str
    git_commit_sha: str

    # Instrument
    security_id: str
    exchange_segment: str
    trading_symbol: str
    underlying: str
    option_type: str            # "CE" or "PE"
    expiry: str
    strike: float
    lot_size: int

    # Entry
    entry_order_record_id: str = ""
    entry_correlation_id: str = ""
    entry_requested_qty: int = 0
    entry_filled_qty: int = 0
    entry_avg_fill_price: float = 0.0
    entry_order_state: LiveOrderState = LiveOrderState.CREATED
    entry_order_id: str = ""         # Dhan order ID

    # Exit
    exit_order_record_ids: list[str] = field(default_factory=list)
    exit_requested_qty: int = 0
    exit_filled_qty: int = 0
    exit_avg_fill_price: float = 0.0

    # Paper comparison (for performance analytics)
    paper_entry_price: float = 0.0
    paper_exit_price: float = 0.0
    paper_quantity: int = 0
    paper_entry_time: str = ""
    paper_exit_time: str = ""
    paper_exit_reason: str = ""

    # Live timestamps
    live_entry_time: str = ""
    live_exit_time: str = ""
    live_entry_time_intended: str = ""  # when mirror was attempted

    # State
    execution_status: LiveTradeState = LiveTradeState.PENDING_ENTRY
    reconciliation_status: ReconciliationState = ReconciliationState.NOT_CHECKED
    rejection_reason: str = ""

    # Risk at entry
    planned_risk_rs: float = 0.0
    stop_px: float = 0.0
    target_px: float = 0.0

    # P&L (live-specific, filled in on close)
    live_gross_pnl: float = 0.0
    brokerage_rs: float = 0.0
    stt_rs: float = 0.0
    exchange_charges_rs: float = 0.0
    sebi_charges_rs: float = 0.0
    gst_rs: float = 0.0
    stamp_duty_rs: float = 0.0
    total_charges_rs: float = 0.0
    live_net_pnl: float = 0.0

    # Session
    session_date: str = ""

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        d["execution_status"] = str(self.execution_status)
        d["reconciliation_status"] = str(self.reconciliation_status)
        d["entry_order_state"] = str(self.entry_order_state)
        # Include computed properties for dashboard and serialisation
        d["current_live_qty"] = self.current_live_qty
        d["entry_slippage"] = self.entry_slippage
        d["exit_slippage"] = self.exit_slippage
        return d

    @property
    def is_open(self) -> bool:
        return self.execution_status in (
            LiveTradeState.OPEN, LiveTradeState.PARTIALLY_EXITED, LiveTradeState.EXIT_PENDING
        )

    @property
    def is_closed(self) -> bool:
        return self.execution_status == LiveTradeState.CLOSED

    @property
    def is_failed(self) -> bool:
        return self.execution_status == LiveTradeState.FAILED

    @property
    def current_live_qty(self) -> int:
        """Net quantity currently open at the broker."""
        return max(0, self.entry_filled_qty - self.exit_filled_qty)

    @property
    def entry_slippage(self) -> float:
        """Entry slippage vs paper price. Positive = worse than paper."""
        if self.paper_entry_price <= 0 or self.entry_avg_fill_price <= 0:
            return 0.0
        return round(self.entry_avg_fill_price - self.paper_entry_price, 2)

    @property
    def exit_slippage(self) -> float:
        """Exit slippage vs paper price. Positive = worse than paper."""
        if self.paper_exit_price <= 0 or self.exit_avg_fill_price <= 0:
            return 0.0
        return round(self.paper_exit_price - self.exit_avg_fill_price, 2)

    def unrealized_pnl(self, current_ltp: float) -> float:
        if self.entry_avg_fill_price <= 0 or self.current_live_qty <= 0:
            return 0.0
        return round((current_ltp - self.entry_avg_fill_price) * self.current_live_qty, 2)


# ── Live Trader ──────────────────────────────────────────────────────────────────

class LiveTrader:
    """Paper-to-live trade mirroring engine.

    Usage in the main live loop:
        trader = LiveTrader(trading_client, live_config, out_dir)
        trader.start_session(now)
        # Register as callback with PaperTrader:
        paper.on_trade_opened = trader.on_paper_trade_opened
        paper.on_trade_closed = trader.on_paper_trade_closed
        # On each poll:
        trader.on_poll(now, ltp_cache)
        # On session end:
        trader.close_session(now)
    """

    def __init__(
        self,
        trading_client: DhanTradingClient,
        live_config: LiveConfig,
        out_dir: Path,
        strategy_version: str = "v2.1",
        git_sha: str = "unknown",
        log: Callable = print,
    ):
        self._client = trading_client
        self._cfg = live_config
        self._out_dir = out_dir
        self._strategy_version = strategy_version
        self._git_sha = git_sha
        self._log = log

        # Reports directory
        self._reports_dir = self._get_reports_dir()

        # Sub-components
        self._risk = LiveRiskManager(live_config, self._reports_dir, log)
        self._order_mgr = LiveOrderManager(
            trading_client, live_config, self._reports_dir, log
        )

        # Live trade ledger: paper_trade_id → LiveTrade
        self._live_trades: dict[str, LiveTrade] = {}

        # LTP cache: security_id → latest LTP (updated by on_poll)
        self._ltp_cache: dict[str, float] = {}
        # Timestamps for each received LTP — used to compute quote_age_s for live entries
        self._ltp_timestamps: dict[str, pd.Timestamp] = {}

        # Funds (refreshed periodically)
        self._funds: FundLimits | None = None
        self._funds_refreshed_at: pd.Timestamp | None = None

        # Trading status
        self._status: LiveTradingStatus = LiveTradingStatus.DISABLED
        # Reconciliation entry gate: auto-resolving overlay that blocks new entries
        # when periodic reconciliation finds unresolved mismatches.  Stored as a
        # typed enum instead of a plain bool so the state machine is self-documenting.
        self._recon_gate: ReconciliationGateState = ReconciliationGateState.CLEAR
        self._session_date: str = ""

        # Order update WebSocket feed (optional — REST polling is the fallback)
        self._order_update_feed = None

        # Persist the status immediately on startup (must be DISABLED by default)
        self._persist_state()

    def _get_reports_dir(self) -> Path:
        if self._cfg.reports_base_dir:
            return Path(self._cfg.reports_base_dir)
        # Use out_dir / "live-trading" to keep everything within the same directory tree.
        # This ensures test isolation when out_dir is a temp directory.
        return self._out_dir / "live-trading-reports"

    # ── Order Update WebSocket integration (Section 10.2G) ──────────────────────

    def start_order_update_feed(self, client_id: str, access_token: str) -> bool:
        """Start the Dhan Order Update WebSocket feed.

        Returns True if started, False if the websockets package is unavailable.
        REST polling remains active as fallback regardless.
        """
        try:
            from .live_order_update import OrderUpdateFeed, OrderUpdateFeedUnavailableError
            feed = OrderUpdateFeed(client_id, access_token, log=self._log)
            feed.set_callback(self.on_order_update_event)
            feed.start()
            self._order_update_feed = feed
            self._log("  ✓ Order Update WebSocket feed started")
            return True
        except Exception as e:
            self._log(f"  ! Order Update feed unavailable ({e}) — using REST polling only")
            return False

    def on_order_update_event(self, event: dict) -> None:
        """Handle a real-time order status event from the Order Update WebSocket.

        Called by OrderUpdateFeed on each received message.
        IMPORTANT: REST reconciliation remains the source of truth.
        This callback only triggers fast fill notification.
        """
        if not isinstance(event, dict):
            return

        order_id      = str(event.get("orderId", ""))
        correlation_id = str(event.get("correlationId", "") or "")
        order_status  = str(event.get("orderStatus", "")).upper()
        filled_qty    = int(event.get("filledQty", 0) or 0)
        pending_qty   = int(event.get("pendingQty", 0) or 0)
        avg_price     = float(event.get("averageTradedPrice", 0) or 0)

        if not order_id and not correlation_id:
            return

        # Find the matching order record
        order = None
        for o in self._order_mgr.all_active_orders():
            if o.broker_order_id == order_id:
                order = o
                break
            if o.correlation_id == correlation_id:
                order = o
                break

        if order is None:
            return

        # Map Dhan status to our internal order state
        from .dhan_trading_client import (
            ORDER_STATUS_TRADED, ORDER_STATUS_PARTIAL,
            ORDER_STATUS_PENDING, ORDER_STATUS_REJECTED,
            ORDER_STATUS_CANCELLED, ORDER_STATUS_EXPIRED,
        )
        status_map = {
            "TRADED"   : LiveOrderState.FILLED,
            "PARTIAL"  : LiveOrderState.PARTIALLY_FILLED,
            "PENDING"  : LiveOrderState.PENDING,
            "TRANSIT"  : LiveOrderState.PENDING,
            "REJECTED" : LiveOrderState.REJECTED,
            "CANCELLED": LiveOrderState.CANCELLED,
            "EXPIRED"  : LiveOrderState.EXPIRED,
        }
        new_state = status_map.get(order_status)
        if new_state is None or order.state == new_state:
            return

        old_state = order.state
        order.state = new_state
        if filled_qty > 0:
            order.filled_qty = filled_qty
            order.pending_qty = pending_qty
        if avg_price > 0:
            order.avg_fill_price = avg_price

        now = _now()
        self._order_mgr._write_order_event(order, f"WS_{order_status}", now)

        # Sync the containing live trade
        self._sync_order_to_trade(order, now)
        self._log(
            f"  ⚡ ORDER UPDATE (WS): {order_id} {old_state}→{new_state} "
            f"filled={filled_qty} avg={avg_price:.2f}"
        )

    # ── Session management ───────────────────────────────────────────────────────

    def start_session(self, now: pd.Timestamp) -> None:
        """Call at the start of each trading session. Resets daily counters."""
        self._session_date = now.strftime("%Y-%m-%d")
        self._risk.begin_session(self._session_date)
        self._reports_dir.mkdir(parents=True, exist_ok=True)
        self._load_state()
        self._log(
            f"  LiveTrader session started {self._session_date} "
            f"| status={self._status}"
        )
        self._persist_state()   # write session_date to disk immediately

    def close_session(self, now: pd.Timestamp) -> None:
        """Call at session end. Writes summary and disables new entries."""
        # Do NOT auto-disable live trading — that persists on disk and requires user action.
        # Just log and write session summary.
        open_count = sum(1 for t in self._live_trades.values() if t.is_open)
        self._log(
            f"  LiveTrader session closed | open_positions={open_count}"
        )
        self._write_session_summary(now)
        self._persist_state()

    # ── Status control ───────────────────────────────────────────────────────────

    def enable(self, now: pd.Timestamp) -> tuple[bool, str]:
        """Enable live trading after all pre-flight checks pass.

        Returns (success, message).
        """
        if self._status == LiveTradingStatus.ENABLED:
            return True, "Already enabled"

        self._status = LiveTradingStatus.STARTING
        self._persist_state()

        # Pre-flight checks
        ok, msg = self._client.verify_connection()
        if not ok:
            self._status = LiveTradingStatus.DISABLED
            self._persist_state()
            return False, f"Dhan connection failed: {msg}"

        try:
            self._funds = self._client.get_fund_limits()
            self._funds_refreshed_at = now
        except (DhanAuthError, DhanError) as e:
            self._status = LiveTradingStatus.DISABLED
            self._persist_state()
            return False, f"Fund limit fetch failed: {e}"

        # Validate config
        errors = self._cfg.validate()
        if errors:
            self._status = LiveTradingStatus.DISABLED
            self._persist_state()
            return False, f"Config invalid: {'; '.join(errors)}"

        # Validate capital allocation
        balance = self._funds.available_balance if self._funds else 0.0
        if self._cfg.max_live_capital_rs > balance:
            self._status = LiveTradingStatus.DISABLED
            self._persist_state()
            return False, (
                f"max_live_capital_rs (₹{self._cfg.max_live_capital_rs:,.0f}) "
                f"exceeds available broker balance (₹{balance:,.0f})"
            )

        self._status = LiveTradingStatus.ENABLED
        self._recon_gate = ReconciliationGateState.CLEAR
        self._persist_state()
        self._risk.log_risk_event("LIVE_TRADING_ENABLED", {
            "available_balance": balance,
            "max_live_capital": self._cfg.max_live_capital_rs,
        }, now)
        self._log(f"  ✅ LIVE TRADING ENABLED | balance=₹{balance:,.0f}")
        return True, "Live trading enabled"

    def disable(self, now: pd.Timestamp, reason: str = "USER_REQUEST") -> None:
        """Disable new live entries. Existing positions remain monitored."""
        if self._status in (LiveTradingStatus.DISABLED,):
            return
        self._status = LiveTradingStatus.STOPPING
        self._persist_state()
        # Cancel any pending entry orders (not exit orders)
        self._cancel_pending_entries(now)
        self._status = LiveTradingStatus.DISABLED
        self._persist_state()
        self._risk.log_risk_event("LIVE_TRADING_DISABLED", {"reason": reason}, now)
        open_count = sum(1 for t in self._live_trades.values() if t.is_open)
        self._log(
            f"  ⏸  LIVE TRADING DISABLED | reason={reason} | "
            f"open_positions={open_count} (still monitored)"
        )

    def emergency_stop(self, now: pd.Timestamp, square_off: bool = False) -> dict:
        """Activate emergency stop.

        Args:
            square_off: If True, attempt to submit exit orders for all open positions.
                        This does NOT guarantee fills. User must verify broker positions.

        Returns a summary of actions taken.
        """
        self._status = LiveTradingStatus.EMERGENCY_STOP
        self._persist_state()
        self._risk.log_risk_event("EMERGENCY_STOP_ACTIVATED", {
            "square_off_requested": square_off,
        }, now)

        summary = {
            "emergency_stop_activated": True,
            "timestamp": now.isoformat(),
            "entries_blocked": True,
            "pending_entries_cancelled": 0,
            "square_off_attempted": square_off,
            "exit_orders_submitted": 0,
            "open_positions": [],
            "warning": (
                "EMERGENCY STOP activated. This does NOT guarantee order execution "
                "or position closure. Verify open positions at your Dhan dashboard."
            ),
        }

        # Cancel all pending entry orders
        cancelled = self._cancel_pending_entries(now)
        summary["pending_entries_cancelled"] = cancelled

        if square_off:
            exits = self._submit_emergency_exits(now)
            summary["exit_orders_submitted"] = exits

        # List all open positions for the dashboard
        for lt in self._live_trades.values():
            if lt.is_open:
                summary["open_positions"].append({
                    "live_trade_id" : lt.live_trade_id,
                    "paper_trade_id": lt.paper_trade_id,
                    "symbol"        : lt.trading_symbol,
                    "qty"           : lt.current_live_qty,
                    "status"        : str(lt.execution_status),
                })

        self._log(
            f"  🚨 EMERGENCY STOP ACTIVATED | cancelled_entries={cancelled} | "
            f"open_positions={len(summary['open_positions'])}"
        )
        return summary

    def reset_emergency_stop(self, now: pd.Timestamp) -> None:
        """Reset emergency stop. Must re-enable live trading explicitly after this."""
        self._status = LiveTradingStatus.DISABLED
        self._persist_state()
        self._risk.log_risk_event("EMERGENCY_STOP_RESET", {}, now)

    # ── Paper trade callbacks ────────────────────────────────────────────────────

    def on_paper_trade_opened(self, pos: "PaperPosition", now: pd.Timestamp) -> None:
        """Called by PaperTrader when a paper position is opened.

        This is the ONLY entry point for new live trades.
        """
        if pos.trade_id in self._live_trades:
            # Already processed (duplicate event)
            return

        # Pre-filter: live trading must be enabled
        if self._status != LiveTradingStatus.ENABLED:
            self._log(
                f"  ↩  LIVE SKIP: {pos.symbol} paper_id={pos.trade_id[:8]} "
                f"| live_status={self._status}"
            )
            return

        # Attempt to mirror the paper trade
        self._mirror_paper_open(pos, now)

    def on_paper_trade_closed(self, pos: "PaperPosition", now: pd.Timestamp) -> None:
        """Called by PaperTrader when a paper position is closed."""
        live_trade = self._live_trades.get(pos.trade_id)
        if live_trade is None:
            return  # No live trade for this paper trade (was rejected)

        if not live_trade.is_open:
            return  # Already closed or failed

        # Mirror the exit
        self._mirror_paper_close(live_trade, pos, now)

    def on_paper_stop_changed(
        self,
        pos: "PaperPosition",
        new_stop_px: float,
        now: pd.Timestamp,
    ) -> None:
        """Called when the paper trade's stop-loss changes (trail activation/ratchet)."""
        live_trade = self._live_trades.get(pos.trade_id)
        if live_trade is None or not live_trade.is_open:
            return
        # Update the live trade's stop level for P&L calculation
        old_stop = live_trade.stop_px
        live_trade.stop_px = new_stop_px
        self._write_trade_event(live_trade, "STOP_CHANGED", now,
                                extra={"old_stop": old_stop, "new_stop": new_stop_px})

    # ── Poll cycle ───────────────────────────────────────────────────────────────

    def on_poll(self, now: pd.Timestamp, ltp_cache: dict[str, float]) -> None:
        """Called on every market data poll cycle.

        1. Update LTP cache with timestamps (for quote_age_s computation)
        2. Poll active order statuses
        3. Update live P&L totals
        4. Check session cutoff (square-off time)
        """
        for sid, price in ltp_cache.items():
            self._ltp_cache[sid] = price
            self._ltp_timestamps[sid] = now   # record when each quote was received

        # Refresh funds periodically (every 60s during market hours)
        if self._fund_data_state(now) != FundDataState.FRESH:
            self._refresh_funds(now)

        # Poll active orders
        for order in self._order_mgr.all_active_orders():
            changed = self._order_mgr.poll_order_status(order)
            if changed:
                self._sync_order_to_trade(order, now)

        # Update P&L
        realized, unrealized = self._calculate_pnl()
        self._risk.update_pnl(realized, unrealized)

        # Session-end check
        if now.time() >= self._cfg.square_off_time:
            self._check_session_squareoff(now)

    # ── Internal: mirroring logic ────────────────────────────────────────────────

    def _mirror_paper_open(self, pos: "PaperPosition", now: pd.Timestamp) -> None:
        """Attempt to open a live position mirroring a paper trade."""
        # Determine option type
        option_type = "CE" if pos.side == "LONG" else "PE"

        # Get quote quality info (from LTP cache)
        ask_px = self._ltp_cache.get(pos.security_id, 0.0)
        if ask_px <= 0:
            ask_px = pos.entry_px  # fallback to paper entry

        # Compute actual quote age from the LTP timestamp.
        # _ltp_timestamps records when each price was last received by on_poll.
        received_at = self._ltp_timestamps.get(pos.security_id)
        if received_at is not None:
            quote_age_s = (now - received_at).total_seconds()
        else:
            # No timestamp yet — price came from paper fallback; treat as one poll cycle old
            quote_age_s = 5.0

        # Spread: read from the paper position (set at paper entry time from option plan)
        spread_pct = float(getattr(pos, "spread_pct", 0.0) or 0.0)

        # Refresh funds before risk check
        self._refresh_funds(now)
        available_funds = (
            self._funds.available_balance if self._funds else 0.0
        )

        # Calculate live capital currently deployed
        live_capital_deployed = sum(
            t.entry_avg_fill_price * t.current_live_qty
            for t in self._live_trades.values()
            if t.is_open and t.entry_avg_fill_price > 0
        )

        # Count open live positions
        open_live_positions = sum(1 for t in self._live_trades.values() if t.is_open)

        # Total open risk
        total_open_risk = sum(
            t.planned_risk_rs
            for t in self._live_trades.values()
            if t.is_open
        )

        # Risk check
        risk_result = self._risk.check_entry_eligible(
            paper_trade_id          = pos.trade_id,
            signal_id               = pos.signal_id or "",
            security_id             = pos.security_id,
            entry_px                = ask_px,
            lot_size                = pos.lot_size,
            n_lots                  = pos.n_lots,
            stop_px                 = pos.stop_px,
            quote_age_s             = quote_age_s,
            spread_pct              = spread_pct,
            available_funds         = available_funds,
            required_margin         = ask_px * pos.lot_size * pos.n_lots,
            open_live_positions     = open_live_positions,
            total_open_risk_rs      = total_open_risk,
            live_capital_deployed   = live_capital_deployed,
            live_trading_enabled    = self._status == LiveTradingStatus.ENABLED,
            is_emergency_stop       = self._status == LiveTradingStatus.EMERGENCY_STOP,
            is_reconciliation_blocked = self._recon_gate == ReconciliationGateState.BLOCKED,
            now                     = now,
        )

        if not risk_result:
            self._risk.log_rejection(
                paper_trade_id  = pos.trade_id,
                signal_id       = pos.signal_id or "",
                reason          = risk_result.rejection_reason,
                details         = risk_result.details,
                now             = now,
            )
            # Register as FAILED live trade (so we know it was evaluated)
            failed = LiveTrade(
                live_trade_id     = str(uuid.uuid4()),
                paper_trade_id    = pos.trade_id,
                signal_id         = pos.signal_id or "",
                strategy_version  = self._strategy_version,
                git_commit_sha    = self._git_sha,
                security_id       = pos.security_id,
                exchange_segment  = pos.opt_segment,
                trading_symbol    = pos.contract_name,
                underlying        = pos.symbol,
                option_type       = option_type,
                expiry            = "",
                strike            = 0.0,
                lot_size          = pos.lot_size,
                paper_entry_price = pos.entry_px,
                paper_quantity    = pos.n_lots * pos.lot_size,
                paper_entry_time  = pos.entry_time.isoformat(),
                session_date      = self._session_date,
                execution_status  = LiveTradeState.FAILED,
                rejection_reason  = str(risk_result.rejection_reason),
                live_entry_time_intended = now.isoformat(),
            )
            self._live_trades[pos.trade_id] = failed
            self._write_trade_event(failed, "REJECTED", now)
            return

        # Calculate live lots
        n_lots, reject_reason = self._risk.calculate_live_lots(
            entry_px              = ask_px,
            stop_px               = pos.stop_px,
            lot_size              = pos.lot_size,
            paper_n_lots          = pos.n_lots,
            available_funds       = available_funds,
            live_capital_deployed = live_capital_deployed,
        )
        if n_lots <= 0:
            self._risk.log_rejection(
                paper_trade_id = pos.trade_id,
                signal_id      = pos.signal_id or "",
                reason         = LiveRejectionReason(reject_reason),
                details        = {"lot_size": pos.lot_size, "ask_px": ask_px},
                now            = now,
            )
            return

        total_qty = n_lots * pos.lot_size
        planned_risk = abs(ask_px - pos.stop_px) * total_qty

        # Check duplicate before creating the trade record
        existing = self._order_mgr.check_already_submitted(pos.trade_id)
        if existing:
            self._log(
                f"  ⚠  DUPLICATE PAPER TRADE DETECTED: {pos.trade_id[:8]} "
                f"already has order {existing.get('broker_order_id', '?')}"
            )
            return

        # Create live trade record
        live_trade = LiveTrade(
            live_trade_id          = str(uuid.uuid4()),
            paper_trade_id         = pos.trade_id,
            signal_id              = pos.signal_id or "",
            strategy_version       = self._strategy_version,
            git_commit_sha         = self._git_sha,
            security_id            = pos.security_id,
            exchange_segment       = pos.opt_segment,
            trading_symbol         = pos.contract_name,
            underlying             = pos.symbol,
            option_type            = option_type,
            expiry                 = "",
            strike                 = 0.0,
            lot_size               = pos.lot_size,
            entry_requested_qty    = total_qty,
            paper_entry_price      = pos.entry_px,
            paper_quantity         = pos.n_lots * pos.lot_size,
            paper_entry_time       = pos.entry_time.isoformat(),
            planned_risk_rs        = round(planned_risk, 2),
            stop_px                = pos.stop_px,
            target_px              = pos.profit_target_px,
            session_date           = self._session_date,
            execution_status       = LiveTradeState.PENDING_ENTRY,
            live_entry_time_intended = now.isoformat(),
        )

        # Create and submit entry order
        entry_order = self._order_mgr.create_entry_order(
            paper_trade_id   = pos.trade_id,
            live_trade_id    = live_trade.live_trade_id,
            security_id      = pos.security_id,
            exchange_segment = pos.opt_segment,
            quantity         = total_qty,
            entry_px         = ask_px,
            session_date     = self._session_date,
        )
        live_trade.entry_order_record_id = entry_order.order_record_id
        live_trade.entry_correlation_id = entry_order.correlation_id

        self._live_trades[pos.trade_id] = live_trade
        self._write_trade_event(live_trade, "PENDING_ENTRY", now)

        success = self._order_mgr.submit_order(entry_order)
        if success:
            live_trade.entry_order_id = entry_order.broker_order_id
            live_trade.entry_order_state = LiveOrderState.PENDING
            self._risk.record_order_placed()
            self._write_trade_event(live_trade, "ORDER_SUBMITTED", now)
        else:
            live_trade.execution_status = LiveTradeState.FAILED
            live_trade.rejection_reason = entry_order.rejection_reason
            self._write_trade_event(live_trade, "FAILED", now)
            self._log(
                f"  ❌ LIVE ENTRY FAILED: {pos.symbol} | {entry_order.rejection_reason}"
            )
            return

        self._persist_state()
        self._log(
            f"  📊 LIVE ENTRY SUBMITTED: {pos.symbol} {option_type} "
            f"qty={total_qty} @ ₹{ask_px:.2f} | Dhan={live_trade.entry_order_id}"
        )

    def _mirror_paper_close(
        self, live_trade: LiveTrade, pos: "PaperPosition", now: pd.Timestamp
    ) -> None:
        """Submit exit orders to close the live position when paper trade closes."""
        # Update paper exit info
        live_trade.paper_exit_price = pos.exit_px or 0.0
        live_trade.paper_exit_time = pos.exit_time.isoformat() if pos.exit_time else now.isoformat()
        live_trade.paper_exit_reason = str(pos.status)

        # Find actual live quantity at the broker
        try:
            broker_pos = self._client.find_position(
                live_trade.security_id, live_trade.exchange_segment
            )
            broker_qty = broker_pos.net_qty if broker_pos else live_trade.current_live_qty
        except (DhanAuthError, DhanError):
            broker_qty = live_trade.current_live_qty  # fallback to internal tracking

        if broker_qty <= 0:
            # Broker shows no open position — may have already been closed
            live_trade.execution_status = LiveTradeState.CLOSED
            live_trade.live_exit_time = now.isoformat()
            self._write_trade_event(live_trade, "CLOSED_NO_BROKER_POSITION", now)
            self._persist_state()
            return

        # Determine exit price (use current bid or LTP)
        bid_px = self._ltp_cache.get(live_trade.security_id, 0.0)
        if bid_px <= 0:
            bid_px = live_trade.entry_avg_fill_price * 0.99  # fallback estimate

        # Determine attempt number (for exit correlation ID idempotency)
        attempt = len(live_trade.exit_order_record_ids)

        exit_order = self._order_mgr.create_exit_order(
            paper_trade_id   = live_trade.paper_trade_id,
            live_trade_id    = live_trade.live_trade_id,
            security_id      = live_trade.security_id,
            exchange_segment = live_trade.exchange_segment,
            quantity         = broker_qty,
            bid_px           = bid_px,
            session_date     = self._session_date,
            attempt          = attempt,
        )

        live_trade.exit_order_record_ids.append(exit_order.order_record_id)
        live_trade.exit_requested_qty += broker_qty
        live_trade.execution_status = LiveTradeState.EXIT_PENDING
        self._write_trade_event(live_trade, "EXIT_PENDING", now)

        success = self._order_mgr.submit_order(exit_order)
        if success:
            self._risk.record_order_placed()
            self._log(
                f"  📤 LIVE EXIT SUBMITTED: {live_trade.trading_symbol} "
                f"qty={broker_qty} | paper_reason={pos.status}"
            )
        else:
            self._log(
                f"  ❌ LIVE EXIT FAILED: {live_trade.trading_symbol} "
                f"| {exit_order.rejection_reason}"
            )
            # Don't mark as failed — position still open, needs monitoring

        self._persist_state()

    # ── Internal: order→trade sync ───────────────────────────────────────────────

    def _sync_order_to_trade(self, order: OrderRecord, now: pd.Timestamp) -> None:
        """Update live trade state when an order state changes."""
        # Find the live trade for this order
        live_trade = None
        for lt in self._live_trades.values():
            if (lt.entry_order_record_id == order.order_record_id
                    or order.order_record_id in lt.exit_order_record_ids):
                live_trade = lt
                break

        if live_trade is None:
            return

        is_entry = (order.order_record_id == live_trade.entry_order_record_id)

        if order.state == LiveOrderState.FILLED:
            if is_entry:
                if live_trade.execution_status == LiveTradeState.PENDING_ENTRY:
                    live_trade.entry_filled_qty = order.filled_qty
                    live_trade.entry_avg_fill_price = order.avg_fill_price
                    live_trade.entry_order_state = LiveOrderState.FILLED
                    live_trade.execution_status = LiveTradeState.OPEN
                    live_trade.live_entry_time = now.isoformat()
                    self._risk.record_trade_opened(live_trade.paper_trade_id)
                    self._write_trade_event(live_trade, "OPEN", now)
                    self._log(
                        f"  ✅ LIVE TRADE OPEN: {live_trade.trading_symbol} "
                        f"qty={order.filled_qty} @ ₹{order.avg_fill_price:.2f}"
                    )
            else:
                # Exit order filled
                live_trade.exit_filled_qty += order.filled_qty
                if order.avg_fill_price > 0:
                    # Recalculate weighted average exit price
                    old_v = live_trade.exit_avg_fill_price * (live_trade.exit_filled_qty - order.filled_qty)
                    new_v = order.avg_fill_price * order.filled_qty
                    live_trade.exit_avg_fill_price = round(
                        (old_v + new_v) / live_trade.exit_filled_qty, 2
                    )
                if live_trade.current_live_qty <= 0:
                    live_trade.execution_status = LiveTradeState.CLOSED
                    live_trade.live_exit_time = now.isoformat()
                    self._calculate_live_pnl(live_trade)
                    self._risk.record_realized_pnl(live_trade.live_net_pnl)
                    self._write_trade_event(live_trade, "CLOSED", now)
                    self._log(
                        f"  ✅ LIVE TRADE CLOSED: {live_trade.trading_symbol} "
                        f"net_pnl=₹{live_trade.live_net_pnl:,.2f}"
                    )
                else:
                    live_trade.execution_status = LiveTradeState.PARTIALLY_EXITED
                    self._write_trade_event(live_trade, "PARTIALLY_EXITED", now)

        elif order.state == LiveOrderState.PARTIALLY_FILLED:
            if is_entry and live_trade.execution_status == LiveTradeState.PENDING_ENTRY:
                live_trade.entry_filled_qty = order.filled_qty
                live_trade.entry_avg_fill_price = order.avg_fill_price
                live_trade.entry_order_state = LiveOrderState.PARTIALLY_FILLED
                live_trade.execution_status = LiveTradeState.OPEN  # treat partial fill as open
                live_trade.live_entry_time = now.isoformat()
                self._risk.record_trade_opened(live_trade.paper_trade_id)
                self._write_trade_event(live_trade, "PARTIALLY_FILLED", now)

        elif order.state in (LiveOrderState.REJECTED, LiveOrderState.FAILED):
            if is_entry and live_trade.execution_status == LiveTradeState.PENDING_ENTRY:
                live_trade.execution_status = LiveTradeState.FAILED
                live_trade.rejection_reason = order.rejection_reason
                self._write_trade_event(live_trade, "FAILED", now)
                self._log(
                    f"  ❌ LIVE ENTRY ORDER REJECTED: {live_trade.trading_symbol} "
                    f"| {order.rejection_reason}"
                )
            else:
                # H-5: exit order rejected → submit follow-up so position doesn't stay open
                remaining = live_trade.current_live_qty
                if remaining > 0 and live_trade.execution_status in (
                    LiveTradeState.EXIT_PENDING, LiveTradeState.OPEN, LiveTradeState.PARTIALLY_EXITED,
                ):
                    self._log(
                        f"  ⚠  EXIT ORDER REJECTED: {live_trade.trading_symbol}"
                        f" reason={order.rejection_reason} — submitting follow-up"
                    )
                    self._submit_followup_exit(live_trade, remaining, now, reason="EXIT_REJECTED")

        elif order.state == LiveOrderState.CANCELLED:
            if is_entry and live_trade.execution_status == LiveTradeState.PENDING_ENTRY:
                if order.filled_qty == 0:
                    live_trade.execution_status = LiveTradeState.FAILED
                    live_trade.rejection_reason = "ORDER_CANCELLED_UNFILLED"
                    self._write_trade_event(live_trade, "FAILED", now)
                # If partial fill + cancellation: treat as partial open (don't mark FAILED)
            else:
                # H-5: exit order cancelled after a partial fill → submit follow-up for remaining qty.
                # Without this, the position stays in PARTIALLY_EXITED forever until EOD squareoff.
                remaining = live_trade.current_live_qty
                if remaining > 0 and live_trade.execution_status in (
                    LiveTradeState.PARTIALLY_EXITED, LiveTradeState.EXIT_PENDING, LiveTradeState.OPEN,
                ):
                    self._submit_followup_exit(live_trade, remaining, now, reason="EXIT_CANCELLED_PARTIAL")

        self._persist_state()

    # ── Internal: follow-up exit (H-5) ───────────────────────────────────────────

    def _submit_followup_exit(
        self, live_trade: "LiveTrade", qty: int, now: "pd.Timestamp", reason: str = ""
    ) -> None:
        """Submit a follow-up exit order for the remaining open quantity.

        Called when a previous exit order was cancelled, rejected, or only partially
        filled.  Guards against duplicate follow-ups by capping at 3 attempts total.
        """
        _MAX_EXIT_ATTEMPTS = 3
        if len(live_trade.exit_order_record_ids) >= _MAX_EXIT_ATTEMPTS:
            self._log(
                f"  ⚠  EXIT FOLLOW-UP SKIPPED: {live_trade.trading_symbol}"
                f" — {_MAX_EXIT_ATTEMPTS} exit attempts already made;"
                f" position will be caught by EOD squareoff"
            )
            return

        bid_px = self._ltp_cache.get(live_trade.security_id, 0.0)
        if bid_px <= 0:
            bid_px = live_trade.entry_avg_fill_price * 0.99  # conservative fallback
        attempt = len(live_trade.exit_order_record_ids)
        exit_order = self._order_mgr.create_exit_order(
            paper_trade_id   = live_trade.paper_trade_id,
            live_trade_id    = live_trade.live_trade_id,
            security_id      = live_trade.security_id,
            exchange_segment = live_trade.exchange_segment,
            quantity         = qty,
            bid_px           = bid_px,
            session_date     = self._session_date,
            attempt          = attempt,
        )
        live_trade.exit_order_record_ids.append(exit_order.order_record_id)
        live_trade.exit_requested_qty += qty
        live_trade.execution_status = LiveTradeState.EXIT_PENDING
        self._write_trade_event(live_trade, "EXIT_FOLLOWUP_SUBMITTED", now)
        success = self._order_mgr.submit_order(exit_order)
        if success:
            self._log(
                f"  🔄 EXIT FOLLOW-UP SUBMITTED: {live_trade.trading_symbol}"
                f" qty={qty} bid=₹{bid_px:.2f} reason={reason}"
            )
        else:
            self._log(
                f"  ❌ EXIT FOLLOW-UP FAILED: {live_trade.trading_symbol}"
                f" | {exit_order.rejection_reason}"
            )

    # ── Internal: session square-off ─────────────────────────────────────────────

    def _check_session_squareoff(self, now: pd.Timestamp) -> None:
        """At square-off time, submit exits for any remaining open positions."""
        for lt in self._live_trades.values():
            if not lt.is_open:
                continue
            # Check whether an exit order is already in-flight (in-memory)
            has_pending_exit = any(
                self._order_mgr.get_order(oid) is not None
                and self._order_mgr.get_order(oid).is_active  # type: ignore
                for oid in lt.exit_order_record_ids
            )
            # After restart, _order_mgr._orders is empty even when exit orders were
            # previously submitted.  If we have recorded exit_order_record_ids but
            # no matching in-memory records, query the broker directly to avoid
            # submitting a duplicate exit order.
            if not has_pending_exit and lt.exit_order_record_ids:
                try:
                    broker_orders = self._client.get_order_list()
                    has_pending_exit = any(
                        o.security_id == lt.security_id
                        and o.transaction_type == "SELL"
                        and o.is_active
                        for o in broker_orders
                    )
                    if has_pending_exit:
                        self._log(
                            f"  ⚡ SQUAREOFF SKIP {lt.trading_symbol}: "
                            f"active SELL order found at broker (post-restart guard)"
                        )
                except (DhanAuthError, DhanError):
                    # Cannot verify — submit new exit (Dhan will reject if no position)
                    pass

            if not has_pending_exit:
                self._log(
                    f"  ⏰ SESSION SQUAREOFF: submitting exit for {lt.trading_symbol}"
                )
                # Use market order for session-end exits (time-critical)
                bid_px = self._ltp_cache.get(lt.security_id, 0.0)
                if bid_px <= 0:
                    bid_px = lt.entry_avg_fill_price or 1.0
                attempt = len(lt.exit_order_record_ids)
                use_market = now.time() >= self._cfg.hard_exit_deadline
                exit_order = self._order_mgr.create_exit_order(
                    paper_trade_id   = lt.paper_trade_id,
                    live_trade_id    = lt.live_trade_id,
                    security_id      = lt.security_id,
                    exchange_segment = lt.exchange_segment,
                    quantity         = lt.current_live_qty,
                    bid_px           = bid_px,
                    session_date     = self._session_date,
                    attempt          = attempt,
                    use_market       = use_market,
                )
                lt.exit_order_record_ids.append(exit_order.order_record_id)
                self._order_mgr.submit_order(exit_order)

    def _cancel_pending_entries(self, now: pd.Timestamp) -> int:
        """Cancel all pending entry orders. Returns count of cancelled orders."""
        cancelled = 0
        for lt in self._live_trades.values():
            if lt.execution_status != LiveTradeState.PENDING_ENTRY:
                continue
            order = self._order_mgr.get_order(lt.entry_order_record_id)
            if order and order.is_active:
                if self._order_mgr.cancel_order(order):
                    cancelled += 1
        return cancelled

    def _submit_emergency_exits(self, now: pd.Timestamp) -> int:
        """Submit exit orders for all open positions (market orders)."""
        submitted = 0
        for lt in self._live_trades.values():
            if not lt.is_open:
                continue
            bid_px = self._ltp_cache.get(lt.security_id, 0.0)
            if bid_px <= 0:
                bid_px = lt.entry_avg_fill_price or 1.0
            attempt = len(lt.exit_order_record_ids)
            exit_order = self._order_mgr.create_exit_order(
                paper_trade_id   = lt.paper_trade_id,
                live_trade_id    = lt.live_trade_id,
                security_id      = lt.security_id,
                exchange_segment = lt.exchange_segment,
                quantity         = lt.current_live_qty,
                bid_px           = bid_px,
                session_date     = self._session_date,
                attempt          = attempt,
                use_market       = True,  # Emergency: use MARKET orders
            )
            lt.exit_order_record_ids.append(exit_order.order_record_id)
            lt.execution_status = LiveTradeState.EXIT_PENDING
            if self._order_mgr.submit_order(exit_order):
                submitted += 1
        return submitted

    # ── P&L calculation ──────────────────────────────────────────────────────────

    def _calculate_pnl(self) -> tuple[float, float]:
        """Calculate total realized and unrealized P&L for all live trades."""
        realized = sum(
            lt.live_net_pnl for lt in self._live_trades.values() if lt.is_closed
        )
        unrealized = 0.0
        for lt in self._live_trades.values():
            if lt.is_open and lt.entry_avg_fill_price > 0:
                ltp = self._ltp_cache.get(lt.security_id, 0.0)
                if ltp > 0:
                    unrealized += lt.unrealized_pnl(ltp)
        return round(realized, 2), round(unrealized, 2)

    def _calculate_live_pnl(self, lt: LiveTrade) -> None:
        """Calculate and store net P&L for a closed live trade.

        Uses actual fill prices and approximate charge calculation.
        Charges are estimates until Dhan trade book confirms the final charges.
        """
        if lt.entry_avg_fill_price <= 0 or lt.exit_avg_fill_price <= 0:
            return
        gross = round(
            (lt.exit_avg_fill_price - lt.entry_avg_fill_price) * lt.exit_filled_qty, 2
        )
        lt.live_gross_pnl = gross

        # Approximate charge calculations (NSE F&O options 2025 schedule)
        total_qty = lt.exit_filled_qty
        lot_size = lt.lot_size
        entry_turnover = lt.entry_avg_fill_price * total_qty
        exit_turnover = lt.exit_avg_fill_price * total_qty

        lt.brokerage_rs = round(20.0 * max(1, total_qty // lot_size), 2)  # Rs 20/lot flat
        lt.stt_rs = round(exit_turnover * 0.000625, 2)         # 0.0625% sell-side
        lt.exchange_charges_rs = round((entry_turnover + exit_turnover) * 0.000503, 2)
        lt.sebi_charges_rs = round((entry_turnover + exit_turnover) * 0.000001, 2)
        lt.gst_rs = round((lt.brokerage_rs + lt.exchange_charges_rs) * 0.18, 2)
        lt.stamp_duty_rs = round(entry_turnover * 0.00003, 2)  # 0.003% buy-side only

        lt.total_charges_rs = round(
            lt.brokerage_rs + lt.stt_rs + lt.exchange_charges_rs
            + lt.sebi_charges_rs + lt.gst_rs + lt.stamp_duty_rs, 2
        )
        lt.live_net_pnl = round(gross - lt.total_charges_rs, 2)

    # ── Funds refresh ────────────────────────────────────────────────────────────

    def _fund_data_state(self, now: pd.Timestamp) -> FundDataState:
        """NEVER_LOADED before the first successful fetch; FRESH within 60 s; STALE beyond that."""
        if self._funds is None or self._funds_refreshed_at is None:
            return FundDataState.NEVER_LOADED
        if (now - self._funds_refreshed_at).total_seconds() <= 60:
            return FundDataState.FRESH
        return FundDataState.STALE

    def _refresh_funds(self, now: pd.Timestamp) -> None:
        """Refresh broker fund limits. Never raises — failures are logged."""
        try:
            self._funds = self._client.get_fund_limits()
            self._funds_refreshed_at = now
        except (DhanAuthError, DhanError) as e:
            if self._status == LiveTradingStatus.ENABLED:
                self._status = LiveTradingStatus.DEGRADED
                self._persist_state()
            self._log(f"  ! LiveTrader: fund refresh failed: {e}")

    # ── Persistence ─────────────────────────────────────────────────────────────

    def _persist_state(self) -> None:
        """Atomically write the live trading state to disk.

        Includes all computed fields read by the dashboard (open_positions_count,
        closed_positions_count, failed_trades_count, live_capital_deployed_rs,
        total_open_risk_rs, config) so that the dashboard never reads stale defaults.
        """
        try:
            path = self._out_dir / "live_trading_state.json"
            open_trades   = [lt for lt in self._live_trades.values() if lt.is_open]
            closed_trades = [lt for lt in self._live_trades.values() if lt.is_closed]
            failed_trades = [lt for lt in self._live_trades.values() if lt.is_failed]
            live_capital  = sum(
                lt.entry_avg_fill_price * lt.current_live_qty
                for lt in open_trades if lt.entry_avg_fill_price > 0
            )
            total_risk    = sum(lt.planned_risk_rs for lt in open_trades)
            state = {
                "status"                 : str(self._status),
                "emergency_stop"         : self._status == LiveTradingStatus.EMERGENCY_STOP,
                "reconciliation_blocked" : self._recon_gate == ReconciliationGateState.BLOCKED,
                "session_date"           : self._session_date,
                "live_trades"            : {
                    k: v.to_dict() for k, v in self._live_trades.items()
                },
                "funds"                  : {
                    "available_balance"  : self._funds.available_balance if self._funds else None,
                    "utilized"           : self._funds.utilized if self._funds else None,
                    "refreshed_at"       : self._funds_refreshed_at.isoformat()
                                           if self._funds_refreshed_at else None,
                },
                "risk_summary"           : self._risk.daily_summary(),
                "config_version"         : self._cfg.config_version,
                # ── Computed counters read by the dashboard ──────────────────
                "open_positions_count"   : len(open_trades),
                "closed_positions_count" : len(closed_trades),
                "failed_trades_count"    : len(failed_trades),
                "live_capital_deployed_rs": round(live_capital, 2),
                "total_open_risk_rs"     : round(total_risk, 2),
                # ── Full config (dashboard reads state.get("config")) ────────
                "config"                 : self._cfg.to_dict(),
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2, default=str))
            tmp.replace(path)
        except OSError:
            pass

    def _load_state(self) -> None:
        """Load persisted live trading state on startup."""
        path = self._out_dir / "live_trading_state.json"
        if not path.exists():
            return
        try:
            state = json.loads(path.read_text())
            # SAFETY: live trading is ALWAYS disabled after restart.
            # The user must explicitly re-enable it after broker reconciliation.
            self._status = LiveTradingStatus.DISABLED
            self._recon_gate = (
                ReconciliationGateState.BLOCKED
                if state.get("reconciliation_blocked")
                else ReconciliationGateState.CLEAR
            )

            # Restore live trades from prior session for monitoring
            today = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
            saved_date = state.get("session_date", "")
            if saved_date == today:
                for k, v in state.get("live_trades", {}).items():
                    try:
                        lt = LiveTrade(
                            live_trade_id      = v["live_trade_id"],
                            paper_trade_id     = v["paper_trade_id"],
                            signal_id          = v.get("signal_id", ""),
                            strategy_version   = v.get("strategy_version", ""),
                            git_commit_sha     = v.get("git_commit_sha", ""),
                            security_id        = v["security_id"],
                            exchange_segment   = v["exchange_segment"],
                            trading_symbol     = v["trading_symbol"],
                            underlying         = v.get("underlying", ""),
                            option_type        = v.get("option_type", ""),
                            expiry             = v.get("expiry", ""),
                            strike             = float(v.get("strike", 0)),
                            lot_size           = int(v.get("lot_size", 1)),
                        )
                        lt.execution_status = LiveTradeState(
                            v.get("execution_status", "FAILED")
                        )
                        lt.entry_filled_qty = int(v.get("entry_filled_qty", 0))
                        lt.exit_filled_qty = int(v.get("exit_filled_qty", 0))
                        lt.entry_avg_fill_price = float(v.get("entry_avg_fill_price", 0))
                        lt.exit_avg_fill_price = float(v.get("exit_avg_fill_price", 0))
                        lt.entry_order_id = v.get("entry_order_id", "")
                        lt.live_net_pnl = float(v.get("live_net_pnl", 0))
                        lt.session_date = saved_date
                        lt.stop_px = float(v.get("stop_px", 0))
                        lt.target_px = float(v.get("target_px", 0))
                        lt.planned_risk_rs = float(v.get("planned_risk_rs", 0))
                        lt.paper_entry_price = float(v.get("paper_entry_price", 0))
                        lt.paper_exit_price = float(v.get("paper_exit_price", 0))
                        lt.paper_entry_time = v.get("paper_entry_time", "")
                        lt.paper_exit_time = v.get("paper_exit_time", "")
                        lt.live_entry_time = v.get("live_entry_time", "")
                        lt.live_exit_time = v.get("live_exit_time", "")
                        lt.entry_order_record_id = v.get("entry_order_record_id", "")
                        lt.entry_correlation_id = v.get("entry_correlation_id", "")
                        lt.reconciliation_status = ReconciliationState(
                            v.get("reconciliation_status", "NOT_CHECKED")
                        )
                        self._live_trades[k] = lt
                    except (KeyError, ValueError, TypeError):
                        continue

            if self._live_trades:
                open_count = sum(1 for t in self._live_trades.values() if t.is_open)
                self._log(
                    f"  📋 LIVE RECOVERY: restored {len(self._live_trades)} trades "
                    f"({open_count} open) | status=DISABLED (must re-enable)"
                )
        except (OSError, ValueError, TypeError):
            pass

    def _write_trade_event(
        self,
        lt: LiveTrade,
        event_type: str,
        now: pd.Timestamp,
        extra: dict | None = None,
    ) -> None:
        """Append a trade lifecycle event to JSONL."""
        try:
            day = now.strftime("%Y-%m-%d")
            path = (
                self._reports_dir
                / now.strftime("%Y") / now.strftime("%m") / day
                / "trades.jsonl"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "schema_version"  : "1.0",
                "event_type"      : event_type,
                "timestamp_ist"   : now.isoformat(),
                "timestamp_utc"   : now.tz_convert("UTC").isoformat(),
                "live_trade_id"   : lt.live_trade_id,
                "paper_trade_id"  : lt.paper_trade_id,
                "signal_id"       : lt.signal_id,
                "trading_symbol"  : lt.trading_symbol,
                "underlying"      : lt.underlying,
                "option_type"     : lt.option_type,
                "execution_status": str(lt.execution_status),
                "entry_filled_qty": lt.entry_filled_qty,
                "exit_filled_qty" : lt.exit_filled_qty,
                "entry_avg_fill"  : lt.entry_avg_fill_price,
                "exit_avg_fill"   : lt.exit_avg_fill_price,
                "live_net_pnl"    : lt.live_net_pnl,
                "planned_risk_rs" : lt.planned_risk_rs,
                "rejection_reason": lt.rejection_reason,
            }
            if extra:
                event.update(extra)
            with path.open("a") as f:
                f.write(json.dumps(event, default=str) + "\n")
        except OSError:
            pass

    def _write_session_summary(self, now: pd.Timestamp) -> None:
        """Write session summary in both JSON and Markdown formats."""
        try:
            day = now.strftime("%Y-%m-%d")
            dir_ = (
                self._reports_dir
                / now.strftime("%Y") / now.strftime("%m") / day
            )
            dir_.mkdir(parents=True, exist_ok=True)
            realized, unrealized = self._calculate_pnl()
            risk = self._risk.daily_summary()
            open_trades  = [lt for lt in self._live_trades.values() if lt.is_open]
            closed_trades = [lt for lt in self._live_trades.values() if lt.is_closed]
            failed_trades = [lt for lt in self._live_trades.values() if lt.is_failed]

            summary = {
                "session_date"       : day,
                "status"             : str(self._status),
                "total_live_trades"  : len(self._live_trades),
                "open_live_trades"   : len(open_trades),
                "closed_live_trades" : len(closed_trades),
                "failed_live_trades" : len(failed_trades),
                "daily_realized_pnl" : realized,
                "daily_unrealized_pnl": unrealized,
                "risk_summary"       : risk,
                "written_at"         : now.isoformat(),
            }
            (dir_ / "session-summary.json").write_text(
                json.dumps(summary, indent=2, default=str)
            )

            # Generate session-summary.md
            wins   = [lt for lt in closed_trades if lt.live_net_pnl > 0]
            losses = [lt for lt in closed_trades if lt.live_net_pnl <= 0]
            total_charges = sum(lt.total_charges_rs for lt in closed_trades)
            win_rate = len(wins) / len(closed_trades) * 100 if closed_trades else 0.0

            md_lines = [
                f"# QuantEdge Live Trading — Session Summary",
                f"",
                f"**Date:** {day}  ",
                f"**Status:** {self._status}  ",
                f"**Written:** {now.strftime('%H:%M:%S IST')}",
                f"",
                f"## P&L",
                f"",
                f"| Metric | Value |",
                f"|--------|-------|",
                f"| Realized P&L | ₹{realized:,.2f} |",
                f"| Unrealized P&L | ₹{unrealized:,.2f} |",
                f"| Total Charges | -₹{total_charges:,.2f} |",
                f"",
                f"## Trades",
                f"",
                f"| Metric | Value |",
                f"|--------|-------|",
                f"| Total | {len(self._live_trades)} |",
                f"| Closed | {len(closed_trades)} |",
                f"| Open | {len(open_trades)} |",
                f"| Failed/Rejected | {len(failed_trades)} |",
                f"| Wins | {len(wins)} |",
                f"| Losses | {len(losses)} |",
                f"| Win Rate | {win_rate:.1f}% |",
                f"",
                f"## Risk",
                f"",
                f"| Metric | Value |",
                f"|--------|-------|",
                f"| Daily Loss Limit | ₹{risk.get('daily_loss_limit_rs', 0):,.0f} |",
                f"| Daily Limit Reached | {risk.get('daily_limit_active', False)} |",
                f"| Max Concurrent | {risk.get('max_concurrent', '—')} |",
                f"| Max Live Capital | ₹{risk.get('max_live_capital_rs', 0):,.0f} |",
                f"",
            ]
            if closed_trades:
                md_lines += [
                    "## Closed Trade Detail",
                    "",
                    "| Symbol | Type | Entry | Exit | Net P&L | Charges | Exit Reason |",
                    "|--------|------|-------|------|---------|---------|-------------|",
                ]
                for lt in sorted(closed_trades, key=lambda x: x.live_entry_time or ""):
                    md_lines.append(
                        f"| {lt.trading_symbol} | {lt.option_type} "
                        f"| ₹{lt.entry_avg_fill_price:.2f} | ₹{lt.exit_avg_fill_price:.2f} "
                        f"| ₹{lt.live_net_pnl:,.2f} | -₹{lt.total_charges_rs:.2f} "
                        f"| {lt.paper_exit_reason or '—'} |"
                    )
                md_lines.append("")

            md_lines += [
                "---",
                "*Charges marked as estimated (~) until confirmed from Dhan trade book.*",
                f"*Generated by QuantEdge LiveTrader {self._strategy_version}*",
            ]
            (dir_ / "session-summary.md").write_text("\n".join(md_lines))
        except OSError:
            pass

    # ── Command queue processor ──────────────────────────────────────────────────

    def process_commands(self, now: pd.Timestamp) -> None:
        """Read and execute control commands written by the dashboard do_POST handler.

        Commands are appended to live_trading_commands.jsonl by the dashboard.
        Each command is processed once — a processed-commands set prevents replay.
        Called on every poll cycle in run_live.
        """
        cmd_path = self._out_dir / "live_trading_commands.jsonl"
        if not cmd_path.exists():
            return

        try:
            lines = cmd_path.read_text().strip().splitlines()
        except OSError:
            return

        # Track processed request IDs to avoid re-executing
        processed_path = self._out_dir / "live_trading_commands_processed.json"
        try:
            processed = set(json.loads(processed_path.read_text()).get("processed", []))
        except (OSError, ValueError):
            processed = set()

        changed = False
        for line in lines:
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                continue

            request_id = entry.get("request_id", "")
            if not request_id or request_id in processed:
                continue

            cmd = entry.get("cmd", "")
            payload = entry.get("payload", {})

            self._log(f"  ⚙  COMMAND: {cmd} (id={request_id[:8]})")

            if cmd == "ENABLE":
                ok, msg = self.enable(now)
                self._log(f"  ⚙  ENABLE result: ok={ok} msg={msg}")

            elif cmd == "DISABLE":
                self.disable(now, reason=payload.get("reason", "USER_REQUEST"))

            elif cmd == "EMERGENCY_STOP":
                square_off = bool(payload.get("square_off", False))
                self.emergency_stop(now, square_off=square_off)

            elif cmd == "SQUARE_OFF":
                if self._status not in (LiveTradingStatus.DISABLED,):
                    self._submit_emergency_exits(now)
                    self._log("  ⚙  SQUARE_OFF: exit orders submitted")

            elif cmd == "RECONCILE":
                self._log("  ⚙  RECONCILE requested via command queue")
                # Reconciliation is run separately via LiveReconciliation.reconcile()
                # LiveTrader flags the reconciliation_blocked state if needed

            elif cmd == "REFRESH_ACCOUNT":
                self._refresh_funds(now)
                self._log("  ⚙  REFRESH_ACCOUNT: funds refreshed")

            else:
                self._log(f"  ! Unknown command: {cmd}")

            processed.add(request_id)
            changed = True

        if changed:
            try:
                processed_path.write_text(
                    json.dumps({"processed": list(processed)}, indent=2)
                )
            except OSError:
                pass

    # ── Account snapshot writer ──────────────────────────────────────────────────

    def write_account_snapshot(self, now: pd.Timestamp) -> None:
        """Write a periodic account snapshot to JSONL for audit trail.

        Called from run_live every few minutes during market hours.
        """
        try:
            day = now.strftime("%Y-%m-%d")
            path = (
                self._reports_dir
                / now.strftime("%Y") / now.strftime("%m") / day
                / "account-snapshots.jsonl"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            snapshot = {
                "schema_version"       : "1.0",
                "timestamp_ist"        : now.isoformat(),
                "timestamp_utc"        : now.tz_convert("UTC").isoformat(),
                "session_date"         : day,
                "live_trading_status"  : str(self._status),
                "available_balance"    : self._funds.available_balance if self._funds else None,
                "utilized_margin"      : self._funds.utilized if self._funds else None,
                "live_capital_deployed": sum(
                    lt.entry_avg_fill_price * lt.current_live_qty
                    for lt in self._live_trades.values()
                    if lt.is_open and lt.entry_avg_fill_price > 0
                ),
                "open_positions"       : sum(1 for lt in self._live_trades.values() if lt.is_open),
                "daily_realized_pnl"   : self._risk.daily_summary().get("daily_realized_pnl_rs"),
                "daily_unrealized_pnl" : self._risk.daily_summary().get("daily_unrealized_pnl_rs"),
            }
            with path.open("a") as f:
                f.write(json.dumps(snapshot, default=str) + "\n")
        except OSError:
            pass

    def write_positions_snapshot(self, now: pd.Timestamp) -> None:
        """Write current positions snapshot to positions.jsonl."""
        try:
            day = now.strftime("%Y-%m-%d")
            path = (
                self._reports_dir
                / now.strftime("%Y") / now.strftime("%m") / day
                / "positions.jsonl"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            snapshot = {
                "schema_version": "1.0",
                "timestamp_ist" : now.isoformat(),
                "session_date"  : day,
                "positions"     : self.open_positions_snapshot(),
            }
            with path.open("a") as f:
                f.write(json.dumps(snapshot, default=str) + "\n")
        except OSError:
            pass

    def performance_analytics(self) -> dict:
        """Compute all Section 15 performance comparison metrics.

        Returns a dict safe for JSON serialization. All values are computed from
        actual live fills — never from paper simulation data.
        """
        trades = list(self._live_trades.values())
        total   = len(trades)
        if total == 0:
            return {
                "total_trades": 0, "closed_trades": 0, "open_trades": 0,
                "failed_trades": 0, "rejected_before_order": 0, "partial_fill_trades": 0,
                "fill_ratio": None, "partial_fill_rate": None, "rejection_rate": None,
                "missed_trade_rate": None, "win_rate": None,
                "avg_entry_slippage_rs": None, "avg_exit_slippage_rs": None,
                "total_live_gross_pnl": 0.0, "total_charges_rs": 0.0,
                "total_live_net_pnl": 0.0, "avg_win_rs": None, "avg_loss_rs": None,
                "profit_factor": None, "net_expectancy_rs": None, "max_drawdown_rs": 0.0,
                "avg_entry_latency_s": None,
                "daily_realized_pnl_rs": self._risk.daily_summary().get("daily_realized_pnl_rs"),
                "daily_unrealized_pnl_rs": self._risk.daily_summary().get("daily_unrealized_pnl_rs"),
                "charges_confirmed": False,
                "note": "No live trades this session",
            }

        closed  = [t for t in trades if t.is_closed]
        failed  = [t for t in trades if t.is_failed]
        open_   = [t for t in trades if t.is_open]

        # Rejected before an order was ever placed
        rejected_before_order = [
            t for t in failed if t.rejection_reason and t.entry_order_id == ""
        ]
        # Partial fills: some but not all requested qty was filled
        partial_entries = [
            t for t in trades
            if t.entry_filled_qty > 0 and t.entry_filled_qty < t.entry_requested_qty
        ]
        # Fill ratio across all attempted orders
        attempted = [t for t in trades if t.entry_requested_qty > 0]
        fill_ratio = (
            sum(t.entry_filled_qty / t.entry_requested_qty for t in attempted) / len(attempted)
            if attempted else 0.0
        )

        # Slippage (closed trades with both paper and live prices)
        se = [t for t in closed if t.paper_entry_price > 0 and t.entry_avg_fill_price > 0]
        sx = [t for t in closed if t.paper_exit_price > 0 and t.exit_avg_fill_price > 0]
        avg_entry_slip = sum(t.entry_slippage for t in se) / len(se) if se else None
        avg_exit_slip  = sum(t.exit_slippage  for t in sx) / len(sx) if sx else None

        # P&L
        net_pnls    = [t.live_net_pnl for t in closed]
        gross_pnls  = [t.live_gross_pnl for t in closed]
        charges_all = [t.total_charges_rs for t in closed]
        wins   = [p for p in net_pnls if p > 0]
        losses = [p for p in net_pnls if p <= 0]
        win_rate      = len(wins) / len(net_pnls) if net_pnls else None
        avg_win       = sum(wins)   / len(wins)   if wins   else 0.0
        avg_loss      = sum(losses) / len(losses) if losses else 0.0
        profit_factor = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None
        total_net     = sum(net_pnls)
        net_expectancy = total_net / len(net_pnls) if net_pnls else None

        # Execution latency: paper_entry_time → live_entry_time (seconds)
        latencies = []
        for t in closed:
            if t.paper_entry_time and t.live_entry_time:
                try:
                    from datetime import datetime as _dt
                    p = _dt.fromisoformat(t.paper_entry_time.replace("Z", "+00:00"))
                    l = _dt.fromisoformat(t.live_entry_time.replace("Z", "+00:00"))
                    latencies.append(abs((l - p).total_seconds()))
                except Exception:
                    pass
        avg_latency = sum(latencies) / len(latencies) if latencies else None

        # Drawdown
        running = peak = max_dd = 0.0
        for pnl in net_pnls:
            running += pnl
            peak = max(peak, running)
            max_dd = max(max_dd, peak - running)

        risk_summary = self._risk.daily_summary()
        missed = len(rejected_before_order)

        return {
            "total_trades"            : total,
            "closed_trades"           : len(closed),
            "open_trades"             : len(open_),
            "failed_trades"           : len(failed),
            "rejected_before_order"   : missed,
            "partial_fill_trades"     : len(partial_entries),
            "fill_ratio"              : round(fill_ratio, 4) if attempted else None,
            "partial_fill_rate"       : round(len(partial_entries) / total, 4) if total else None,
            "rejection_rate"          : round(missed / total, 4) if total else None,
            "missed_trade_rate"       : round(missed / total, 4) if total else None,
            "win_rate"                : round(win_rate, 4) if win_rate is not None else None,
            "avg_entry_slippage_rs"   : round(avg_entry_slip, 2) if avg_entry_slip is not None else None,
            "avg_exit_slippage_rs"    : round(avg_exit_slip, 2) if avg_exit_slip is not None else None,
            "total_live_gross_pnl"    : round(sum(gross_pnls), 2),
            "total_charges_rs"        : round(sum(charges_all), 2),
            "total_live_net_pnl"      : round(total_net, 2),
            "avg_win_rs"              : round(avg_win, 2),
            "avg_loss_rs"             : round(avg_loss, 2),
            "profit_factor"           : round(profit_factor, 3) if profit_factor is not None else None,
            "net_expectancy_rs"       : round(net_expectancy, 2) if net_expectancy is not None else None,
            "max_drawdown_rs"         : round(max_dd, 2),
            "avg_entry_latency_s"     : round(avg_latency, 2) if avg_latency is not None else None,
            "daily_realized_pnl_rs"   : risk_summary.get("daily_realized_pnl_rs"),
            "daily_unrealized_pnl_rs" : risk_summary.get("daily_unrealized_pnl_rs"),
            "charges_confirmed"       : False,
            "note": (
                "Charges are estimated until confirmed from Dhan trade book. "
                "Paper P&L is NOT included — live and paper datasets are independent."
            ),
        }

    def status_snapshot(self) -> dict:
        """Return a JSON-safe status dict for the dashboard."""
        realized, unrealized = self._calculate_pnl()
        open_trades = [lt for lt in self._live_trades.values() if lt.is_open]
        closed_trades = [lt for lt in self._live_trades.values() if lt.is_closed]
        failed_trades = [lt for lt in self._live_trades.values() if lt.is_failed]

        return {
            "status"                    : str(self._status),
            "emergency_stop_active"     : self._status == LiveTradingStatus.EMERGENCY_STOP,
            "reconciliation_blocked"    : self._recon_gate == ReconciliationGateState.BLOCKED,
            "session_date"              : self._session_date,
            "open_positions_count"      : len(open_trades),
            "closed_positions_count"    : len(closed_trades),
            "failed_trades_count"       : len(failed_trades),
            "daily_realized_pnl_rs"     : realized,
            "daily_unrealized_pnl_rs"   : unrealized,
            "daily_total_pnl_rs"        : round(realized + unrealized, 2),
            "live_capital_deployed_rs"  : sum(
                lt.entry_avg_fill_price * lt.current_live_qty
                for lt in open_trades if lt.entry_avg_fill_price > 0
            ),
            "total_open_risk_rs"        : sum(
                lt.planned_risk_rs for lt in open_trades
            ),
            "broker_connection"         : self._status not in (
                LiveTradingStatus.DISABLED,
            ),
            "funds"                     : {
                "available_balance"     : self._funds.available_balance if self._funds else None,
                "utilized"              : self._funds.utilized if self._funds else None,
                "refreshed_at"          : self._funds_refreshed_at.isoformat()
                                          if self._funds_refreshed_at else None,
            },
            "risk_summary"              : self._risk.daily_summary(),
            "config"                    : self._cfg.to_dict(),
        }

    def open_positions_snapshot(self) -> list[dict]:
        """Return open positions for the dashboard."""
        result = []
        for lt in self._live_trades.values():
            if not lt.is_open:
                continue
            ltp = self._ltp_cache.get(lt.security_id, 0.0)
            result.append({
                "live_trade_id"       : lt.live_trade_id,
                "paper_trade_id"      : lt.paper_trade_id,
                "signal_id"           : lt.signal_id,
                "trading_symbol"      : lt.trading_symbol,
                "underlying"          : lt.underlying,
                "option_type"         : lt.option_type,
                "expiry"              : lt.expiry,
                "strike"              : lt.strike,
                "exchange_segment"    : lt.exchange_segment,
                "security_id"         : lt.security_id,
                "live_entry_time"     : lt.live_entry_time,
                "entry_avg_fill_price": lt.entry_avg_fill_price,
                "entry_requested_qty" : lt.entry_requested_qty,
                "entry_filled_qty"    : lt.entry_filled_qty,
                "current_qty"         : lt.current_live_qty,
                "current_ltp"         : ltp,
                "stop_px"             : lt.stop_px,
                "target_px"           : lt.target_px,
                "invested_premium_rs" : round(lt.entry_avg_fill_price * lt.current_live_qty, 2),
                "current_market_value": round(ltp * lt.current_live_qty, 2) if ltp > 0 else None,
                "unrealized_pnl_rs"   : lt.unrealized_pnl(ltp) if ltp > 0 else None,
                "planned_risk_rs"     : lt.planned_risk_rs,
                "execution_status"    : str(lt.execution_status),
                "reconciliation_status": str(lt.reconciliation_status),
                "paper_entry_price"   : lt.paper_entry_price,
                "entry_slippage"      : lt.entry_slippage,
                "session_date"        : lt.session_date,
            })
        return result

    def closed_positions_snapshot(self) -> list[dict]:
        """Return closed positions for the dashboard."""
        result = []
        for lt in self._live_trades.values():
            if not (lt.is_closed or lt.is_failed):
                continue
            result.append({
                "live_trade_id"           : lt.live_trade_id,
                "paper_trade_id"          : lt.paper_trade_id,
                "signal_id"               : lt.signal_id,
                "trading_symbol"          : lt.trading_symbol,
                "underlying"              : lt.underlying,
                "option_type"             : lt.option_type,
                "live_entry_time"         : lt.live_entry_time,
                "live_exit_time"          : lt.live_exit_time,
                "entry_avg_fill_price"    : lt.entry_avg_fill_price,
                "exit_avg_fill_price"     : lt.exit_avg_fill_price,
                "entry_filled_qty"        : lt.entry_filled_qty,
                "exit_filled_qty"         : lt.exit_filled_qty,
                "live_gross_pnl"          : lt.live_gross_pnl,
                "brokerage_rs"            : lt.brokerage_rs,
                "stt_rs"                  : lt.stt_rs,
                "exchange_charges_rs"     : lt.exchange_charges_rs,
                "sebi_charges_rs"         : lt.sebi_charges_rs,
                "gst_rs"                  : lt.gst_rs,
                "stamp_duty_rs"           : lt.stamp_duty_rs,
                "total_charges_rs"        : lt.total_charges_rs,
                "live_net_pnl"            : lt.live_net_pnl,
                "paper_entry_price"       : lt.paper_entry_price,
                "paper_exit_price"        : lt.paper_exit_price,
                "entry_slippage"          : lt.entry_slippage,
                "exit_slippage"           : lt.exit_slippage,
                "paper_exit_reason"       : lt.paper_exit_reason,
                "execution_status"        : str(lt.execution_status),
                "rejection_reason"        : lt.rejection_reason,
                "session_date"            : lt.session_date,
                "charges_confirmed"       : False,  # Confirmed when trade book charges arrive
            })
        return result

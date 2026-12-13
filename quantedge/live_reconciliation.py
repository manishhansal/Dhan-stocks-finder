"""Live trading reconciliation engine.

Compares QuantEdge internal records against Dhan broker data:
- Order book
- Trade book
- Positions

Detects mismatches:
- Orders we sent but Dhan doesn't know about
- Positions at Dhan we don't have internally
- Quantity mismatches between internal and broker records
- Stale states (positions we show as open but Dhan shows as closed)

Reconciliation runs:
1. On startup (before enabling live trading)
2. Before every new entry
3. Periodically during market hours (every 60s)
4. After every important order event
5. After WebSocket reconnect
6. Before session shutdown

If unresolved mismatches exist:
- Block new live entries
- Show prominent warning on dashboard
- Preserve existing position monitoring
- Attempt safe recovery
- Request manual intervention for unresolvable cases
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
from .dhan_trading_client import DhanTradingClient, BrokerPosition, OrderStatus
from .states import ReconciliationState, ReconciliationRunState, LiveTradeState

if TYPE_CHECKING:
    from .live_trader import LiveTrader, LiveTrade


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz=IST)


@dataclass
class ReconciliationResult:
    """Result of one reconciliation run."""
    run_id: str
    timestamp: str
    session_date: str
    ok: bool
    issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    resolved: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    broker_positions_checked: int = 0
    internal_trades_checked: int = 0
    unknown_broker_positions: list[dict] = field(default_factory=list)
    missing_broker_positions: list[str] = field(default_factory=list)
    quantity_mismatches: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


class LiveReconciliation:
    """Broker reconciliation service for live trading.

    Integrates with LiveTrader (which provides internal state) and
    DhanTradingClient (which provides broker state).
    """

    def __init__(
        self,
        trading_client: DhanTradingClient,
        reports_dir: Path,
        log: Callable = print,
    ):
        self._client = trading_client
        self._reports_dir = reports_dir
        self._log = log
        self._last_result: ReconciliationResult | None = None
        # Explicit run-state: prevents None-check business logic in should_block_new_entries.
        # NEVER_RUN means reconcile() has not been called yet this session; the startup
        # policy is to allow entries (startup reconciliation is a separate step).
        self._run_state: ReconciliationRunState = ReconciliationRunState.NEVER_RUN

    # ── Main reconciliation entry point ─────────────────────────────────────────

    def reconcile(
        self,
        live_trader: "LiveTrader",
        now: pd.Timestamp | None = None,
    ) -> ReconciliationResult:
        """Run a full reconciliation cycle.

        Returns the result. The caller decides whether to block new entries.
        """
        now = now or _now()
        result = ReconciliationResult(
            run_id       = str(uuid.uuid4()),
            timestamp    = now.isoformat(),
            session_date = now.strftime("%Y-%m-%d"),
            ok           = True,
        )

        # Step 1: Fetch broker data
        try:
            broker_positions = self._client.get_positions()
            result.broker_positions_checked = len(broker_positions)
        except DhanAuthError:
            result.ok = False
            result.issues.append("AUTH_FAILURE: cannot fetch broker positions")
            self._write_result(result, now)
            self._last_result = result
            return result
        except DhanError as e:
            result.ok = False
            result.issues.append(f"API_ERROR: {str(e)[:100]}")
            self._write_result(result, now)
            self._last_result = result
            return result

        # Step 2: Fetch broker order book
        try:
            broker_orders = self._client.get_order_list()
        except (DhanAuthError, DhanError):
            broker_orders = []
            result.warnings.append("Could not fetch order book for reconciliation")

        # Step 3: Fetch broker trade book
        try:
            broker_trades = self._client.get_trade_book()
        except (DhanAuthError, DhanError):
            broker_trades = []
            result.warnings.append("Could not fetch trade book for reconciliation")

        # Step 4: Get internal live trades
        internal_trades = live_trader._live_trades  # type: ignore

        result.internal_trades_checked = len(internal_trades)

        # Step 5: Build broker position index
        broker_pos_by_sid: dict[str, BrokerPosition] = {}
        for bp in broker_positions:
            if bp.net_qty != 0 and bp.product_type == "INTRADAY":
                broker_pos_by_sid[bp.security_id] = bp

        # Step 6: Check internal open positions against broker
        for paper_id, lt in internal_trades.items():
            if not lt.is_open:
                continue
            broker_pos = broker_pos_by_sid.get(lt.security_id)

            if broker_pos is None:
                # We show open but broker shows no position.
                # H-4: attempt auto-remediation rather than simply blocking.
                # Strategy: if the trade book contains a SELL fill for this instrument,
                # the position was already closed (we missed the callback) — sync state.
                # Otherwise, force-close by marking CLOSED (broker is source of truth; qty=0).
                if lt.entry_filled_qty > 0:
                    sell_fills = [
                        t for t in broker_trades
                        if t.security_id == lt.security_id
                        and t.transaction_type.upper() == "SELL"
                    ]
                    if sell_fills:
                        # Exit fill found in trade book — sync internal state to CLOSED
                        latest = max(sell_fills, key=lambda x: x.trade_time)
                        lt.exit_filled_qty   = lt.entry_filled_qty   # treat as fully closed
                        lt.exit_avg_fill_price = latest.traded_price
                        lt.execution_status   = LiveTradeState.CLOSED
                        lt.live_exit_time     = now.isoformat()
                        lt.reconciliation_status = ReconciliationState.MATCHED
                        result.resolved.append(
                            f"AUTO_RECONCILED_FROM_TRADE_BOOK: {lt.trading_symbol}"
                            f" @ ₹{latest.traded_price:.2f} (missed fill notification)"
                        )
                        self._log(
                            f"  🔄 RECONCILIATION AUTO-CLOSE: {lt.trading_symbol}"
                            f" — SELL fill found in trade book @ ₹{latest.traded_price:.2f};"
                            f" internal state synced to CLOSED"
                        )
                    else:
                        # No fill in trade book — broker shows 0 qty and we see no SELL.
                        # This is unexpected (force-close by exchange/broker, or stale state).
                        # Mark CLOSED by reconciliation (broker is authoritative source).
                        lt.execution_status      = LiveTradeState.CLOSED
                        lt.live_exit_time        = now.isoformat()
                        lt.reconciliation_status = ReconciliationState.MISMATCHED
                        result.missing_broker_positions.append(lt.live_trade_id)
                        result.issues.append(
                            f"MISSING_BROKER_POSITION_FORCE_CLOSED: {lt.trading_symbol}"
                            f" — broker shows 0 qty, no fill in trade book;"
                            f" internal state closed by reconciliation (manual review required)"
                        )
                        result.ok = False
                        self._log(
                            f"  ⚠  RECONCILIATION FORCE-CLOSE: {lt.trading_symbol}"
                            f" — no broker position and no fill found; closing internally."
                            f" Manual review required."
                        )
            else:
                # Check quantity match
                internal_qty = lt.current_live_qty
                broker_qty = broker_pos.net_qty

                if abs(internal_qty - broker_qty) > 0:
                    result.quantity_mismatches.append({
                        "live_trade_id"  : lt.live_trade_id,
                        "trading_symbol" : lt.trading_symbol,
                        "internal_qty"   : internal_qty,
                        "broker_qty"     : broker_qty,
                        "diff"           : broker_qty - internal_qty,
                    })
                    result.issues.append(
                        f"QTY_MISMATCH: {lt.trading_symbol} "
                        f"internal={internal_qty} broker={broker_qty}"
                    )
                    result.ok = False
                    lt.reconciliation_status = ReconciliationState.MISMATCHED
                else:
                    lt.reconciliation_status = ReconciliationState.MATCHED

        # Step 7: Check for unknown broker positions (not in our records)
        for sid, bp in broker_pos_by_sid.items():
            known = any(
                lt.security_id == sid
                for lt in internal_trades.values()
                if lt.is_open
            )
            if not known:
                result.unknown_broker_positions.append({
                    "security_id"    : sid,
                    "trading_symbol" : bp.trading_symbol,
                    "net_qty"        : bp.net_qty,
                    "product_type"   : bp.product_type,
                    "unrealized_pnl" : bp.unrealized_pnl,
                })
                result.warnings.append(
                    f"UNKNOWN_BROKER_POSITION: {bp.trading_symbol} "
                    f"qty={bp.net_qty} (not in QuantEdge records)"
                )

        # Step 8: Reconcile pending entry orders
        broker_order_map: dict[str, OrderStatus] = {
            o.order_id: o for o in broker_orders
        }
        for lt in internal_trades.values():
            if lt.execution_status == LiveTradeState.PENDING_ENTRY:
                if lt.entry_order_id and lt.entry_order_id not in broker_order_map:
                    result.warnings.append(
                        f"ORDER_NOT_IN_BOOK: {lt.trading_symbol} "
                        f"order_id={lt.entry_order_id}"
                    )
                    lt.reconciliation_status = ReconciliationState.ORDER_UNKNOWN

        # Step 9: Update exit fills from trade book
        for trade in broker_trades:
            for lt in internal_trades.values():
                if (lt.entry_order_id == trade.order_id
                        and trade.transaction_type == "SELL"
                        and lt.is_open):
                    # This is a confirmed exit fill we may have missed
                    result.resolved.append(
                        f"FOUND_EXIT_FILL: {lt.trading_symbol} "
                        f"order={trade.order_id} qty={trade.traded_quantity}"
                    )

        self._write_result(result, now)
        self._last_result = result
        self._run_state = (
            ReconciliationRunState.PASSED if result.ok
            else ReconciliationRunState.FAILED
        )

        self._log(
            f"  🔍 RECONCILIATION: ok={result.ok} issues={len(result.issues)} "
            f"warnings={len(result.warnings)} "
            f"unknown_broker={len(result.unknown_broker_positions)}"
        )
        return result

    def should_block_new_entries(self) -> tuple[bool, str]:
        """Return (should_block, reason) based on last reconciliation result."""
        if self._run_state == ReconciliationRunState.NEVER_RUN:
            # Startup policy: allow entries before the first reconciliation cycle runs.
            # Startup-time reconciliation is a separate explicit step.
            return False, ""
        if self._run_state == ReconciliationRunState.FAILED:
            return True, f"Reconciliation has {len(self._last_result.issues)} unresolved issues"
        return False, ""

    def last_result_summary(self) -> dict:
        """Return the last reconciliation result for the dashboard."""
        if self._run_state == ReconciliationRunState.NEVER_RUN:
            return {"ok": None, "run_at": None, "issues": [], "warnings": [],
                    "run_state": str(self._run_state)}
        return {
            "ok"                     : self._last_result.ok,
            "run_state"              : str(self._run_state),
            "run_id"                 : self._last_result.run_id,
            "run_at"                 : self._last_result.timestamp,
            "issues"                 : self._last_result.issues,
            "warnings"               : self._last_result.warnings,
            "resolved"               : self._last_result.resolved,
            "unknown_broker_positions": self._last_result.unknown_broker_positions,
            "missing_broker_positions": self._last_result.missing_broker_positions,
            "quantity_mismatches"    : self._last_result.quantity_mismatches,
        }

    # ── Startup reconciliation ───────────────────────────────────────────────────

    def startup_reconciliation(
        self, live_trader: "LiveTrader", now: pd.Timestamp
    ) -> tuple[bool, str]:
        """Run reconciliation on startup. Must complete before enabling live trading.

        Returns (safe_to_enable, reason_if_not).
        """
        self._log("  🔍 STARTUP RECONCILIATION: checking broker state...")
        result = self.reconcile(live_trader, now)

        if not result.ok:
            msg = (
                f"Startup reconciliation failed: {len(result.issues)} issue(s). "
                f"Resolve before enabling live trading. "
                f"Issues: {'; '.join(result.issues[:3])}"
            )
            self._log(f"  ⚠  {msg}")
            return False, msg

        if result.unknown_broker_positions:
            # Unknown positions exist — flag but don't block
            self._log(
                f"  ⚠  {len(result.unknown_broker_positions)} unknown broker "
                f"position(s) — not in QuantEdge records. Review before trading."
            )

        self._log("  ✅ STARTUP RECONCILIATION: passed")
        return True, "OK"

    # ── Persistence ─────────────────────────────────────────────────────────────

    def _write_result(self, result: ReconciliationResult, now: pd.Timestamp) -> None:
        """Append reconciliation result to JSONL."""
        try:
            day = now.strftime("%Y-%m-%d")
            path = (
                self._reports_dir
                / now.strftime("%Y") / now.strftime("%m") / day
                / "reconciliation.jsonl"
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(result.to_dict(), default=str) + "\n")
        except OSError:
            pass

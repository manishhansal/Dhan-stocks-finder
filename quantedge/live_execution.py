"""Live order execution state machine.

Manages the full lifecycle of a single Dhan order:
  CREATED → VALIDATING → PREPARED → SUBMITTING → PENDING → FILLED (or REJECTED/CANCELLED)

Key invariants:
- Every order has a deterministic correlation_id before submission.
- The execution intent registry is checked before every submission.
- Partial fills are tracked separately from pending quantity.
- Never retry a timed-out order without first querying by correlation_id.
- State transitions are persisted before the action that follows them.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

import pandas as pd

from .dhan_client import IST, DhanAuthError, DhanError
from .dhan_trading_client import (
    DhanTradingClient, ORDER_LIMIT, ORDER_MARKET,
    TXN_BUY, TXN_SELL, PRODUCT_INTRADAY, VALIDITY_DAY,
    PlaceOrderResult, OrderStatus,
)
from .live_config import LiveConfig
from .states import LiveOrderState


@dataclass
class OrderRecord:
    """Complete record of a single order and its lifecycle."""

    # Identity
    order_record_id: str          # internal UUID
    paper_trade_id: str           # linked paper trade
    live_trade_id: str            # linked live trade
    correlation_id: str           # sent to Dhan for idempotency
    purpose: str                  # "ENTRY" or "EXIT"

    # Instrument
    security_id: str
    exchange_segment: str
    transaction_type: str         # BUY or SELL

    # Sizing
    requested_qty: int
    product_type: str
    order_type: str
    limit_price: float
    trigger_price: float = 0.0

    # Broker state (filled in after submission)
    broker_order_id: str = ""
    exchange_order_id: str = ""

    # Fill tracking
    filled_qty: int = 0
    pending_qty: int = 0
    avg_fill_price: float = 0.0
    executions: list[dict] = field(default_factory=list)  # individual fills

    # State
    state: LiveOrderState = LiveOrderState.CREATED
    rejection_reason: str = ""

    # Timestamps
    created_at: str = ""
    submitted_at: str = ""
    filled_at: str = ""
    updated_at: str = ""

    # Reprice tracking
    reprice_count: int = 0
    last_reprice_at: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.state in (
            LiveOrderState.FILLED,
            LiveOrderState.CANCELLED,
            LiveOrderState.REJECTED,
            LiveOrderState.EXPIRED,
            LiveOrderState.FAILED,
        )

    @property
    def is_active(self) -> bool:
        return self.state in (
            LiveOrderState.PENDING,
            LiveOrderState.PARTIALLY_FILLED,
            LiveOrderState.MODIFY_PENDING,
            LiveOrderState.CANCEL_PENDING,
        )

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        d["state"] = str(self.state)
        return d


def _now_ist() -> pd.Timestamp:
    return pd.Timestamp.now(tz=IST)


class ExecutionIntentRegistry:
    """Persistent registry preventing duplicate order submissions.

    Before placing any order, the caller checks this registry.
    The registry is disk-persisted and survives process restarts.

    Key: paper_trade_id + purpose ("ENTRY" or "EXIT:{n}")
    Value: OrderRecord summary
    """

    def __init__(self, path: Path, log: Callable = print):
        self._path = path
        self._log = log
        self._records: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._records = data.get("records", {})
        except (OSError, ValueError):
            self._records = {}

    def _persist(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({"records": self._records}, indent=2, default=str))
            tmp.replace(self._path)
        except OSError:
            pass

    def has_entry(self, paper_trade_id: str) -> bool:
        return f"{paper_trade_id}:ENTRY" in self._records

    def has_exit(self, paper_trade_id: str, attempt: int = 0) -> bool:
        return f"{paper_trade_id}:EXIT:{attempt}" in self._records

    def get_entry(self, paper_trade_id: str) -> dict | None:
        return self._records.get(f"{paper_trade_id}:ENTRY")

    def register_intent(
        self, paper_trade_id: str, purpose: str, record: "OrderRecord"
    ) -> None:
        """Register an intent before submission. Must be called before the API call."""
        key = f"{paper_trade_id}:{purpose}"
        self._records[key] = {
            "order_record_id"  : record.order_record_id,
            "correlation_id"   : record.correlation_id,
            "state"            : str(record.state),
            "broker_order_id"  : record.broker_order_id,
            "submitted_at"     : record.submitted_at,
        }
        self._persist()
        self._write_intent_event(paper_trade_id, purpose, record)

    def _write_intent_event(
        self, paper_trade_id: str, purpose: str, record: "OrderRecord"
    ) -> None:
        """Append the intent to execution-intents.jsonl for audit trail."""
        try:
            import json as _j
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo as _ZI
            now = _dt.now(_ZI("Asia/Kolkata"))
            day = now.strftime("%Y-%m-%d")
            # Write to same directory as the registry
            path = self._path.parent / "execution-intents.jsonl"
            event = {
                "schema_version"   : "1.0",
                "timestamp_ist"    : now.isoformat(),
                "session_date"     : day,
                "paper_trade_id"   : paper_trade_id,
                "purpose"          : purpose,
                "order_record_id"  : record.order_record_id,
                "correlation_id"   : record.correlation_id,
                "security_id"      : record.security_id,
                "exchange_segment" : record.exchange_segment,
                "transaction_type" : record.transaction_type,
                "requested_qty"    : record.requested_qty,
                "limit_price"      : record.limit_price,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(_j.dumps(event, default=str) + "\n")
        except Exception:
            pass

    def update_broker_order_id(self, paper_trade_id: str, purpose: str, broker_order_id: str, state: str) -> None:
        key = f"{paper_trade_id}:{purpose}"
        if key in self._records:
            self._records[key]["broker_order_id"] = broker_order_id
            self._records[key]["state"] = state
            self._persist()

    def clear_session(self, session_date: str) -> None:
        """Remove records from prior sessions to prevent stale lookups."""
        # For now, records are session-scoped via the JSONL filename
        self._records = {}
        self._persist()


class LiveOrderManager:
    """Manages the full lifecycle of live orders.

    Usage:
        manager = LiveOrderManager(trading_client, live_config, reports_dir)
        order = manager.create_entry_order(paper_trade_id, security_id, ...)
        result = manager.submit_order(order)
        # on poll:
        manager.poll_order_status(order)
    """

    def __init__(
        self,
        trading_client: DhanTradingClient,
        live_config: LiveConfig,
        reports_dir: Path,
        log: Callable = print,
    ):
        self._client = trading_client
        self._cfg = live_config
        self._reports_dir = reports_dir
        self._log = log

        # Persistent intent registry
        self._registry = ExecutionIntentRegistry(
            reports_dir / "execution_intent_registry.json",
            log,
        )

        # In-memory order records (also written to JSONL)
        self._orders: dict[str, OrderRecord] = {}  # order_record_id → record

    # ── Order creation ───────────────────────────────────────────────────────────

    def create_entry_order(
        self,
        paper_trade_id: str,
        live_trade_id: str,
        security_id: str,
        exchange_segment: str,
        quantity: int,
        entry_px: float,
        session_date: str,
    ) -> OrderRecord:
        """Create an ENTRY order record. Does NOT submit — call submit_order() next."""
        correlation_id = DhanTradingClient.make_correlation_id(
            paper_trade_id, "BUY", session_date
        )
        # Add a small price buffer above ask for better fill probability
        limit_price = round(entry_px * (1 + self._cfg.entry_price_buffer_pct / 100), 2)

        record = OrderRecord(
            order_record_id  = str(uuid.uuid4()),
            paper_trade_id   = paper_trade_id,
            live_trade_id    = live_trade_id,
            correlation_id   = correlation_id,
            purpose          = "ENTRY",
            security_id      = str(security_id),
            exchange_segment = exchange_segment,
            transaction_type = TXN_BUY,
            requested_qty    = quantity,
            product_type     = PRODUCT_INTRADAY,
            order_type       = ORDER_LIMIT,
            limit_price      = limit_price,
            state            = LiveOrderState.PREPARED,
            created_at       = _now_ist().isoformat(),
        )
        self._orders[record.order_record_id] = record
        return record

    def create_exit_order(
        self,
        paper_trade_id: str,
        live_trade_id: str,
        security_id: str,
        exchange_segment: str,
        quantity: int,
        bid_px: float,
        session_date: str,
        attempt: int = 0,
        use_market: bool = False,
    ) -> OrderRecord:
        """Create an EXIT (SELL) order record."""
        correlation_id = DhanTradingClient.make_exit_correlation_id(
            paper_trade_id, session_date, attempt
        )
        if use_market:
            limit_price = 0.0
            order_type = ORDER_MARKET
        else:
            # Buffer below bid (more conservative = better fill for SELL)
            limit_price = round(bid_px * (1 - self._cfg.exit_price_buffer_pct / 100), 2)
            order_type = ORDER_LIMIT

        record = OrderRecord(
            order_record_id  = str(uuid.uuid4()),
            paper_trade_id   = paper_trade_id,
            live_trade_id    = live_trade_id,
            correlation_id   = correlation_id,
            purpose          = f"EXIT:{attempt}",
            security_id      = str(security_id),
            exchange_segment = exchange_segment,
            transaction_type = TXN_SELL,
            requested_qty    = quantity,
            product_type     = PRODUCT_INTRADAY,
            order_type       = order_type,
            limit_price      = limit_price,
            state            = LiveOrderState.PREPARED,
            created_at       = _now_ist().isoformat(),
        )
        self._orders[record.order_record_id] = record
        return record

    # ── Idempotency check ────────────────────────────────────────────────────────

    def check_already_submitted(self, paper_trade_id: str) -> dict | None:
        """Return the existing intent record if this paper trade's entry was already submitted."""
        return self._registry.get_entry(paper_trade_id)

    def resolve_unknown_submission(self, record: OrderRecord) -> bool:
        """When submission outcome is unknown, query Dhan by correlation_id.

        Returns True if the order was found (state updated).
        Returns False if still unknown.
        """
        try:
            status = self._client.get_order_by_correlation_id(record.correlation_id)
            if status is None:
                return False
            self._update_from_broker_status(record, status)
            self._log(
                f"  ✓ SUBMISSION_UNKNOWN resolved: order {record.broker_order_id} "
                f"= {record.state}"
            )
            return True
        except (DhanAuthError, DhanError):
            return False

    # ── Order submission ─────────────────────────────────────────────────────────

    def submit_order(self, record: OrderRecord) -> bool:
        """Submit an order to Dhan. Returns True if submitted (not necessarily filled).

        SAFETY:
        1. Register intent BEFORE submission (crash-safe: if we crash after register
           but before API call, the registry will prevent duplicate on restart).
        2. Never retry a timed-out order without first calling resolve_unknown_submission.
        """
        now = _now_ist()

        # Step 1: Register intent (persist before API call)
        record.state = LiveOrderState.SUBMITTING
        record.submitted_at = now.isoformat()
        self._registry.register_intent(record.paper_trade_id, record.purpose, record)
        self._write_order_event(record, "SUBMITTING", now)

        # Step 2: Submit to Dhan
        try:
            result: PlaceOrderResult = self._client.place_order(
                security_id      = record.security_id,
                exchange_segment = record.exchange_segment,
                transaction_type = record.transaction_type,
                quantity         = record.requested_qty,
                order_type       = record.order_type,
                product_type     = record.product_type,
                price            = record.limit_price,
                correlation_id   = record.correlation_id,
                should_slice     = record.requested_qty > self._cfg.freeze_quantity,
            )
        except DhanAuthError:
            record.state = LiveOrderState.FAILED
            record.rejection_reason = "AUTH_FAILURE"
            self._write_order_event(record, "FAILED", _now_ist())
            raise

        # Step 3: Handle result
        if result.success and result.order_id:
            record.broker_order_id = result.order_id
            record.state = LiveOrderState.PENDING
            record.pending_qty = record.requested_qty
            self._registry.update_broker_order_id(
                record.paper_trade_id, record.purpose, result.order_id, str(LiveOrderState.PENDING)
            )
            self._write_order_event(record, "PENDING", _now_ist())
            self._log(
                f"  📤 ORDER SUBMITTED: {record.transaction_type} {record.requested_qty} "
                f"@ ₹{record.limit_price:.2f} → Dhan ID {result.order_id}"
            )
            return True
        else:
            record.state = LiveOrderState.REJECTED
            record.rejection_reason = result.error_message or result.error_code
            self._write_order_event(record, "REJECTED", _now_ist())
            self._log(
                f"  ❌ ORDER REJECTED: {result.error_code} {result.error_message}"
            )
            return False

    # ── Order monitoring ─────────────────────────────────────────────────────────

    def poll_order_status(self, record: OrderRecord) -> bool:
        """Query Dhan for current order status. Returns True if state changed."""
        if record.is_terminal:
            return False
        if not record.broker_order_id:
            # Try to resolve via correlation ID
            return self.resolve_unknown_submission(record)

        try:
            status = self._client.get_order_by_id(record.broker_order_id)
            if status is None:
                return False
            prev_state = record.state
            self._update_from_broker_status(record, status)
            return record.state != prev_state
        except DhanError:
            return False

    def _update_from_broker_status(self, record: OrderRecord, status: OrderStatus) -> None:
        """Update order record from a broker OrderStatus response."""
        now = _now_ist()
        record.broker_order_id = status.order_id
        record.exchange_order_id = status.exchange_order_id
        record.filled_qty = status.filled_qty
        record.pending_qty = status.pending_qty
        record.avg_fill_price = status.average_price
        record.updated_at = now.isoformat()

        old_state = record.state

        broker_status = status.order_status.upper()
        if broker_status in ("TRADED",):
            record.state = LiveOrderState.FILLED
            record.filled_at = now.isoformat()
        elif broker_status in ("PARTIAL",):
            record.state = LiveOrderState.PARTIALLY_FILLED
        elif broker_status in ("PENDING", "TRANSIT"):
            record.state = LiveOrderState.PENDING
        elif broker_status in ("REJECTED",):
            record.state = LiveOrderState.REJECTED
            record.rejection_reason = broker_status
        elif broker_status in ("CANCELLED",):
            record.state = LiveOrderState.CANCELLED
        elif broker_status in ("EXPIRED",):
            record.state = LiveOrderState.EXPIRED

        if record.state != old_state:
            self._write_order_event(record, str(record.state), now)

    def cancel_order(self, record: OrderRecord) -> bool:
        """Submit a cancel request for a pending order."""
        if not record.broker_order_id or record.is_terminal:
            return False
        try:
            self._client.cancel_order(record.broker_order_id)
            record.state = LiveOrderState.CANCEL_PENDING
            self._write_order_event(record, "CANCEL_PENDING", _now_ist())
            return True
        except DhanError:
            return False

    def reprice_order(self, record: OrderRecord, new_price: float) -> bool:
        """Reprice an unfilled LIMIT order."""
        if record.reprice_count >= self._cfg.max_reprice_attempts:
            self._log(
                f"  ! ORDER REPRICE LIMIT: {record.broker_order_id} "
                f"reached max {self._cfg.max_reprice_attempts} reprices"
            )
            return False
        if not record.broker_order_id or record.is_terminal:
            return False
        try:
            self._client.modify_order(
                order_id    = record.broker_order_id,
                order_type  = record.order_type,
                quantity    = record.requested_qty - record.filled_qty,
                price       = new_price,
            )
            record.limit_price = new_price
            record.reprice_count += 1
            record.last_reprice_at = _now_ist().isoformat()
            record.state = LiveOrderState.MODIFY_PENDING
            self._write_order_event(record, "REPRICED", _now_ist(),
                                    extra={"new_price": new_price})
            return True
        except DhanError:
            return False

    # ── Persistence ─────────────────────────────────────────────────────────────

    def _write_order_event(
        self,
        record: OrderRecord,
        event_type: str,
        now: pd.Timestamp,
        extra: dict | None = None,
    ) -> None:
        """Append an order event to the daily orders JSONL log."""
        try:
            day = now.strftime("%Y-%m-%d")
            year = now.strftime("%Y")
            month = now.strftime("%m")
            path = self._reports_dir / year / month / day / "orders.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "schema_version"   : "1.0",
                "event_type"       : event_type,
                "timestamp_ist"    : now.isoformat(),
                "timestamp_utc"    : now.tz_convert("UTC").isoformat(),
                "order_record_id"  : record.order_record_id,
                "paper_trade_id"   : record.paper_trade_id,
                "live_trade_id"    : record.live_trade_id,
                "broker_order_id"  : record.broker_order_id,
                "correlation_id"   : record.correlation_id,
                "purpose"          : record.purpose,
                "security_id"      : record.security_id,
                "exchange_segment" : record.exchange_segment,
                "transaction_type" : record.transaction_type,
                "requested_qty"    : record.requested_qty,
                "filled_qty"       : record.filled_qty,
                "pending_qty"      : record.pending_qty,
                "limit_price"      : record.limit_price,
                "avg_fill_price"   : record.avg_fill_price,
                "state"            : str(record.state),
                "reprice_count"    : record.reprice_count,
            }
            if extra:
                event.update(extra)
            with path.open("a") as f:
                f.write(json.dumps(event, default=str) + "\n")
        except OSError:
            pass  # logging failure must never block trading

    def get_order(self, order_record_id: str) -> OrderRecord | None:
        return self._orders.get(order_record_id)

    def all_active_orders(self) -> list[OrderRecord]:
        return [o for o in self._orders.values() if o.is_active]

    def snapshot(self) -> list[dict]:
        """Return all order records as dicts for the dashboard."""
        return [o.to_dict() for o in self._orders.values()]

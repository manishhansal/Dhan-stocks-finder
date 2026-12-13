"""DhanHQ v2 Trading Client — order management, funds, positions, reconciliation.

This module wraps the DhanHQ REST API for all trading operations.
It is a SEPARATE class from DhanClient (which is market-data only).

Security rules:
- No credentials are stored in module state.
- Credentials are only held in the DhanTradingClient instance.
- Credentials must never appear in logs, error messages, or return values.
- All order placements go through idempotency checks.

API reference: https://api.dhan.co/v2/
SDK reference: https://github.com/dhan-oss/DhanHQ-py
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from .dhan_client import IST, DhanAuthError, DhanError

BASE = "https://api.dhan.co/v2"

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Product types for intraday F&O option buying
PRODUCT_INTRADAY = "INTRADAY"

# Order types
ORDER_LIMIT = "LIMIT"
ORDER_MARKET = "MARKET"
ORDER_SL = "STOP_LOSS"
ORDER_SLM = "STOP_LOSS_MARKET"

# Transaction types
TXN_BUY = "BUY"
TXN_SELL = "SELL"

# Validity
VALIDITY_DAY = "DAY"
VALIDITY_IOC = "IOC"

# Dhan order status values (from SDK)
ORDER_STATUS_TRANSIT = "TRANSIT"
ORDER_STATUS_PENDING = "PENDING"
ORDER_STATUS_PARTIAL = "PARTIAL"
ORDER_STATUS_TRADED = "TRADED"
ORDER_STATUS_REJECTED = "REJECTED"
ORDER_STATUS_CANCELLED = "CANCELLED"
ORDER_STATUS_EXPIRED = "EXPIRED"

# Terminal states: no further changes expected
ORDER_TERMINAL_STATES = frozenset({
    ORDER_STATUS_TRADED,
    ORDER_STATUS_REJECTED,
    ORDER_STATUS_CANCELLED,
    ORDER_STATUS_EXPIRED,
})

# Active states: order is live on exchange
ORDER_ACTIVE_STATES = frozenset({
    ORDER_STATUS_TRANSIT,
    ORDER_STATUS_PENDING,
    ORDER_STATUS_PARTIAL,
})


# ---------------------------------------------------------------------------
# Rate limiters
# ---------------------------------------------------------------------------

class _RateLimiter:
    """Simple token-bucket rate limiter (minimum gap between requests)."""

    def __init__(self, min_gap_s: float):
        self._gap = min_gap_s
        self._last: float = 0.0

    def wait(self) -> None:
        wait = self._gap - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

@dataclass
class FundLimits:
    """Parsed fund limit response from Dhan."""
    available_balance: float
    sod_limit: float
    collateral: float
    receivable: float
    utilized: float
    blocked_payout: float
    withdrawable: float
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dhan(cls, data: dict) -> "FundLimits":
        return cls(
            available_balance = float(data.get("availabelBalance", 0) or 0),
            sod_limit         = float(data.get("sodLimit", 0) or 0),
            collateral        = float(data.get("collateralAmount", 0) or 0),
            receivable        = float(data.get("receiveableAmount", 0) or 0),
            utilized          = float(data.get("utilizedAmount", 0) or 0),
            blocked_payout    = float(data.get("blockedPayoutAmount", 0) or 0),
            withdrawable      = float(data.get("withdrawableBalance", 0) or 0),
            raw               = {k: v for k, v in data.items() if k != "dhanClientId"},
        )


@dataclass
class BrokerPosition:
    """Parsed position from Dhan /positions response."""
    security_id: str
    trading_symbol: str
    exchange_segment: str
    product_type: str
    position_type: str    # "LONG" or "SHORT"
    buy_avg: float
    sell_avg: float
    buy_qty: int
    sell_qty: int
    net_qty: int           # positive = net long, negative = net short
    realized_pnl: float
    unrealized_pnl: float
    multiplier: int
    day_buy_qty: int
    day_sell_qty: int
    drv_expiry_date: str
    drv_option_type: str   # "CALL", "PUT", ""
    drv_strike_price: float
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dhan(cls, data: dict) -> "BrokerPosition":
        return cls(
            security_id      = str(data.get("securityId", "")),
            trading_symbol   = str(data.get("tradingSymbol", "")),
            exchange_segment = str(data.get("exchangeSegment", "")),
            product_type     = str(data.get("productType", "")),
            position_type    = str(data.get("positionType", "")),
            buy_avg          = float(data.get("buyAvg", 0) or 0),
            sell_avg         = float(data.get("sellAvg", 0) or 0),
            buy_qty          = int(data.get("buyQty", 0) or 0),
            sell_qty         = int(data.get("sellQty", 0) or 0),
            net_qty          = int(data.get("netQty", 0) or 0),
            realized_pnl     = float(data.get("realizedProfit", 0) or 0),
            unrealized_pnl   = float(data.get("unrealizedProfit", 0) or 0),
            multiplier       = int(data.get("multiplier", 1) or 1),
            day_buy_qty      = int(data.get("dayBuyQty", 0) or 0),
            day_sell_qty     = int(data.get("daySellQty", 0) or 0),
            drv_expiry_date  = str(data.get("drvExpiryDate", "") or ""),
            drv_option_type  = str(data.get("drvOptionType", "") or ""),
            drv_strike_price = float(data.get("drvStrikePrice", 0) or 0),
            raw              = {k: v for k, v in data.items() if k != "dhanClientId"},
        )


@dataclass
class OrderStatus:
    """Parsed order status from Dhan order book."""
    order_id: str
    correlation_id: str
    order_status: str
    transaction_type: str
    exchange_segment: str
    product_type: str
    order_type: str
    validity: str
    trading_symbol: str
    security_id: str
    quantity: int
    filled_qty: int
    pending_qty: int
    price: float
    trigger_price: float
    average_price: float
    create_time: str
    update_time: str
    exchange_order_id: str
    raw: dict = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.order_status in ORDER_TERMINAL_STATES

    @property
    def is_active(self) -> bool:
        return self.order_status in ORDER_ACTIVE_STATES

    @property
    def is_fully_filled(self) -> bool:
        return self.order_status == ORDER_STATUS_TRADED and self.pending_qty == 0

    @property
    def is_partially_filled(self) -> bool:
        return self.order_status == ORDER_STATUS_PARTIAL and self.filled_qty > 0

    @classmethod
    def from_dhan(cls, data: dict) -> "OrderStatus":
        return cls(
            order_id          = str(data.get("orderId", "")),
            correlation_id    = str(data.get("correlationId", "") or ""),
            order_status      = str(data.get("orderStatus", "")),
            transaction_type  = str(data.get("transactionType", "")),
            exchange_segment  = str(data.get("exchangeSegment", "")),
            product_type      = str(data.get("productType", "")),
            order_type        = str(data.get("orderType", "")),
            validity          = str(data.get("validity", "")),
            trading_symbol    = str(data.get("tradingSymbol", "")),
            security_id       = str(data.get("securityId", "")),
            quantity          = int(data.get("quantity", 0) or 0),
            filled_qty        = int(data.get("filledQty", 0) or 0),
            pending_qty       = int(data.get("pendingQty", 0) or 0),
            price             = float(data.get("price", 0) or 0),
            trigger_price     = float(data.get("triggerPrice", 0) or 0),
            average_price     = float(data.get("averageTradedPrice", 0) or 0),
            create_time       = str(data.get("createTime", "") or ""),
            update_time       = str(data.get("updateTime", "") or ""),
            exchange_order_id = str(data.get("exchangeOrderId", "") or ""),
            raw               = {k: v for k, v in data.items() if k not in ("dhanClientId",)},
        )


@dataclass
class TradeExecution:
    """Single execution (fill) from the trade book."""
    order_id: str
    exchange_order_id: str
    exchange_trade_id: str
    transaction_type: str
    exchange_segment: str
    product_type: str
    trading_symbol: str
    security_id: str
    traded_quantity: int
    traded_price: float
    trade_time: str
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dhan(cls, data: dict) -> "TradeExecution":
        return cls(
            order_id           = str(data.get("orderId", "")),
            exchange_order_id  = str(data.get("exchangeOrderId", "") or ""),
            exchange_trade_id  = str(data.get("exchangeTradeId", "") or ""),
            transaction_type   = str(data.get("transactionType", "")),
            exchange_segment   = str(data.get("exchangeSegment", "")),
            product_type       = str(data.get("productType", "")),
            trading_symbol     = str(data.get("tradingSymbol", "")),
            security_id        = str(data.get("securityId", "")),
            traded_quantity    = int(data.get("tradedQuantity", 0) or 0),
            traded_price       = float(data.get("tradedPrice", 0) or 0),
            trade_time         = str(data.get("createTime", "") or ""),
            raw                = {k: v for k, v in data.items() if k not in ("dhanClientId",)},
        )


@dataclass
class PlaceOrderResult:
    """Result of an order placement attempt."""
    success: bool
    order_id: str           # broker order ID ("" if failed)
    correlation_id: str     # the correlation ID we sent
    raw_response: dict = field(default_factory=dict)
    error_code: str = ""
    error_type: str = ""
    error_message: str = ""


# ---------------------------------------------------------------------------
# Main client
# ---------------------------------------------------------------------------

class DhanTradingClient:
    """DhanHQ v2 trading API client.

    Provides order management, funds/margin APIs, positions, and trade book.
    Authentication: client_id + access_token passed at construction.
    Credentials are NEVER logged or included in return values.

    Usage:
        client = DhanTradingClient(client_id, access_token)
        funds = client.get_fund_limits()
        result = client.place_order(...)
    """

    def __init__(
        self,
        client_id: str,
        access_token: str,
        timeout: float = 15.0,
        order_rate_s: float = 0.1,     # 10 orders/second max
        funds_rate_s: float = 0.5,     # 2 fund queries/second
        positions_rate_s: float = 0.5,
        trades_rate_s: float = 0.5,
    ):
        if not client_id or not access_token:
            raise ValueError("client_id and access_token are required")

        self._client_id = client_id
        # Store token reference but never log/serialize it
        self._s = requests.Session()
        self._s.headers.update({
            "access-token": access_token,
            "client-id": client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.timeout = timeout

        # Per-bucket rate limiters
        self._rate = {
            "order"    : _RateLimiter(order_rate_s),
            "funds"    : _RateLimiter(funds_rate_s),
            "position" : _RateLimiter(positions_rate_s),
            "trade"    : _RateLimiter(trades_rate_s),
        }

        # Request statistics (no credentials in here)
        self.stats: dict[str, int] = {
            "orders_placed": 0,
            "orders_modified": 0,
            "orders_cancelled": 0,
            "fund_queries": 0,
            "position_queries": 0,
            "trade_queries": 0,
            "auth_errors": 0,
            "api_errors": 0,
            "retries": 0,
        }

    # -- transport ---------------------------------------------------------------

    @staticmethod
    def _should_retry(status: int) -> bool:
        return status == 429 or status >= 500

    def _get(self, path: str, bucket: str = "order", retries: int = 3) -> dict:
        for attempt in range(retries):
            self._rate[bucket].wait()
            try:
                r = self._s.get(f"{BASE}{path}", timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise DhanError(f"GET {path}: network error: {e}") from e
                self.stats["retries"] += 1
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403):
                self.stats["auth_errors"] += 1
                raise DhanAuthError(f"GET {path}: auth failed ({r.status_code})")
            if self._should_retry(r.status_code):
                self.stats["retries"] += 1
                time.sleep(2.0 * (attempt + 1))
                continue
            self.stats["api_errors"] += 1
            raise DhanError(f"GET {path}: {r.status_code}: {r.text[:200]}")
        raise DhanError(f"GET {path}: retries exhausted")

    def _post(self, path: str, payload: dict, bucket: str = "order", retries: int = 3) -> dict:
        # dhanClientId is required by the Dhan API (from SDK)
        payload = {**payload, "dhanClientId": self._client_id}
        for attempt in range(retries):
            self._rate[bucket].wait()
            try:
                r = self._s.post(f"{BASE}{path}", json=payload, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise DhanError(f"POST {path}: network error: {e}") from e
                self.stats["retries"] += 1
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403):
                self.stats["auth_errors"] += 1
                raise DhanAuthError(f"POST {path}: auth failed ({r.status_code})")
            if self._should_retry(r.status_code):
                self.stats["retries"] += 1
                time.sleep(2.0 * (attempt + 1))
                continue
            self.stats["api_errors"] += 1
            raise DhanError(f"POST {path}: {r.status_code}: {r.text[:200]}")
        raise DhanError(f"POST {path}: retries exhausted")

    def _put(self, path: str, payload: dict, bucket: str = "order") -> dict:
        payload = {**payload, "dhanClientId": self._client_id}
        self._rate[bucket].wait()
        try:
            r = self._s.put(f"{BASE}{path}", json=payload, timeout=self.timeout)
        except requests.RequestException as e:
            raise DhanError(f"PUT {path}: network error: {e}") from e
        if r.status_code == 200:
            return r.json()
        if r.status_code in (401, 403):
            self.stats["auth_errors"] += 1
            raise DhanAuthError(f"PUT {path}: auth failed")
        self.stats["api_errors"] += 1
        raise DhanError(f"PUT {path}: {r.status_code}: {r.text[:200]}")

    def _delete(self, path: str, bucket: str = "order") -> dict:
        self._rate[bucket].wait()
        try:
            r = self._s.delete(f"{BASE}{path}", timeout=self.timeout)
        except requests.RequestException as e:
            raise DhanError(f"DELETE {path}: network error: {e}") from e
        if r.status_code == 200:
            return r.json()
        if r.status_code in (401, 403):
            self.stats["auth_errors"] += 1
            raise DhanAuthError(f"DELETE {path}: auth failed")
        self.stats["api_errors"] += 1
        raise DhanError(f"DELETE {path}: {r.status_code}: {r.text[:200]}")

    # -- api error logging (api-errors.jsonl) ------------------------------------

    def set_reports_dir(self, reports_dir: "Path") -> None:
        """Optional: set a directory for api-errors.jsonl audit log."""
        self._reports_dir = reports_dir

    def _log_api_error(self, path: str, method: str, error_code: str, detail: str) -> None:
        """Append an API error event to api-errors.jsonl if reports_dir is configured."""
        reports_dir = getattr(self, "_reports_dir", None)
        if reports_dir is None:
            return
        try:
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo as _ZI
            now = _dt.now(_ZI("Asia/Kolkata"))
            day = now.strftime("%Y-%m-%d")
            path_j = (
                reports_dir / now.strftime("%Y") / now.strftime("%m") / day / "api-errors.jsonl"
            )
            path_j.parent.mkdir(parents=True, exist_ok=True)
            import json as _json
            event = {
                "timestamp_ist": now.isoformat(),
                "endpoint"     : path,
                "method"       : method,
                "error_code"   : error_code,
                "detail"       : detail[:200],
            }
            with path_j.open("a") as f:
                f.write(_json.dumps(event) + "\n")
        except Exception:
            pass  # logging failure must never disrupt trading

    # -- authentication ----------------------------------------------------------

    def verify_connection(self) -> tuple[bool, str]:
        """Verify credentials by calling /fundlimit (read-only).

        Returns (ok, reason). Never raises — catches all errors.
        Does NOT log the access token.
        """
        try:
            self.get_fund_limits()
            return True, "OK"
        except DhanAuthError:
            return False, "AUTH_FAILED"
        except DhanError as e:
            return False, f"API_ERROR: {str(e)[:80]}"
        except Exception as e:
            return False, f"UNEXPECTED: {type(e).__name__}"

    # -- funds and margin --------------------------------------------------------

    def get_fund_limits(self) -> FundLimits:
        """GET /fundlimit — available balance, margin utilized, collateral."""
        self.stats["fund_queries"] += 1
        data = self._get("/fundlimit", bucket="funds")
        return FundLimits.from_dhan(data)

    def calculate_margin(
        self,
        security_id: str,
        exchange_segment: str,
        transaction_type: str,
        quantity: int,
        product_type: str,
        price: float,
        trigger_price: float = 0.0,
    ) -> dict:
        """POST /margincalculator — required margin for a proposed order."""
        return self._post("/margincalculator", {
            "securityId"     : security_id,
            "exchangeSegment": exchange_segment.upper(),
            "transactionType": transaction_type.upper(),
            "quantity"       : int(quantity),
            "productType"    : product_type.upper(),
            "price"          : float(price),
            "triggerPrice"   : float(trigger_price),
        }, bucket="funds")

    # -- order management --------------------------------------------------------

    def place_order(
        self,
        security_id: str,
        exchange_segment: str,
        transaction_type: str,
        quantity: int,
        order_type: str,
        product_type: str,
        price: float,
        correlation_id: str,
        trigger_price: float = 0.0,
        disclosed_quantity: int = 0,
        validity: str = VALIDITY_DAY,
        should_slice: bool = False,
    ) -> PlaceOrderResult:
        """POST /orders — place a new order.

        IMPORTANT:
        - correlation_id must be deterministic (derived from paper_trade_id).
        - Before calling, the caller MUST check the execution intent registry.
        - This method does NOT check for duplicates — the caller must do that.
        - Retry on network timeout ONLY after confirming the original order was not received
          (via get_order_by_correlation_id).

        Returns PlaceOrderResult with success flag and order_id.
        Never raises for rejection/validation errors — only for auth/network.
        """
        payload = {
            "transactionType"  : transaction_type.upper(),
            "exchangeSegment"  : exchange_segment.upper(),
            "productType"      : product_type.upper(),
            "orderType"        : order_type.upper(),
            "validity"         : validity.upper(),
            "securityId"       : str(security_id),
            "quantity"         : int(quantity),
            "disclosedQuantity": int(disclosed_quantity),
            "price"            : float(price),
            "afterMarketOrder" : False,
            "triggerPrice"     : float(trigger_price),
            "correlationId"    : str(correlation_id),
        }
        endpoint = "/orders/slicing" if should_slice else "/orders"
        try:
            resp = self._post(endpoint, payload, bucket="order", retries=1)
            # SDK format: {"status": "success", "data": {"orderId": "..."}, "remarks": ""}
            if isinstance(resp, dict) and resp.get("status") == "success":
                data = resp.get("data") or resp
                order_id = str(data.get("orderId", "") or data.get("order_id", ""))
                self.stats["orders_placed"] += 1
                return PlaceOrderResult(
                    success        = True,
                    order_id       = order_id,
                    correlation_id = correlation_id,
                    raw_response   = {k: v for k, v in (data or {}).items()
                                      if k not in ("dhanClientId",)},
                )
            # Failure response
            remarks = resp.get("remarks") or {}
            if isinstance(remarks, str):
                remarks = {"error_message": remarks}
            return PlaceOrderResult(
                success        = False,
                order_id       = "",
                correlation_id = correlation_id,
                raw_response   = {k: v for k, v in resp.items()
                                  if k not in ("dhanClientId",)},
                error_code     = str(remarks.get("error_code", "")),
                error_type     = str(remarks.get("error_type", "")),
                error_message  = str(remarks.get("error_message", "")),
            )
        except DhanAuthError:
            raise
        except DhanError as e:
            return PlaceOrderResult(
                success        = False,
                order_id       = "",
                correlation_id = correlation_id,
                error_message  = str(e)[:200],
            )

    def modify_order(
        self,
        order_id: str,
        order_type: str,
        quantity: int,
        price: float,
        trigger_price: float = 0.0,
        disclosed_quantity: int = 0,
        validity: str = VALIDITY_DAY,
        leg_name: str = "",
    ) -> dict:
        """PUT /orders/{order-id} — modify a pending order."""
        payload = {
            "orderId"           : str(order_id),
            "orderType"         : order_type.upper(),
            "legName"           : leg_name,
            "quantity"          : int(quantity),
            "price"             : float(price),
            "disclosedQuantity" : int(disclosed_quantity),
            "triggerPrice"      : float(trigger_price),
            "validity"          : validity.upper(),
        }
        result = self._put(f"/orders/{order_id}", payload)
        self.stats["orders_modified"] += 1
        return result

    def cancel_order(self, order_id: str) -> dict:
        """DELETE /orders/{order-id} — cancel a pending order."""
        result = self._delete(f"/orders/{order_id}")
        self.stats["orders_cancelled"] += 1
        return result

    def get_order_list(self) -> list[OrderStatus]:
        """GET /orders — today's order book."""
        resp = self._get("/orders", bucket="order")
        data = resp if isinstance(resp, list) else resp.get("data", [])
        if not data:
            return []
        return [OrderStatus.from_dhan(o) for o in data if isinstance(o, dict)]

    def get_order_by_id(self, order_id: str) -> OrderStatus | None:
        """GET /orders/{order-id} — single order status."""
        try:
            resp = self._get(f"/orders/{order_id}", bucket="order")
            # Dhan returns a list when the order-id is not found (all-orders fallback
            # response).  Treat any non-dict response as "not found".
            if not isinstance(resp, dict):
                return None
            data = resp if "orderId" in resp else resp.get("data")
            if data and isinstance(data, dict):
                return OrderStatus.from_dhan(data)
            return None
        except DhanError:
            return None

    def get_order_by_correlation_id(self, correlation_id: str) -> OrderStatus | None:
        """GET /orders/external/{correlationId} — idempotency check.

        Use this BEFORE retrying a timed-out order placement to check if the
        original request was actually received by Dhan.
        """
        try:
            resp = self._get(f"/orders/external/{correlation_id}", bucket="order")
            if not isinstance(resp, dict):
                return None
            data = resp if "orderId" in resp else resp.get("data")
            if data and isinstance(data, dict):
                return OrderStatus.from_dhan(data)
            return None
        except DhanError:
            return None

    # -- trade book --------------------------------------------------------------

    def get_trade_book(self) -> list[TradeExecution]:
        """GET /trades — all executed trades today."""
        self.stats["trade_queries"] += 1
        resp = self._get("/trades", bucket="trade")
        data = resp if isinstance(resp, list) else resp.get("data", [])
        if not data:
            return []
        return [TradeExecution.from_dhan(t) for t in data if isinstance(t, dict)]

    def get_trades_for_order(self, order_id: str) -> list[TradeExecution]:
        """GET /trades/{order-id} — fills for a specific order."""
        try:
            resp = self._get(f"/trades/{order_id}", bucket="trade")
            data = resp if isinstance(resp, list) else resp.get("data", [])
            if not data:
                return []
            return [TradeExecution.from_dhan(t) for t in data if isinstance(t, dict)]
        except DhanError:
            return []

    # -- positions ---------------------------------------------------------------

    def get_positions(self) -> list[BrokerPosition]:
        """GET /positions — all open intraday positions."""
        self.stats["position_queries"] += 1
        resp = self._get("/positions", bucket="position")
        data = resp if isinstance(resp, list) else resp.get("data", [])
        if not data:
            return []
        return [BrokerPosition.from_dhan(p) for p in data if isinstance(p, dict)]

    def find_position(
        self, security_id: str, exchange_segment: str
    ) -> BrokerPosition | None:
        """Find an open position for a specific security. Returns None if not found."""
        positions = self.get_positions()
        for pos in positions:
            if (pos.security_id == str(security_id)
                    and pos.exchange_segment == exchange_segment
                    and pos.net_qty != 0):
                return pos
        return None

    # -- trader control ----------------------------------------------------------

    def get_kill_switch_status(self) -> dict:
        """GET /killswitch — current kill switch state."""
        return self._get("/killswitch", bucket="order")

    def set_kill_switch(self, activate: bool) -> dict:
        """POST /killswitch — activate or deactivate the Dhan kill switch.

        WARNING: Activating the kill switch disables ALL trading for the entire
        Dhan account for the current trading day. This includes manual trades.
        This is a broker-level control, NOT the QuantEdge software emergency stop.
        Only activate when explicitly requested by the user via confirmed action.
        """
        action = "ACTIVATE" if activate else "DEACTIVATE"
        return self._post(f"/killswitch?killSwitchStatus={action}", {}, bucket="order")

    # -- helper: correlation ID generation ---------------------------------------

    @staticmethod
    def make_correlation_id(paper_trade_id: str, side: str, session_date: str) -> str:
        """Generate a deterministic 36-char correlation ID for a paper trade.

        The correlation ID is used for:
        1. Idempotency: if the same paper trade is submitted twice, Dhan can
           identify the duplicate via GET /orders/external/{correlationId}.
        2. Audit: linking the Dhan order to the paper trade in our records.

        Length is capped at 36 chars (Dhan's documented limit).
        """
        raw = f"{paper_trade_id}:{side}:{session_date}:ENTRY"
        return hashlib.sha256(raw.encode()).hexdigest()[:36]

    @staticmethod
    def make_exit_correlation_id(paper_trade_id: str, session_date: str, attempt: int = 0) -> str:
        """Deterministic correlation ID for the exit order."""
        raw = f"{paper_trade_id}:{session_date}:EXIT:{attempt}"
        return hashlib.sha256(raw.encode()).hexdigest()[:36]

    # -- helper: safe average fill price ----------------------------------------

    @staticmethod
    def average_fill_price(executions: list[TradeExecution]) -> float:
        """VWAP across multiple execution records (partial fills)."""
        total_qty = sum(e.traded_quantity for e in executions)
        if total_qty <= 0:
            return 0.0
        total_value = sum(e.traded_price * e.traded_quantity for e in executions)
        return round(total_value / total_qty, 2)

    # -- statistics (safe — no credentials) ------------------------------------

    def stats_snapshot(self) -> dict:
        """Return a copy of statistics. Never includes credentials."""
        return dict(self.stats)

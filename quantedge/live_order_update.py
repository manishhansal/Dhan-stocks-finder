"""Dhan Order Update WebSocket — real-time order status push (Section 10.2G).

Connects to wss://api-order-update.dhan.co to receive low-latency order
status events without polling. This is a SEPARATE connection from the
market data feed (ws_feed.py).

Protocol:
  Connection: wss://api-order-update.dhan.co?version=2&token={token}&clientId={id}&authType=2
  Messages: JSON objects pushed by Dhan when order state changes.

Received events include:
  - orderStatus: PENDING, PARTIAL, TRADED, REJECTED, CANCELLED, EXPIRED
  - orderId, correlationId, filledQty, pendingQty, averageTradedPrice, updateTime

Integration with LiveOrderManager:
  OrderUpdateFeed.set_callback(callback) where callback(event: dict) → None
  LiveTrader polls LiveOrderManager for order status.
  When OrderUpdateFeed receives an event, it calls the callback, which
  calls LiveOrderManager._update_from_broker_status() for fast fill notification.

Thread model:
  OrderUpdateFeed runs a daemon thread with its own asyncio event loop.
  Reconnects automatically with exponential backoff (same pattern as DhanFeed).

Fallback:
  REST polling via LiveOrderManager.poll_order_status() every 5 seconds
  covers any missed events during disconnection windows.

Important:
  REST order book reconciliation remains the source of truth.
  The WebSocket feed provides low-latency NOTIFICATION only.
  Never skip REST reconciliation because WebSocket is active.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Callable

try:
    import websockets
    import websockets.exceptions as ws_exc
    _AVAILABLE = True
except ImportError:
    _AVAILABLE = False

import ssl as _ssl
try:
    import certifi
    _SSL = _ssl.create_default_context(cafile=certifi.where())
except ImportError:
    _SSL = _ssl.create_default_context()

_ORDER_UPDATE_URL = "wss://api-order-update.dhan.co"

# Reconnect backoff (seconds)
_BACKOFF_INITIAL = 2.0
_BACKOFF_MAX     = 60.0

# Dhan server disconnect codes (same as market feed)
_DISC_CODES: dict[int, str] = {
    805: "max WebSocket connections exceeded",
    806: "Data API subscription required",
    807: "access token expired",
    808: "invalid client ID",
    809: "authentication failed",
}


class OrderUpdateFeedUnavailableError(RuntimeError):
    """Raised when the websockets package is not installed."""


class OrderUpdateFeed:
    """Non-blocking Dhan Order Update WebSocket feed.

    Receives real-time order status events and delivers them via callback.

    Usage in LiveTrader:
        feed = OrderUpdateFeed(client_id, access_token, log=print)
        feed.set_callback(live_trader.on_order_update_event)
        feed.start()
        # ...
        feed.stop()

    The callback receives a dict with the raw Dhan order update event.
    Example event:
        {
            "orderId": "112345678901",
            "correlationId": "abc123",
            "orderStatus": "TRADED",
            "filledQty": 50,
            "pendingQty": 0,
            "averageTradedPrice": 155.75,
            "securityId": "35001",
            "exchangeSegment": "NSE_FNO",
            "transactionType": "BUY",
            "updateTime": "2026-12-06 10:30:45"
        }
    """

    def __init__(
        self,
        client_id: str,
        access_token: str,
        log: Callable[..., None] = print,
    ):
        if not _AVAILABLE:
            raise OrderUpdateFeedUnavailableError(
                "websockets package not installed. Run: pip install websockets>=12.0"
            )
        self._client_id = client_id
        self._access_token = access_token
        self._log = log

        self._callback: Callable[[dict], None] | None = None
        self._running = False
        self._connected = False
        self._last_recv_mono: float = 0.0
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._backoff_s = _BACKOFF_INITIAL

        self.stats: dict[str, int | float] = {
            "events_received": 0,
            "errors"         : 0,
            "reconnects"     : 0,
        }

    # ── Public API ───────────────────────────────────────────────────────────

    def set_callback(self, callback: Callable[[dict], None]) -> None:
        """Set the function called on every order update event."""
        self._callback = callback

    def start(self) -> None:
        """Start the background order-update WebSocket thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="OrderUpdateFeed"
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal the background thread to stop."""
        self._running = False

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_connected(self) -> bool:
        return self._connected

    def age_s(self) -> float:
        """Seconds since the last received event (inf if never received)."""
        if self._last_recv_mono == 0.0:
            return float("inf")
        return time.monotonic() - self._last_recv_mono

    # ── Background asyncio loop ──────────────────────────────────────────────

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._connect_loop())

    async def _connect_loop(self) -> None:
        self._backoff_s = _BACKOFF_INITIAL
        while self._running:
            try:
                await self._session()
                self._backoff_s = _BACKOFF_INITIAL
            except Exception as e:
                self._connected = False
                self.stats["errors"] += 1
                self._log(
                    f"  ! OrderUpdateFeed: {type(e).__name__}: {e}. "
                    f"Reconnecting in {self._backoff_s:.0f}s…"
                )
                await asyncio.sleep(self._backoff_s)
                self._backoff_s = min(self._backoff_s * 2.0, _BACKOFF_MAX)
                self.stats["reconnects"] += 1

    async def _session(self) -> None:
        url = (
            f"{_ORDER_UPDATE_URL}"
            f"?version=2"
            f"&token={self._access_token}"
            f"&clientId={self._client_id}"
            f"&authType=2"
        )
        async with websockets.connect(
            url,
            ping_interval=20,
            ping_timeout=15,
            max_size=1_000_000,
            ssl=_SSL,
        ) as ws:
            self._connected = True
            self._log("  ✓ OrderUpdateFeed connected")
            while self._running:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=30.0)
                    self._handle_message(msg)
                except asyncio.TimeoutError:
                    pass  # Normal — no event in 30s; connection still alive
                except ws_exc.ConnectionClosed as e:
                    self._log(f"  ! OrderUpdateFeed connection closed: {e}")
                    self._connected = False
                    raise

    def _handle_message(self, raw: str | bytes) -> None:
        """Parse and dispatch an order update message."""
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            self.stats["errors"] += 1
            return

        self._last_recv_mono = time.monotonic()
        self.stats["events_received"] += 1

        # Check for server disconnect message
        if isinstance(event, dict) and event.get("type") == "disconnect":
            code = event.get("code", 0)
            msg  = _DISC_CODES.get(code, f"server disconnect code {code}")
            self._log(f"  ! OrderUpdateFeed server disconnect: {msg}")
            self._connected = False
            raise ConnectionError(msg)

        # Deliver to callback — must not raise
        if self._callback is not None:
            try:
                self._callback(event)
            except Exception as e:
                self._log(f"  ! OrderUpdateFeed callback error: {e}")

    # ── Status ───────────────────────────────────────────────────────────────

    def status_snapshot(self) -> dict:
        """Return current feed status for the dashboard."""
        return {
            "connected"       : self._connected,
            "running"         : self._running,
            "age_s"           : round(self.age_s(), 1),
            "events_received" : self.stats["events_received"],
            "reconnects"      : self.stats["reconnects"],
            "errors"          : self.stats["errors"],
        }

"""Dhan WebSocket market feed — zero-copy drop-in for the REST quote API.

Protocol (v2 — validated against dhanhq SDK 2.3.0):

Connection
    wss://api-feed.dhan.co?version=2&token={token}&clientId={id}&authType=2

Subscription (JSON sent after connect)
    {"RequestCode": 21, "InstrumentCount": N,
     "InstrumentList": [{"ExchangeSegment": "NSE_FNO", "SecurityId": "12345"}, ...]}

RequestCode mapping
    15 / 16 = Subscribe / Unsubscribe Ticker   (LTP + LTT only)
    17 / 18 = Subscribe / Unsubscribe Quote    (LTP + OHLC + volume + buy/sell qty)
    21 / 22 = Subscribe / Unsubscribe Full     (Quote + OI + 5-level depth)

We subscribe all instruments with Full (21) so OI is available on every packet.

Binary packet format (little-endian, first byte = packet type):
    type=2  Ticker   <BHBIfI>          16 bytes
    type=4  Quote    <BHBIfHIfIIIffff> 50 bytes
    type=8  Full     <BHBIfHIfIIIIIIffff100s> 162 bytes
    type=50 Server disconnect <BHBIH>  10 bytes

snapshot() returns exactly the same nested dict structure as DhanClient.quote()
so LiveEngine.ingest() needs no changes.

Thread model
    DhanFeed runs one daemon thread with its own asyncio event loop.
    snapshot() is O(n) copy protected by threading.Lock — safe from main thread.
    add_subscriptions() / remove_subscriptions() are non-blocking: they post
    changes to an asyncio.Queue that the background loop drains between messages.
"""
from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

try:
    import websockets
    import websockets.exceptions as ws_exc
    _WEBSOCKETS_AVAILABLE = True
except ImportError:
    _WEBSOCKETS_AVAILABLE = False

from .states import BackoffState, FeedState

# SSL context using certifi's CA bundle (required on macOS Python installs from python.org)
import ssl as _ssl
def _make_ssl_ctx() -> _ssl.SSLContext:
    try:
        import certifi
        ctx = _ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = _ssl.create_default_context()
    return ctx

_SSL_CTX = _make_ssl_ctx()

IST = ZoneInfo("Asia/Kolkata")

_WS_URL = "wss://api-feed.dhan.co"

# Binary exchange segment code → REST API segment string (from dhanhq SDK)
_EXCH_TO_SEG: dict[int, str] = {
    0: "IDX_I",
    1: "NSE_EQ",
    2: "NSE_FNO",
    3: "NSE_CURRENCY",
    4: "BSE_EQ",
    5: "MCX_COMM",
    7: "BSE_CURRENCY",
    8: "BSE_FNO",
}

# REST API segment string → subscription ExchangeSegment name
# (sent in JSON subscription messages; identical to the string values above)
_SEG_TO_EXCH_STR: dict[str, str] = {
    "IDX_I":        "IDX_I",
    "NSE_EQ":       "NSE_EQ",
    "NSE_FNO":      "NSE_FNO",
    "NSE_CURRENCY": "NSE_CURRENCY",
    "BSE_EQ":       "BSE_EQ",
    "MCX_COMM":     "MCX_COMM",
    "BSE_CURRENCY": "BSE_CURRENCY",
    "BSE_FNO":      "BSE_FNO",
}

# Reconnect backoff bounds (seconds)
_WS_BACKOFF_INITIAL_S: float = 2.0   # starting / reset-on-success delay
_WS_BACKOFF_MAX_S:     float = 60.0  # maximum delay (doubles on each failure, capped here)

# Disconnect error codes from the Dhan server
_DISC_CODES: dict[int, str] = {
    805: "max WebSocket connections exceeded",
    806: "Data API subscription required — upgrade your plan",
    807: "access token expired",
    808: "invalid client ID",
    809: "authentication failed — check credentials",
}


class FeedUnavailableError(RuntimeError):
    """Raised when dhanhq WebSocket library is not installed."""


class DhanFeed:
    """Non-blocking Dhan WebSocket market feed.

    Usage in run_live (via scanner.py):
        feed = DhanFeed(client_id, access_token, log=print)
        feed.start(initial_instruments)   # starts background daemon thread
        ...
        # Every poll cycle:
        data = feed.snapshot()            # dict[segment → dict[sid → quote]]
        feed.add_subscriptions(new_sids)  # adds newly discovered option IDs
        feed.remove_subscriptions(gone)   # removes expired subscriptions

    snapshot() returns the same format as DhanClient.quote() so LiveEngine.ingest()
    works unchanged. If the feed is unavailable the caller falls back to REST.
    """

    def __init__(self, client_id: str, access_token: str,
                 log: Callable[..., None] = print):
        if not _WEBSOCKETS_AVAILABLE:
            raise FeedUnavailableError(
                "websockets package not installed. Run: pip install websockets>=12.0"
            )
        self._client_id = client_id
        self._access_token = access_token
        self._log = log

        # Thread-safe quote store: segment → {security_id_str → quote_dict}
        self._data: dict[str, dict[str, dict]] = {}
        self._lock = threading.Lock()

        # Subscription state
        self._subscriptions: set[tuple[str, str]] = set()   # (seg, sid) currently subscribed
        self._sub_lock = threading.Lock()

        # asyncio queue for dynamic sub/unsub from the main thread
        # Created inside the background event loop to avoid cross-thread issues.
        self._sub_queue: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        # Connection health
        self._connected = False
        self._last_recv_mono: float = 0.0
        self._running = False
        self._thread: threading.Thread | None = None
        # Stored connection state — updated on start/stop/connect/disconnect transitions.
        # Does not reflect staleness (which is time-dependent and checked via feed_state()).
        # Use this for quick "is the feed socket connected?" checks without a parameter.
        self._connection_state: FeedState = FeedState.NOT_STARTED
        # Current reconnect backoff (seconds); _WS_BACKOFF_INITIAL_S initially, doubles on each
        # failure, capped at _WS_BACKOFF_MAX_S.
        self._backoff_s: float = _WS_BACKOFF_INITIAL_S
        # Stored BackoffState derived from _backoff_s; kept in sync whenever _backoff_s changes
        # so callers can observe the state without calling the property (avoids re-deriving).
        self._backoff_state: BackoffState = BackoffState.INITIAL

        # Telemetry
        self.stats: dict[str, int | float] = {
            "packets": 0, "errors": 0, "reconnects": 0, "subscribed": 0,
            "backoff_s": 2.0,
        }

    # ── public API ───────────────────────────────────────────────────────────

    @property
    def backoff_state(self) -> BackoffState:
        """Current reconnect backoff state derived from _backoff_s.

        INITIAL     — delay is at its initial/reset value (_WS_BACKOFF_INITIAL_S).
        BACKING_OFF — delay has grown but not yet reached the cap.
        MAX_BACKOFF — delay is at or above _WS_BACKOFF_MAX_S.
        """
        if self._backoff_s <= _WS_BACKOFF_INITIAL_S:
            return BackoffState.INITIAL
        if self._backoff_s >= _WS_BACKOFF_MAX_S:
            return BackoffState.MAX_BACKOFF
        return BackoffState.BACKING_OFF

    def start(self, instruments: Iterable[tuple[str, str]]) -> None:
        """Start the feed. instruments = iterable of (segment_str, security_id_str)."""
        with self._sub_lock:
            self._subscriptions = set(instruments)
        self._running = True
        self._connection_state = FeedState.CONNECTING
        self._thread = threading.Thread(target=self._run, daemon=True, name="DhanFeed")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._connection_state = FeedState.STOPPED

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def is_connected(self) -> bool:
        return self._connected

    @property
    def connection_state(self) -> FeedState:
        """Observable connection state updated on transitions (not staleness-aware).

        Unlike feed_state(stale_s), this does not need a stale_s parameter.
        It reflects whether the socket is connected; callers that need to know
        about staleness should use feed_state(stale_s) or is_usable(stale_s).
        """
        return self._connection_state

    def age_s(self) -> float:
        """Seconds since the last received binary packet (inf if never received)."""
        if self._last_recv_mono == 0.0:
            return float("inf")
        return time.monotonic() - self._last_recv_mono

    def feed_state(self, stale_s: float) -> FeedState:
        """Return the current connection and health state.

        stale_s: seconds without a received packet before the feed is considered STALE.
        Callers should use this method (or is_usable) rather than assembling the
        multi-part condition from _running / _connected / age_s() inline.
        """
        if not self._running:
            return FeedState.STOPPED if self._thread is not None else FeedState.NOT_STARTED
        if not self._connected:
            return FeedState.CONNECTING
        return FeedState.LIVE if self.age_s() < stale_s else FeedState.STALE

    def is_usable(self, stale_s: float) -> bool:
        """Return True when the feed is LIVE (connected and receiving recent packets).

        Equivalent to feed_state(stale_s) == FeedState.LIVE.  Use this in poll()
        and anywhere the previous three-part inline guard appeared.
        """
        return self.feed_state(stale_s) == FeedState.LIVE

    def snapshot(self) -> dict[str, dict[str, dict]]:
        """Return a deep copy of the current quote data so published snapshots are immutable.

        Format is identical to DhanClient.quote():
            {"NSE_FNO": {"12345": {"last_price": ..., "ohlc": {...}, ...}}}
        """
        with self._lock:
            return {
                seg: {sid: dict(quote) for sid, quote in sids.items()}
                for seg, sids in self._data.items()
            }

    def add_subscriptions(self, instruments: Iterable[tuple[str, str]]) -> None:
        """Thread-safe: subscribe to additional (segment, security_id) pairs."""
        new = set(instruments)
        with self._sub_lock:
            to_add = new - self._subscriptions
            self._subscriptions.update(to_add)
        if to_add and self._loop is not None and self._sub_queue is not None:
            asyncio.run_coroutine_threadsafe(
                self._sub_queue.put(("add", to_add)), self._loop
            )

    def remove_subscriptions(self, instruments: Iterable[tuple[str, str]]) -> None:
        """Thread-safe: unsubscribe from (segment, security_id) pairs."""
        gone = set(instruments)
        with self._sub_lock:
            to_remove = gone & self._subscriptions
            self._subscriptions.difference_update(to_remove)
        if to_remove and self._loop is not None and self._sub_queue is not None:
            asyncio.run_coroutine_threadsafe(
                self._sub_queue.put(("remove", to_remove)), self._loop
            )

    # ── background asyncio loop ──────────────────────────────────────────────

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._sub_queue = asyncio.Queue()
        self._loop.run_until_complete(self._connect_loop())

    async def _connect_loop(self) -> None:
        self._backoff_s = _WS_BACKOFF_INITIAL_S
        self.stats["backoff_s"] = self._backoff_s
        while self._running:
            try:
                await self._session()
                self._backoff_s = _WS_BACKOFF_INITIAL_S
                self._backoff_state = BackoffState.INITIAL
                self.stats["backoff_s"] = self._backoff_s
            except Exception as e:
                self._connected = False
                self._connection_state = FeedState.CONNECTING
                self.stats["errors"] += 1
                self._log(f"  ! DhanFeed: {type(e).__name__}: {e}. Reconnecting in {self._backoff_s:.0f}s…")
                await asyncio.sleep(min(self._backoff_s, _WS_BACKOFF_MAX_S))
                self._backoff_s = min(self._backoff_s * 2.0, _WS_BACKOFF_MAX_S)
                self._backoff_state = self.backoff_state   # re-derive from updated float
                self.stats["backoff_s"] = self._backoff_s
                self.stats["reconnects"] += 1

    async def _session(self) -> None:
        url = (f"{_WS_URL}?version=2"
               f"&token={self._access_token}"
               f"&clientId={self._client_id}"
               f"&authType=2")
        async with websockets.connect(
            url, ping_interval=20, ping_timeout=15, max_size=10_000_000,
            ssl=_SSL_CTX,
        ) as ws:
            self._connected = True
            self._connection_state = FeedState.LIVE
            with self._sub_lock:
                subs = set(self._subscriptions)
            await self._subscribe_batch(ws, subs, subscribe=True)
            self._log(f"  ✓ DhanFeed connected, subscribed {len(subs)} instruments")

            # Interleave message receive with subscription queue drain
            while self._running:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    self._handle_packet(msg)
                except asyncio.TimeoutError:
                    pass   # Normal — no message in 1s, check for pending subs

                # Drain subscription changes from the main thread
                while not self._sub_queue.empty():
                    action, items = await self._sub_queue.get()
                    await self._subscribe_batch(ws, items, subscribe=(action == "add"))

    async def _subscribe_batch(
        self, ws, instruments: set[tuple[str, str]], subscribe: bool
    ) -> None:
        """Send JSON sub/unsub messages in batches of 100.

        RequestCode: 21 = Subscribe Full, 22 = Unsubscribe Full.
        Full mode delivers LTP + OHLC + volume + OI + 5-level depth.
        """
        if not instruments:
            return
        req_code = 21 if subscribe else 22
        items = list(instruments)
        for i in range(0, len(items), 100):
            batch = items[i : i + 100]
            msg = {
                "RequestCode": req_code,
                "InstrumentCount": len(batch),
                "InstrumentList": [
                    {"ExchangeSegment": seg, "SecurityId": str(sid)}
                    for seg, sid in batch
                ],
            }
            await ws.send(json.dumps(msg))
        with self._sub_lock:
            self.stats["subscribed"] = len(self._subscriptions)

    # ── binary packet parsing ────────────────────────────────────────────────

    def _handle_packet(self, raw: bytes | str) -> None:
        if isinstance(raw, str):
            # JSON text frames are control / heartbeat responses; ignore
            return
        if len(raw) < 1:
            return
        try:
            first = struct.unpack('<B', raw[:1])[0]
            if first == 8:
                self._parse_full(raw)
            elif first == 4:
                self._parse_quote(raw)
            elif first == 2:
                self._parse_ticker(raw)
            elif first == 50:
                self._parse_disconnect(raw)
                return   # Will raise, triggering reconnect
            # Types 5=OI, 6=prev_close, 7=market_status — not needed separately
            self._last_recv_mono = time.monotonic()
            self.stats["packets"] += 1
        except (struct.error, KeyError, TypeError):
            self.stats["errors"] += 1
        except Exception:
            self.stats["errors"] += 1
            raise

    @staticmethod
    def _ltt_str(epoch: int) -> str:
        """Convert unix epoch → IST 'DD/MM/YYYY HH:MM:SS' (parse_quote format)."""
        try:
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(IST)
            return dt.strftime("%d/%m/%Y %H:%M:%S")
        except Exception:
            return ""

    @staticmethod
    def _seg(code: int) -> str:
        return _EXCH_TO_SEG.get(code, "NSE_FNO")

    def _update(self, seg: str, sid: int, fields: dict) -> None:
        """Thread-safe partial update of a single instrument's quote dict."""
        import time as _time
        sid_s = str(sid)
        with self._lock:
            seg_dict = self._data.setdefault(seg, {})
            if sid_s not in seg_dict:
                seg_dict[sid_s] = {}
            seg_dict[sid_s].update(fields)
            # Per-instrument freshness: monotonic receipt time for stale-quote detection.
            # Without this, get_ltp() can never detect a stale individual instrument
            # even when other instruments are receiving ticks on the same socket.
            seg_dict[sid_s]["_recv_mono"] = _time.monotonic()

    def _parse_ticker(self, data: bytes) -> None:
        # <BHBIfI> type, msg_len, exch, sid, LTP, LTT — 16 bytes
        if len(data) < 16:
            return
        _, _, exch, sid, ltp, ltt = struct.unpack('<BHBIfI', data[:16])
        self._update(self._seg(exch), sid, {
            "last_price": float(f"{ltp:.2f}"),
            "last_trade_time": self._ltt_str(ltt),
        })

    def _parse_quote(self, data: bytes) -> None:
        # <BHBIfHIfIIIffff> type, msg_len, exch, sid, LTP, LTQ, LTT, avg, vol, sell, buy, O, C, H, L — 50 bytes
        if len(data) < 50:
            return
        _, _, exch, sid, ltp, _, ltt, avg, vol, sell, buy, op, cl, hi, lo = \
            struct.unpack('<BHBIfHIfIIIffff', data[:50])
        self._update(self._seg(exch), sid, {
            "last_price":     float(f"{ltp:.2f}"),
            "volume":         int(vol),
            "average_price":  float(f"{avg:.2f}"),
            "ohlc": {
                "open":  float(f"{op:.2f}"),
                "close": float(f"{cl:.2f}"),   # previous close in Dhan OHLC
                "high":  float(f"{hi:.2f}"),
                "low":   float(f"{lo:.2f}"),
            },
            "buy_quantity":   int(buy),
            "sell_quantity":  int(sell),
            "last_trade_time": self._ltt_str(ltt),
        })

    def _parse_full(self, data: bytes) -> None:
        # <BHBIfHIfIIIIIIffff100s> — 162 bytes
        # Fields: type, msg_len, exch, sid, LTP, LTQ, LTT, avg, vol, sell, buy,
        #         OI, oi_hi, oi_lo, open, close, high, low, depth_bytes
        if len(data) < 162:
            return
        (_, _, exch, sid, ltp, _, ltt, avg, vol, sell, buy,
         oi, _, _, op, cl, hi, lo, _depth) = \
            struct.unpack('<BHBIfHIfIIIIIIffff100s', data[:162])

        # Parse best bid and ask from the 100-byte depth block.
        # Layout (DhanHQ v2): five interleaved 20-byte levels, each formatted as
        # <IIHHff> = bid_qty:uint32, ask_qty:uint32, (2 unused uint16), bid_px:float, ask_px:float
        # Best bid = first level at offset 0.
        bid_px: float = 0.0
        ask_px: float = 0.0
        bid_qty: int = 0
        ask_qty: int = 0
        try:
            if len(_depth) >= 20:
                import math as _m
                bid_q_raw, ask_q_raw, _h1, _h2, bid_p_raw, ask_p_raw = \
                    struct.unpack_from('<IIHHff', _depth, 0)
                if bid_p_raw > 0 and _m.isfinite(bid_p_raw):
                    bid_px = float(f"{bid_p_raw:.2f}")
                    bid_qty = int(bid_q_raw)
                if ask_p_raw > 0 and _m.isfinite(ask_p_raw):
                    ask_px = float(f"{ask_p_raw:.2f}")
                    ask_qty = int(ask_q_raw)
        except Exception:
            pass

        fields: dict = {
            "last_price":     float(f"{ltp:.2f}"),
            "volume":         int(vol),
            "oi":             int(oi),
            "average_price":  float(f"{avg:.2f}"),
            "ohlc": {
                "open":  float(f"{op:.2f}"),
                "close": float(f"{cl:.2f}"),
                "high":  float(f"{hi:.2f}"),
                "low":   float(f"{lo:.2f}"),
            },
            "buy_quantity":   int(buy),
            "sell_quantity":  int(sell),
            "last_trade_time": self._ltt_str(ltt),
        }
        # Store best bid/ask from depth when available
        if bid_px > 0:
            fields["bid_price"] = bid_px
            fields["bid_qty"] = bid_qty
        if ask_px > 0:
            fields["ask_price"] = ask_px
            fields["ask_qty"] = ask_qty

        self._update(self._seg(exch), sid, fields)

    def _parse_disconnect(self, data: bytes) -> None:
        if len(data) < 10:
            return
        _, _, _, _, code = struct.unpack('<BHBIH', data[:10])
        msg = _DISC_CODES.get(code, f"server disconnect {code}")
        self._log(f"  ! DhanFeed server disconnect: {msg}")
        self._connected = False
        self._connection_state = FeedState.CONNECTING
        raise ConnectionError(msg)

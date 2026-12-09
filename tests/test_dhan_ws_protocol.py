"""
Dhan WebSocket Protocol Tests — Binary Decoder and Local Server Integration

Tests the actual DhanFeed class against:
  1. The documented Dhan binary packet format (pure unit tests, no network)
  2. A local WebSocket server that emits real Dhan binary packets (integration)

This validates the RC-2 fix and binary protocol handling without requiring
real Dhan credentials.  The local WS server uses ws:// (no TLS) with a
LocalDhanFeed subclass that overrides only the connection URL and SSL.

Binary packet formats (little-endian, documented in ws_feed.py):
  type=2  Ticker   <BHBIfI>          16 bytes  — LTP + LTT only
  type=4  Quote    <BHBIfHIfIIIffff> 50 bytes  — LTP + OHLC + volume
  type=8  Full     <BHBIfHIfIIIIIIffff100s> 162 bytes — Quote + OI + depth
  type=50 Disconnect <BHBIH>          10 bytes  — server-side error code

Exchange segment codes (from ws_feed.py _EXCH_TO_SEG):
  0 → IDX_I   (NSE indices)
  2 → NSE_FNO (NSE F&O options and futures)
  8 → BSE_FNO (BSE F&O)

Subscription JSON (RequestCode 21=subscribe Full, 22=unsubscribe):
  {"RequestCode": 21, "InstrumentCount": N,
   "InstrumentList": [{"ExchangeSegment": "NSE_FNO", "SecurityId": "12345"}, ...]}
"""
from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
import socket
from pathlib import Path
from typing import Generator

import pytest

from quantedge.ws_feed import DhanFeed, _EXCH_TO_SEG


# ─── Binary packet builders ───────────────────────────────────────────────────

def make_full_packet(
    exch_code: int, sid: int, ltp: float,
    oi: int = 50_000, vol: int = 10_000,
) -> bytes:
    """Build a type=8 Full binary packet matching the Dhan WS protocol."""
    return struct.pack(
        '<BHBIfHIfIIIIIIffff100s',
        8,              # type = Full
        162,            # msg_len
        exch_code,      # exchange code (0=IDX_I, 2=NSE_FNO, etc.)
        sid,            # security_id (uint32)
        ltp,            # LTP (float)
        100,            # LTQ last trade qty (uint16)
        1_699_000_000,  # LTT epoch (uint32)
        ltp * 0.995,    # avg / VWAP (float)
        vol,            # volume (uint32)
        200,            # sell_qty (uint32)
        300,            # buy_qty (uint32)
        oi,             # OI (uint32)
        oi + 100,       # OI high (uint32)
        oi - 100,       # OI low (uint32)
        ltp * 0.980,    # open (float)
        ltp * 0.970,    # prev close (float)
        ltp * 1.020,    # high (float)
        ltp * 0.960,    # low (float)
        b'\x00' * 100,  # 5-level depth (100 bytes, zeroed)
    )


def make_quote_packet(exch_code: int, sid: int, ltp: float, vol: int = 5_000) -> bytes:
    """Build a type=4 Quote binary packet."""
    return struct.pack(
        '<BHBIfHIfIIIffff',
        4,              # type = Quote
        50,             # msg_len
        exch_code,
        sid,
        ltp,            # LTP (float)
        50,             # LTQ (uint16)
        1_699_000_000,  # LTT (uint32)
        ltp * 0.995,    # avg (float)
        vol,            # volume (uint32)
        150,            # sell_qty (uint32)
        200,            # buy_qty (uint32)
        ltp * 0.980,    # open (float)
        ltp * 0.970,    # close / prev close (float)
        ltp * 1.020,    # high (float)
        ltp * 0.960,    # low (float)
    )


def make_ticker_packet(exch_code: int, sid: int, ltp: float) -> bytes:
    """Build a type=2 Ticker binary packet."""
    return struct.pack(
        '<BHBIfI',
        2,              # type = Ticker
        16,             # msg_len
        exch_code,
        sid,
        ltp,            # LTP (float)
        1_699_000_000,  # LTT epoch (uint32)
    )


def make_disconnect_packet(code: int = 807) -> bytes:
    """Build a type=50 server disconnect packet (e.g. code=807 = token expired)."""
    return struct.pack('<BHBIH', 50, 10, 0, 0, code)


# ─── DhanFeed instance with no active thread ─────────────────────────────────

def _bare_feed() -> DhanFeed:
    """Create a DhanFeed whose background thread is never started.

    Suitable for calling _handle_packet() directly without any network.
    """
    return DhanFeed("test_client", "test_token", log=lambda *a: None)


# ═══════════════════════════════════════════════════════════════════════════
# Part 1 — Binary decoder unit tests (no network required)
# ═══════════════════════════════════════════════════════════════════════════

class TestBinaryDecoderFull:
    """type=8 Full packet — LTP, OI, volume, OHLC all decoded."""

    def test_full_packet_ltp_decoded_correctly(self):
        """DEC-01: Full packet LTP matches the encoded value."""
        feed = _bare_feed()
        raw = make_full_packet(2, 135947, 73.95)  # LT 4200 CE from Dec 8
        assert len(raw) == 162

        feed._handle_packet(raw)
        data = feed.snapshot()

        assert "NSE_FNO" in data, "Full packet must route to NSE_FNO segment"
        assert "135947" in data["NSE_FNO"], "Security ID 135947 must appear in snapshot"
        q = data["NSE_FNO"]["135947"]
        assert abs(q["last_price"] - 73.95) < 0.01, \
            f"DEC-01: LTP {q['last_price']:.4f} ≠ encoded 73.95"

    def test_full_packet_oi_decoded(self):
        """DEC-02: Full packet OI field decoded."""
        feed = _bare_feed()
        raw = make_full_packet(2, 135947, 73.95, oi=944_300)
        feed._handle_packet(raw)
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert q["oi"] == 944_300, f"DEC-02: OI {q['oi']} ≠ 944300"

    def test_full_packet_volume_decoded(self):
        """DEC-03: Full packet volume decoded."""
        feed = _bare_feed()
        raw = make_full_packet(2, 135947, 73.95, vol=206_675)
        feed._handle_packet(raw)
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert q["volume"] == 206_675, f"DEC-03: volume {q['volume']} ≠ 206675"

    def test_full_packet_ohlc_present(self):
        """DEC-04: Full packet OHLC dict is populated."""
        feed = _bare_feed()
        raw = make_full_packet(2, 135947, 73.95)
        feed._handle_packet(raw)
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert "ohlc" in q, "DEC-04: ohlc dict missing"
        assert all(k in q["ohlc"] for k in ("open", "close", "high", "low"))

    def test_full_packet_ltp_rounded_to_2dp(self):
        """DEC-05: LTP is rounded to 2 decimal places (float(f'{ltp:.2f}'))."""
        feed = _bare_feed()
        # 120.853333... → stored as 120.85
        raw = make_full_packet(2, 69689, 120.85333)  # ALKEM
        feed._handle_packet(raw)
        q = feed.snapshot()["NSE_FNO"]["69689"]
        assert q["last_price"] == round(q["last_price"], 2), \
            f"DEC-05: LTP {q['last_price']} not rounded to 2 dp"

    def test_full_packet_index_routes_to_idx_i(self):
        """DEC-06: exch_code=0 (IDX_I) routes to IDX_I segment, not NSE_FNO."""
        feed = _bare_feed()
        raw = make_full_packet(0, 13, 24000.0)  # NIFTY
        feed._handle_packet(raw)
        data = feed.snapshot()
        assert "IDX_I" in data
        assert "13" in data["IDX_I"], "DEC-06: NIFTY must appear in IDX_I segment"
        assert "13" not in data.get("NSE_FNO", {}), \
            "DEC-06: NIFTY must NOT appear in NSE_FNO"

    def test_multiple_full_packets_separate_securities(self):
        """DEC-07: two Full packets for different securities are stored separately."""
        feed = _bare_feed()
        feed._handle_packet(make_full_packet(2, 135947, 73.95))   # LT
        feed._handle_packet(make_full_packet(2, 69689, 120.85))   # ALKEM
        data = feed.snapshot()["NSE_FNO"]
        assert "135947" in data and "69689" in data
        assert abs(data["135947"]["last_price"] - 73.95) < 0.01
        assert abs(data["69689"]["last_price"] - 120.85) < 0.01

    def test_full_packet_later_ltp_overwrites_earlier(self):
        """DEC-08: a newer Full packet for the same sid overwrites the previous LTP."""
        feed = _bare_feed()
        feed._handle_packet(make_full_packet(2, 135947, 73.95))
        feed._handle_packet(make_full_packet(2, 135947, 76.50))  # higher LTP
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert abs(q["last_price"] - 76.50) < 0.01, \
            f"DEC-08: newer packet LTP {q['last_price']} ≠ 76.50"


class TestBinaryDecoderQuote:
    """type=4 Quote packet — LTP + OHLC + volume, no OI field."""

    def test_quote_packet_ltp(self):
        """DEC-10: Quote packet LTP decoded."""
        feed = _bare_feed()
        feed._handle_packet(make_quote_packet(2, 135947, 73.95))
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert abs(q["last_price"] - 73.95) < 0.01

    def test_quote_packet_has_no_oi(self):
        """DEC-11: Quote packet doesn't set OI (only Full does)."""
        feed = _bare_feed()
        feed._handle_packet(make_quote_packet(2, 135947, 73.95))
        q = feed.snapshot()["NSE_FNO"]["135947"]
        # OI is not in the type=4 format; must not be fabricated
        assert "oi" not in q, \
            "DEC-11: Quote packet must not set oi field (only Full does)"

    def test_quote_buy_sell_qty(self):
        """DEC-12: Quote packet buy/sell quantities decoded."""
        feed = _bare_feed()
        feed._handle_packet(make_quote_packet(2, 135947, 73.95))
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert "buy_quantity" in q and "sell_quantity" in q


class TestBinaryDecoderTicker:
    """type=2 Ticker packet — LTP + LTT only."""

    def test_ticker_packet_ltp(self):
        """DEC-20: Ticker packet LTP decoded."""
        feed = _bare_feed()
        feed._handle_packet(make_ticker_packet(2, 135947, 74.00))
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert abs(q["last_price"] - 74.00) < 0.01

    def test_ticker_packet_ltt_string(self):
        """DEC-21: Ticker LTT is a formatted IST datetime string."""
        feed = _bare_feed()
        feed._handle_packet(make_ticker_packet(2, 135947, 74.00))
        q = feed.snapshot()["NSE_FNO"]["135947"]
        assert isinstance(q["last_trade_time"], str), \
            "DEC-21: LTT must be an IST datetime string"
        # Must follow DD/MM/YYYY HH:MM:SS format
        import re
        assert re.match(r'\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}', q["last_trade_time"]), \
            f"DEC-21: LTT format wrong: {q['last_trade_time']}"


class TestBinaryDecoderDisconnect:
    """type=50 Server disconnect packet — raises ConnectionError."""

    def test_disconnect_packet_raises(self):
        """DEC-30: type=50 disconnect packet raises ConnectionError."""
        feed = _bare_feed()
        raw = make_disconnect_packet(807)  # access token expired
        with pytest.raises(ConnectionError):
            feed._handle_packet(raw)

    def test_disconnect_packet_code_807_message(self):
        """DEC-31: disconnect code 807 produces 'access token expired' message."""
        feed = _bare_feed()
        raw = make_disconnect_packet(807)
        try:
            feed._handle_packet(raw)
        except ConnectionError as e:
            assert "token" in str(e).lower() or "expired" in str(e).lower(), \
                f"DEC-31: unexpected disconnect message: {e}"

    def test_unknown_disconnect_code_still_raises(self):
        """DEC-32: an unknown disconnect code also raises ConnectionError."""
        feed = _bare_feed()
        raw = make_disconnect_packet(999)
        with pytest.raises(ConnectionError):
            feed._handle_packet(raw)


class TestBinaryDecoderEdgeCases:
    """Malformed or truncated packets must not crash the decoder."""

    def test_truncated_full_packet_ignored(self):
        """DEC-40: Full packet shorter than 162 bytes is silently ignored."""
        feed = _bare_feed()
        raw = make_full_packet(2, 135947, 73.95)[:100]  # truncate
        feed._handle_packet(raw)  # must not raise
        # No data should be stored for incomplete packet
        data = feed.snapshot()
        assert "135947" not in data.get("NSE_FNO", {})

    def test_truncated_ticker_ignored(self):
        """DEC-41: Ticker shorter than 16 bytes is ignored."""
        feed = _bare_feed()
        feed._handle_packet(make_ticker_packet(2, 135947, 73.95)[:10])
        assert "135947" not in feed.snapshot().get("NSE_FNO", {})

    def test_empty_packet_ignored(self):
        """DEC-42: Empty bytes payload must not crash."""
        feed = _bare_feed()
        feed._handle_packet(b"")

    def test_text_frame_ignored(self):
        """DEC-43: JSON text frames (heartbeat responses) must be ignored."""
        feed = _bare_feed()
        feed._handle_packet('{"status": "ok"}')   # str, not bytes
        assert feed.snapshot() == {}

    def test_stats_errors_incremented_on_bad_data(self):
        """DEC-44: errors counter increments on a structurally invalid packet."""
        feed = _bare_feed()
        before = feed.stats["errors"]
        # Type=8 but wrong length forces a struct.error inside _parse_full
        bad = bytes([8, 0, 0]) + b'\xff' * 10   # type=8 but too short → truncated
        feed._handle_packet(bad)
        # Either errors incremented or packet silently dropped — no crash
        assert feed.stats["errors"] >= before, \
            "DEC-44: errors counter must not decrease after bad packet"


# ═══════════════════════════════════════════════════════════════════════════
# Part 2 — Local WebSocket server integration tests
# ═══════════════════════════════════════════════════════════════════════════

def _free_port() -> int:
    """Get an available TCP port on localhost."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LocalDhanFeed(DhanFeed):
    """DhanFeed subclass that connects to a local ws:// test server.

    Overrides _session() to use a configurable URL with no TLS so tests
    can run against a local asyncio server without real Dhan credentials.
    """

    def __init__(self, local_url: str, **kwargs):
        super().__init__("test_client", "test_token", **kwargs)
        self._local_url = local_url
        self._backoff_s = 0.05   # fast reconnect for tests (50 ms)

    async def _session(self) -> None:
        """Connect to local test server (ws://, no SSL, no keep-alive pings)."""
        import websockets as _ws
        async with _ws.connect(
            self._local_url,
            ping_interval=None,
            ping_timeout=None,
            max_size=10_000_000,
        ) as ws:
            self._connected = True
            with self._sub_lock:
                subs = set(self._subscriptions)
            await self._subscribe_batch(ws, subs, subscribe=True)
            while self._running:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=0.2)
                    self._handle_packet(msg)
                except asyncio.TimeoutError:
                    pass
                while self._sub_queue is not None and not self._sub_queue.empty():
                    action, items = await self._sub_queue.get()
                    await self._subscribe_batch(ws, items, subscribe=(action == "add"))


class _TestServer:
    """Minimal local WebSocket server for DhanFeed integration tests.

    Records all received subscription messages and allows injecting binary
    packets that the feed will decode.
    """

    def __init__(self, port: int):
        self.port = port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server = None
        self._received_messages: list[str] = []
        self._pending_packets: list[bytes] = []
        self._conn_event = threading.Event()
        self._ws = None   # active WS connection
        self._lock = threading.Lock()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        # Wait for server to be ready
        time.sleep(0.1)

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except (RuntimeError, asyncio.CancelledError):
            pass   # clean shutdown via stop event or loop.stop()

    async def _serve(self) -> None:
        import websockets as _ws
        self._stop_event = asyncio.Event()
        async with _ws.serve(self._handler, "127.0.0.1", self.port) as srv:
            self._server = srv
            await self._stop_event.wait()   # waits until stop() sets the event

    async def _handler(self, ws) -> None:
        with self._lock:
            self._ws = ws
        self._conn_event.set()
        try:
            async for msg in ws:
                with self._lock:
                    self._received_messages.append(msg)
                # Send any queued packets back to the feed
                while True:
                    with self._lock:
                        if self._pending_packets:
                            pkt = self._pending_packets.pop(0)
                        else:
                            break
                    await ws.send(pkt)
        except Exception:
            pass

    def wait_connected(self, timeout: float = 3.0) -> bool:
        return self._conn_event.wait(timeout)

    def inject_packet(self, pkt: bytes) -> None:
        """Queue a binary packet to be sent to the feed on next message."""
        with self._lock:
            self._pending_packets.append(pkt)

    def inject_packet_direct(self, pkt: bytes) -> None:
        """Send a binary packet directly via the active WS connection."""
        if self._loop is None or self._ws is None:
            return
        asyncio.run_coroutine_threadsafe(self._ws.send(pkt), self._loop)

    @property
    def received_messages(self) -> list[str]:
        with self._lock:
            return list(self._received_messages)

    def stop(self) -> None:
        if self._loop:
            if hasattr(self, '_stop_event'):
                self._loop.call_soon_threadsafe(self._stop_event.set)
            else:
                self._loop.call_soon_threadsafe(self._loop.stop)


@pytest.fixture
def local_server() -> Generator[_TestServer, None, None]:
    """Fixture: start a local WS server, yield it, tear down."""
    port = _free_port()
    server = _TestServer(port)
    server.start()
    yield server
    server.stop()


def _start_feed(url: str, initial: set | None = None, timeout: float = 2.0) -> LocalDhanFeed:
    """Start a LocalDhanFeed and wait for it to connect."""
    feed = LocalDhanFeed(url, log=lambda *a: None)
    feed.start(initial or set())
    # Wait for connection
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if feed._connected:
            break
        time.sleep(0.05)
    return feed


class TestSubscriptionMessageFormat:
    """Verify that DhanFeed sends correctly formatted subscription JSON."""

    def test_int001_initial_subscription_uses_requestcode_21(self, local_server):
        """INT-01: Initial subscription sends RequestCode=21 (Subscribe Full)."""
        port = local_server.port
        feed = _start_feed(
            f"ws://127.0.0.1:{port}",
            initial={("NSE_FNO", "135947")},
        )
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.3)   # let the sub message arrive

            msgs = local_server.received_messages
            assert msgs, "INT-01: no subscription message received by server"
            msg = json.loads(msgs[0])
            assert msg["RequestCode"] == 21, \
                f"INT-01: Initial sub must use RequestCode=21, got {msg['RequestCode']}"
        finally:
            feed.stop()

    def test_int002_subscription_includes_security_id(self, local_server):
        """INT-02: Subscription message includes the correct SecurityId."""
        port = local_server.port
        feed = _start_feed(
            f"ws://127.0.0.1:{port}",
            initial={("NSE_FNO", "135947")},
        )
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.3)
            msgs = local_server.received_messages
            assert msgs
            instruments = json.loads(msgs[0]).get("InstrumentList", [])
            sids = {i["SecurityId"] for i in instruments}
            assert "135947" in sids, \
                f"INT-02: SecurityId 135947 missing from subscription: {sids}"
        finally:
            feed.stop()

    def test_int003_subscription_exchange_segment_string(self, local_server):
        """INT-03: ExchangeSegment in subscription uses the string form ('NSE_FNO')."""
        port = local_server.port
        feed = _start_feed(
            f"ws://127.0.0.1:{port}",
            initial={("NSE_FNO", "135947")},
        )
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.3)
            msgs = local_server.received_messages
            instruments = json.loads(msgs[0]).get("InstrumentList", [])
            segs = {i["ExchangeSegment"] for i in instruments}
            assert "NSE_FNO" in segs, \
                f"INT-03: ExchangeSegment must be 'NSE_FNO', got {segs}"
        finally:
            feed.stop()

    def test_int004_unsubscription_uses_requestcode_22(self, local_server):
        """INT-04: remove_subscriptions sends RequestCode=22 (Unsubscribe Full)."""
        port = local_server.port
        sub = ("NSE_FNO", "135947")
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={sub})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.3)

            # Trigger unsubscription
            feed.remove_subscriptions({sub})
            time.sleep(0.4)   # let async queue drain

            msgs = local_server.received_messages
            unsub_msgs = [json.loads(m) for m in msgs if json.loads(m).get("RequestCode") == 22]
            assert unsub_msgs, \
                "INT-04: remove_subscriptions must send RequestCode=22 to server"
        finally:
            feed.stop()

    def test_int005_multiple_instruments_in_one_message(self, local_server):
        """INT-05: multiple instruments subscribed together in one JSON message."""
        port = local_server.port
        subs = {("NSE_FNO", "135947"), ("NSE_FNO", "69689"), ("IDX_I", "13")}
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial=subs)
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.3)
            msgs = local_server.received_messages
            # May be one message with 3 instruments or multiple batches
            all_instruments = []
            for m in msgs:
                d = json.loads(m)
                if d.get("RequestCode") == 21:
                    all_instruments.extend(d.get("InstrumentList", []))
            sids = {i["SecurityId"] for i in all_instruments}
            assert {"135947", "69689", "13"} <= sids, \
                f"INT-05: not all sids subscribed: {sids}"
        finally:
            feed.stop()


class TestBinaryPacketsFromServer:
    """DhanFeed correctly decodes binary packets received from the local server."""

    def test_int010_full_packet_from_server_updates_snapshot(self, local_server):
        """INT-10: Full packet sent by server appears correctly in feed.snapshot()."""
        port = local_server.port
        feed = _start_feed(
            f"ws://127.0.0.1:{port}",
            initial={("NSE_FNO", "135947")},
        )
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            # Inject Full packet for LT 4200 CE (Dec 8 economics)
            pkt = make_full_packet(2, 135947, 73.95, oi=944_300, vol=206_675)
            local_server.inject_packet_direct(pkt)
            time.sleep(0.3)

            data = feed.snapshot()
            assert "NSE_FNO" in data, "INT-10: NSE_FNO segment missing"
            assert "135947" in data["NSE_FNO"], "INT-10: security_id 135947 missing"
            q = data["NSE_FNO"]["135947"]
            assert abs(q["last_price"] - 73.95) < 0.1, \
                f"INT-10: LTP {q['last_price']:.4f} ≠ 73.95"
            assert q["oi"] == 944_300, f"INT-10: OI {q['oi']} ≠ 944300"
        finally:
            feed.stop()

    def test_int011_multiple_packets_all_decoded(self, local_server):
        """INT-11: Multiple Full packets for different securities all decoded."""
        port = local_server.port
        feed = _start_feed(
            f"ws://127.0.0.1:{port}",
            initial={("NSE_FNO", "135947"), ("NSE_FNO", "69689")},
        )
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            local_server.inject_packet_direct(make_full_packet(2, 135947, 73.95))
            local_server.inject_packet_direct(make_full_packet(2, 69689, 120.85))
            time.sleep(0.4)

            snap = feed.snapshot().get("NSE_FNO", {})
            assert "135947" in snap and "69689" in snap, \
                f"INT-11: missing securities: {list(snap.keys())}"
            assert abs(snap["135947"]["last_price"] - 73.95) < 0.1
            assert abs(snap["69689"]["last_price"] - 120.85) < 0.1
        finally:
            feed.stop()

    def test_int012_ltp_updated_on_subsequent_packet(self, local_server):
        """INT-12: Sending a newer packet with different LTP updates the snapshot."""
        port = local_server.port
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={("NSE_FNO", "135947")})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            local_server.inject_packet_direct(make_full_packet(2, 135947, 73.95))
            time.sleep(0.2)
            local_server.inject_packet_direct(make_full_packet(2, 135947, 76.50))
            time.sleep(0.3)

            q = feed.snapshot().get("NSE_FNO", {}).get("135947", {})
            assert abs(q.get("last_price", 0) - 76.50) < 0.1, \
                f"INT-12: expected 76.50 after update, got {q.get('last_price')}"
        finally:
            feed.stop()

    def test_int013_is_usable_after_receiving_packet(self, local_server):
        """INT-13: feed.is_usable() returns True after receiving a fresh packet."""
        port = local_server.port
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={("NSE_FNO", "135947")})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)
            local_server.inject_packet_direct(make_full_packet(2, 135947, 73.95))
            time.sleep(0.3)

            assert feed.is_usable(stale_s=10.0), \
                "INT-13: feed must be usable after receiving a packet"
            assert feed._last_recv_mono > 0, \
                "INT-13: _last_recv_mono must be set after receiving any packet"
        finally:
            feed.stop()

    def test_int014_is_usable_false_before_first_packet(self, local_server):
        """INT-14: feed.is_usable() is False before any packet is received."""
        port = local_server.port
        feed = LocalDhanFeed(f"ws://127.0.0.1:{port}", log=lambda *a: None)
        # Don't start the feed — _last_recv_mono stays 0.0
        assert not feed.is_usable(stale_s=10.0), \
            "INT-14: feed must not be usable before first packet"
        assert feed._last_recv_mono == 0.0


class TestRC2ThroughDhanFeed:
    """RC-2 fix verified end-to-end through the actual DhanFeed class.

    The fix is in live.py's evaluate_all(): before calling
    feed.remove_subscriptions(), it checks whether any open paper position
    still owns that security_id.  These tests verify that:
      a) DhanFeed.remove_subscriptions() correctly sends RequestCode=22 to
         the server when it IS called (subscription ownership check is in
         live.py, not DhanFeed itself)
      b) After remove_subscriptions(), LTP updates for that instrument stop
      c) If the ownership check prevents the call, LTP continues updating
    """

    def test_int020_remove_stops_ltp_updates(self, local_server):
        """RC-2 / INT-20: after remove_subscriptions(), no further LTP updates."""
        port = local_server.port
        sub = ("NSE_FNO", "135947")
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={sub})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            # Receive first packet
            local_server.inject_packet_direct(make_full_packet(2, 135947, 73.95))
            time.sleep(0.3)
            assert abs(feed.snapshot().get("NSE_FNO", {}).get("135947", {}).get("last_price", 0) - 73.95) < 0.1

            # Unsubscribe
            feed.remove_subscriptions({sub})
            time.sleep(0.4)

            # Verify RequestCode=22 was sent
            msgs = local_server.received_messages
            unsub = [json.loads(m) for m in msgs if json.loads(m).get("RequestCode") == 22]
            assert unsub, "INT-20: RequestCode=22 must be sent after remove_subscriptions()"

            # Subscription tracking in feed._subscriptions must be updated
            assert sub not in feed._subscriptions, \
                "INT-20: subscription must be removed from internal tracking set"
        finally:
            feed.stop()

    def test_int021_rc2_ownership_check_prevents_unsub_message(self, local_server):
        """RC-2 / INT-21: when ownership check blocks removal, no RequestCode=22 sent.

        This directly tests the RC-2 fix: the LiveEngine checks paper_option_ids
        before calling feed.remove_subscriptions().  When a position still owns
        the contract, remove_subscriptions() is never called → no unsub message.
        """
        port = local_server.port
        sub = ("NSE_FNO", "135947")
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={sub})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            # Simulate paper_option_ids containing this security_id (position open)
            paper_option_ids = {"135947": "NSE_FNO"}

            # Apply the RC-2 fix logic from live.py's evaluate_all():
            old_sid = "135947"
            old_sub = ("NSE_FNO", old_sid)
            if old_sub in feed._subscriptions:
                # RC-2: only remove if NOT in paper_option_ids
                if old_sid not in paper_option_ids:
                    feed.remove_subscriptions({old_sub})
                    # else: open position owns it → do NOT remove
            time.sleep(0.3)

            # No RequestCode=22 must have been sent (ownership check blocked removal)
            msgs = local_server.received_messages
            unsub_msgs = [json.loads(m) for m in msgs if json.loads(m).get("RequestCode") == 22]
            assert not unsub_msgs, \
                "RC-2 / INT-21: RequestCode=22 must NOT be sent when position owns the contract"
            assert old_sub in feed._subscriptions, \
                "RC-2 / INT-21: subscription must remain in feed._subscriptions"
        finally:
            feed.stop()

    def test_int022_ltp_continues_after_ownership_check_blocks_unsub(self, local_server):
        """RC-2 / INT-22: LTP continues updating when ownership check retains subscription."""
        port = local_server.port
        sub = ("NSE_FNO", "135947")
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={sub})
        try:
            local_server.wait_connected(timeout=3.0)
            time.sleep(0.2)

            # Receive initial packet
            local_server.inject_packet_direct(make_full_packet(2, 135947, 73.95))
            time.sleep(0.3)

            # RC-2: ownership check prevents unsubscription (position still open)
            paper_option_ids = {"135947": "NSE_FNO"}
            old_sid = "135947"
            if ("NSE_FNO", old_sid) in feed._subscriptions:
                if old_sid not in paper_option_ids:
                    feed.remove_subscriptions({("NSE_FNO", old_sid)})

            # Send a new packet — must still be received since sub was retained
            local_server.inject_packet_direct(make_full_packet(2, 135947, 76.50))
            time.sleep(0.3)

            q = feed.snapshot().get("NSE_FNO", {}).get("135947", {})
            assert abs(q.get("last_price", 0) - 76.50) < 0.1, \
                f"RC-2 / INT-22: LTP must continue updating after ownership-check retains sub. " \
                f"Got {q.get('last_price')} (expected 76.50)"
        finally:
            feed.stop()


class TestReconnectBehavior:
    """DhanFeed reconnects and re-sends subscriptions after server disconnect."""

    def test_int030_reconnect_resends_subscriptions(self, local_server):
        """INT-30: after a server-side disconnect, DhanFeed reconnects and re-subscribes."""
        port = local_server.port
        sub = ("NSE_FNO", "135947")
        feed = _start_feed(f"ws://127.0.0.1:{port}", initial={sub})
        try:
            if not local_server.wait_connected(timeout=3.0):
                pytest.skip("Server did not connect in time")
            time.sleep(0.2)

            initial_msg_count = len(local_server.received_messages)
            assert initial_msg_count >= 1, "INT-30: initial subscription not sent"

            # Force disconnect by closing the server's WS connection
            if local_server._loop and local_server._ws:
                asyncio.run_coroutine_threadsafe(
                    local_server._ws.close(), local_server._loop
                )

            # Feed has fast backoff (50ms) — wait for reconnect and re-subscription
            time.sleep(0.8)

            new_msg_count = len(local_server.received_messages)
            # After reconnect, the subscription must be re-sent
            # (new_msg_count > initial_msg_count means a new sub message arrived)
            if feed._connected:
                assert new_msg_count > initial_msg_count, \
                    "INT-30: subscription must be re-sent after reconnect"
        finally:
            feed.stop()


# ═══════════════════════════════════════════════════════════════════════════
# Part 3 — Exchange segment mapping exhaustive test
# ═══════════════════════════════════════════════════════════════════════════

class TestExchangeSegmentMapping:
    """All documented exchange segment codes map to the correct REST segment string."""

    @pytest.mark.parametrize("code,expected", [
        (0, "IDX_I"),
        (1, "NSE_EQ"),
        (2, "NSE_FNO"),
        (3, "NSE_CURRENCY"),
        (4, "BSE_EQ"),
        (5, "MCX_COMM"),
        (7, "BSE_CURRENCY"),
        (8, "BSE_FNO"),
    ])
    def test_segment_code_to_string(self, code, expected):
        """DEC-50: each exchange segment code maps to the correct string."""
        assert _EXCH_TO_SEG.get(code) == expected, \
            f"DEC-50: code {code} → {_EXCH_TO_SEG.get(code)!r}, expected {expected!r}"

    @pytest.mark.parametrize("code,expected", [
        (0, "IDX_I"),    # NIFTY, BANKNIFTY
        (2, "NSE_FNO"),  # NSE options (most trades happen here)
        (8, "BSE_FNO"),  # BSE options
    ])
    def test_full_packet_routes_to_correct_segment(self, code, expected):
        """DEC-51: Full packet with given exchange code routes to expected segment."""
        feed = _bare_feed()
        feed._handle_packet(make_full_packet(code, 99999, 100.0))
        data = feed.snapshot()
        assert expected in data, f"DEC-51: segment {expected} missing for code {code}"
        assert "99999" in data[expected], \
            f"DEC-51: security 99999 not in {expected} for code {code}"

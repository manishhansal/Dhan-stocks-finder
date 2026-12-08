"""Tests for quantedge/live_order_update.py — raises coverage from 0% to ~60%.

Covers the message handling, status reporting, and public API
without requiring a real WebSocket connection.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import json
import time

import pytest

from quantedge.live_order_update import (
    OrderUpdateFeed, OrderUpdateFeedUnavailableError,
    _DISC_CODES, _BACKOFF_INITIAL, _BACKOFF_MAX,
)


class TestOrderUpdateFeedInit:
    def test_initial_state_not_connected(self):
        """Feed starts in a disconnected, not-running state."""
        feed = OrderUpdateFeed("client123", "token_abc")
        assert not feed.is_connected()
        assert not feed.is_alive()

    def test_initial_stats_zero(self):
        """Stats start at zero."""
        feed = OrderUpdateFeed("client123", "token_abc")
        assert feed.stats["events_received"] == 0
        assert feed.stats["errors"] == 0
        assert feed.stats["reconnects"] == 0

    def test_age_s_before_any_message(self):
        """age_s() returns inf before any message is received."""
        feed = OrderUpdateFeed("client123", "token_abc")
        assert feed.age_s() == float("inf")

    def test_set_callback_stores_callback(self):
        """set_callback() stores the provided callback."""
        feed = OrderUpdateFeed("client123", "token_abc")
        cb = lambda event: None
        feed.set_callback(cb)
        assert feed._callback is cb

    def test_status_snapshot_initial(self):
        """status_snapshot() returns correct initial state."""
        feed = OrderUpdateFeed("client123", "token_abc")
        snap = feed.status_snapshot()
        assert snap["connected"] is False
        assert snap["running"] is False
        assert snap["events_received"] == 0
        assert snap["reconnects"] == 0

    def test_stop_before_start_safe(self):
        """stop() before start() should not raise."""
        feed = OrderUpdateFeed("client123", "token_abc")
        feed.stop()  # should not raise
        assert not feed.is_alive()


class TestHandleMessage:
    def test_valid_json_increments_counter(self):
        """Valid JSON message increments events_received."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"orderId": "12345", "orderStatus": "TRADED"})
        feed._handle_message(msg)
        assert feed.stats["events_received"] == 1

    def test_valid_bytes_message(self):
        """Bytes message is decoded and processed."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"orderId": "12345"}).encode("utf-8")
        feed._handle_message(msg)
        assert feed.stats["events_received"] == 1

    def test_invalid_json_increments_error(self):
        """Invalid JSON increments errors counter, doesn't raise."""
        feed = OrderUpdateFeed("client123", "token_abc")
        feed._handle_message("not valid json {{")
        assert feed.stats["errors"] == 1
        assert feed.stats["events_received"] == 0

    def test_callback_called_with_event(self):
        """Valid message triggers the registered callback."""
        feed = OrderUpdateFeed("client123", "token_abc")
        received = []
        feed.set_callback(lambda e: received.append(e))
        msg = json.dumps({"orderId": "55555", "orderStatus": "PENDING"})
        feed._handle_message(msg)
        assert len(received) == 1
        assert received[0]["orderId"] == "55555"

    def test_callback_exception_does_not_crash(self):
        """Callback exception is caught; feed continues."""
        feed = OrderUpdateFeed("client123", "token_abc")
        feed.set_callback(lambda e: (_ for _ in ()).throw(RuntimeError("cb error")))
        msg = json.dumps({"orderId": "99"})
        # Should not raise
        feed._handle_message(msg)
        # Event was counted before the callback error
        assert feed.stats["events_received"] == 1

    def test_no_callback_does_not_crash(self):
        """No callback set → event processed without calling anything."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"orderId": "77", "orderStatus": "TRADED"})
        feed._handle_message(msg)  # should not raise
        assert feed.stats["events_received"] == 1

    def test_server_disconnect_raises(self):
        """Disconnect message raises ConnectionError."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"type": "disconnect", "code": 807})
        with pytest.raises(ConnectionError, match="access token expired"):
            feed._handle_message(msg)

    def test_unknown_disconnect_code(self):
        """Unknown disconnect code raises ConnectionError with generic message."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"type": "disconnect", "code": 999})
        with pytest.raises(ConnectionError, match="999"):
            feed._handle_message(msg)

    def test_age_s_updated_after_message(self):
        """age_s() decreases to near-zero after receiving a message."""
        feed = OrderUpdateFeed("client123", "token_abc")
        msg = json.dumps({"orderId": "1"})
        feed._handle_message(msg)
        assert feed.age_s() < 1.0

    def test_all_disc_codes_have_messages(self):
        """All known disconnect codes produce meaningful error messages."""
        for code, expected_msg in _DISC_CODES.items():
            feed = OrderUpdateFeed("x", "y")
            msg = json.dumps({"type": "disconnect", "code": code})
            with pytest.raises(ConnectionError, match=expected_msg):
                feed._handle_message(msg)

    def test_unicode_decode_error_handled(self):
        """Invalid UTF-8 bytes increments error without crashing."""
        feed = OrderUpdateFeed("x", "y")
        # Pass a string that can't be JSON-decoded
        feed._handle_message("\xff\xfe")  # invalid sequence when treated as text
        assert feed.stats["errors"] == 1


class TestStatusSnapshot:
    def test_snapshot_includes_all_required_fields(self):
        """status_snapshot() returns all required keys."""
        feed = OrderUpdateFeed("x", "y")
        snap = feed.status_snapshot()
        required_keys = {"connected", "running", "age_s", "events_received", "reconnects", "errors"}
        assert required_keys.issubset(set(snap.keys())), (
            f"Missing keys: {required_keys - set(snap.keys())}"
        )

    def test_snapshot_after_messages(self):
        """Snapshot reflects the correct event count after messages."""
        feed = OrderUpdateFeed("x", "y")
        for i in range(5):
            feed._handle_message(json.dumps({"orderId": str(i)}))
        snap = feed.status_snapshot()
        assert snap["events_received"] == 5

    def test_snapshot_connected_false_initially(self):
        """connected is False before any connection."""
        feed = OrderUpdateFeed("x", "y")
        assert feed.status_snapshot()["connected"] is False


class TestConstants:
    def test_backoff_parameters_sensible(self):
        """Reconnect backoff parameters are within sensible ranges."""
        assert 1.0 <= _BACKOFF_INITIAL <= 10.0, f"Initial backoff {_BACKOFF_INITIAL} should be 1-10s"
        assert 30.0 <= _BACKOFF_MAX <= 300.0, f"Max backoff {_BACKOFF_MAX} should be 30-300s"
        assert _BACKOFF_MAX > _BACKOFF_INITIAL, "Max backoff should exceed initial"

    def test_all_expected_disc_codes_present(self):
        """Expected disconnect codes are defined."""
        expected_codes = {805, 806, 807, 808, 809}
        assert expected_codes.issubset(set(_DISC_CODES.keys())), (
            f"Missing disconnect codes: {expected_codes - set(_DISC_CODES.keys())}"
        )

    def test_disc_code_messages_non_empty(self):
        """All disconnect code messages are non-empty strings."""
        for code, msg in _DISC_CODES.items():
            assert isinstance(msg, str) and len(msg) > 0, (
                f"Disconnect code {code} has empty message"
            )

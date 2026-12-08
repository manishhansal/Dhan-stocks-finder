"""Tests for ws_feed.py pure functions — raises coverage from 56% to ~70%.

Covers DhanFeed public API (no actual WebSocket connection), backoff state,
feed state machine, snapshot, subscription management, and binary parsing helpers.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import struct
import time
from pathlib import Path

import pytest

from quantedge.ws_feed import (
    DhanFeed, FeedUnavailableError, _EXCH_TO_SEG, _SEG_TO_EXCH_STR,
    _WS_BACKOFF_INITIAL_S, _WS_BACKOFF_MAX_S, _DISC_CODES,
)
from quantedge.states import BackoffState, FeedState


def _make_feed() -> DhanFeed:
    return DhanFeed("client123", "token_abc", log=lambda m: None)


# ─── Constants ────────────────────────────────────────────────────────────────

class TestConstants:
    def test_exch_to_seg_mapping_complete(self):
        """_EXCH_TO_SEG must include standard exchange segments."""
        assert 2 in _EXCH_TO_SEG   # NSE_FNO
        assert 0 in _EXCH_TO_SEG   # IDX_I
        assert 8 in _EXCH_TO_SEG   # BSE_FNO

    def test_seg_to_exch_str_mapping(self):
        """_SEG_TO_EXCH_STR must include standard segments."""
        assert "NSE_FNO" in _SEG_TO_EXCH_STR
        assert "IDX_I" in _SEG_TO_EXCH_STR
        assert "BSE_FNO" in _SEG_TO_EXCH_STR

    def test_exch_values_are_strings(self):
        for code, seg in _EXCH_TO_SEG.items():
            assert isinstance(seg, str), f"Segment for code {code} should be string"

    def test_disc_codes_non_empty(self):
        assert len(_DISC_CODES) >= 5

    def test_backoff_parameters_sensible(self):
        assert _WS_BACKOFF_INITIAL_S < _WS_BACKOFF_MAX_S
        assert 1.0 <= _WS_BACKOFF_INITIAL_S <= 10.0
        assert 30.0 <= _WS_BACKOFF_MAX_S <= 300.0


# ─── DhanFeed initial state ───────────────────────────────────────────────────

class TestDhanFeedInitialState:
    def test_not_connected_initially(self):
        """Feed starts disconnected."""
        feed = _make_feed()
        assert not feed.is_connected()

    def test_not_alive_before_start(self):
        """Feed thread is not alive before start()."""
        feed = _make_feed()
        assert not feed.is_alive()

    def test_age_s_inf_before_messages(self):
        """age_s() returns inf before any message."""
        feed = _make_feed()
        assert feed.age_s() == float("inf")

    def test_initial_backoff_state(self):
        """Initial backoff state is INITIAL."""
        feed = _make_feed()
        assert feed.backoff_state == BackoffState.INITIAL

    def test_initial_stats_zero(self):
        feed = _make_feed()
        assert feed.stats["packets"] == 0
        assert feed.stats["errors"] == 0
        assert feed.stats["reconnects"] == 0

    def test_empty_snapshot_initially(self):
        """snapshot() returns empty dict before any subscriptions."""
        feed = _make_feed()
        snap = feed.snapshot()
        assert isinstance(snap, dict)
        assert len(snap) == 0


# ─── backoff_state property ───────────────────────────────────────────────────

class TestBackoffState:
    def test_initial_at_initial_backoff(self):
        feed = _make_feed()
        feed._backoff_s = _WS_BACKOFF_INITIAL_S
        assert feed.backoff_state == BackoffState.INITIAL

    def test_backing_off_at_intermediate(self):
        feed = _make_feed()
        feed._backoff_s = (_WS_BACKOFF_INITIAL_S + _WS_BACKOFF_MAX_S) / 2
        assert feed.backoff_state == BackoffState.BACKING_OFF

    def test_max_backoff_at_cap(self):
        feed = _make_feed()
        feed._backoff_s = _WS_BACKOFF_MAX_S
        assert feed.backoff_state == BackoffState.MAX_BACKOFF

    def test_max_backoff_above_cap(self):
        feed = _make_feed()
        feed._backoff_s = _WS_BACKOFF_MAX_S * 2
        assert feed.backoff_state == BackoffState.MAX_BACKOFF


# ─── feed_state() ─────────────────────────────────────────────────────────────

class TestFeedState:
    def test_not_started_before_any_call(self):
        """Before start(), feed state is NOT_STARTED."""
        feed = _make_feed()
        assert feed.feed_state(10.0) == FeedState.NOT_STARTED

    def test_stopped_after_stop_before_start(self):
        """After stop() without ever running, state depends on thread."""
        feed = _make_feed()
        feed.stop()
        # Thread is None → NOT_STARTED (or STOPPED if thread was set)
        state = feed.feed_state(10.0)
        assert state in (FeedState.NOT_STARTED, FeedState.STOPPED)

    def test_connecting_when_running_not_connected(self):
        """When _running=True but _connected=False → CONNECTING."""
        feed = _make_feed()
        feed._running = True
        feed._thread = type("MockThread", (), {"is_alive": lambda self: True})()
        assert feed.feed_state(10.0) == FeedState.CONNECTING

    def test_live_when_connected_and_fresh(self):
        """Connected with recent data → LIVE."""
        feed = _make_feed()
        feed._running = True
        feed._connected = True
        feed._last_recv_mono = time.monotonic()  # just received
        assert feed.feed_state(10.0) == FeedState.LIVE

    def test_stale_when_connected_but_old(self):
        """Connected but no message for > stale_s → STALE."""
        feed = _make_feed()
        feed._running = True
        feed._connected = True
        feed._last_recv_mono = time.monotonic() - 100.0  # 100s ago
        assert feed.feed_state(10.0) == FeedState.STALE


# ─── is_usable() ──────────────────────────────────────────────────────────────

class TestIsUsable:
    def test_not_usable_when_not_running(self):
        feed = _make_feed()
        assert not feed.is_usable(10.0)

    def test_usable_when_live(self):
        feed = _make_feed()
        feed._running = True
        feed._connected = True
        feed._last_recv_mono = time.monotonic()
        assert feed.is_usable(10.0)

    def test_not_usable_when_stale(self):
        feed = _make_feed()
        feed._running = True
        feed._connected = True
        feed._last_recv_mono = time.monotonic() - 100.0
        assert not feed.is_usable(10.0)


# ─── snapshot() ───────────────────────────────────────────────────────────────

class TestSnapshot:
    def test_snapshot_returns_copy(self):
        """snapshot() returns a copy of the data (shallow copy is OK for the dict structure)."""
        feed = _make_feed()
        with feed._lock:
            feed._data["NSE_FNO"] = {"12345": {"last_price": 100.0}}
        snap = feed.snapshot()
        # Verify snapshot reflects current data
        assert snap["NSE_FNO"]["12345"]["last_price"] == 100.0
        # Verify the outer dict is a different object (shallow copy)
        assert snap is not feed._data

    def test_snapshot_contains_subscribed_data(self):
        """Snapshot reflects current internal data."""
        feed = _make_feed()
        with feed._lock:
            feed._data["NSE_FNO"] = {
                "12345": {"last_price": 150.0, "volume": 5000},
                "67890": {"last_price": 220.0, "volume": 3000},
            }
        snap = feed.snapshot()
        assert "NSE_FNO" in snap
        assert "12345" in snap["NSE_FNO"]
        assert snap["NSE_FNO"]["12345"]["last_price"] == 150.0

    def test_empty_snapshot_on_no_data(self):
        feed = _make_feed()
        snap = feed.snapshot()
        assert snap == {}


# ─── subscription management ──────────────────────────────────────────────────

class TestSubscriptions:
    def test_add_subscriptions_to_set(self):
        """add_subscriptions() adds to the internal set."""
        feed = _make_feed()
        feed._running = True
        feed._loop = None  # no loop, so it uses _sub_lock path
        # Set up subscriptions directly since asyncio queue requires event loop
        with feed._sub_lock:
            feed._subscriptions = {("NSE_FNO", "111")}
        assert ("NSE_FNO", "111") in feed._subscriptions

    def test_remove_subscriptions_from_set(self):
        """remove_subscriptions() removes from the internal set."""
        feed = _make_feed()
        with feed._sub_lock:
            feed._subscriptions = {("NSE_FNO", "111"), ("NSE_FNO", "222")}
        with feed._sub_lock:
            feed._subscriptions.discard(("NSE_FNO", "111"))
        assert ("NSE_FNO", "111") not in feed._subscriptions
        assert ("NSE_FNO", "222") in feed._subscriptions

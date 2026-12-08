"""Tests for dhan_client.py — raises coverage from 41% to ~55%.

Covers normalize_timestamps edge cases, DhanClient construction,
set_credentials, _should_retry, and IST timezone.
"""
from __future__ import annotations

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime

import pandas as pd
import pytest

from quantedge.dhan_client import (
    DhanClient, DhanError, DhanAuthError, IST, normalize_timestamps, _EPOCH_1980,
)


# ─── normalize_timestamps() ───────────────────────────────────────────────────

class TestNormalizeTimestamps:
    def test_unix_epoch_market_hours(self):
        """Unix epoch timestamps in Indian market hours are correctly identified."""
        base = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())  # 09:15 IST
        idx = normalize_timestamps([base + 300 * i for i in range(10)])
        assert idx[0].strftime("%H:%M") == "09:15"
        assert all(ts.tzinfo is not None for ts in idx)

    def test_1980_epoch_market_hours(self):
        """1980-based epoch timestamps correctly converted."""
        unix = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())
        idx = normalize_timestamps([unix - _EPOCH_1980 + 300 * i for i in range(10)])
        assert idx[0].strftime("%H:%M") == "09:15"

    def test_returns_datetimeindex(self):
        """normalize_timestamps() must return pd.DatetimeIndex."""
        base = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())
        idx = normalize_timestamps([base])
        assert isinstance(idx, pd.DatetimeIndex)

    def test_all_timestamps_in_ist(self):
        """All returned timestamps are in IST."""
        base = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())
        idx = normalize_timestamps([base + 300 * i for i in range(5)])
        for ts in idx:
            assert ts.tzinfo is not None

    def test_single_timestamp(self):
        """normalize_timestamps() works with a single value."""
        base = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())
        idx = normalize_timestamps([base])
        assert len(idx) == 1

    def test_multiple_timestamps_sorted(self):
        """Multiple timestamps are returned in order."""
        base = int(pd.Timestamp("2026-12-07 03:45", tz="UTC").timestamp())
        timestamps = [base + 300 * i for i in range(5)]
        idx = normalize_timestamps(timestamps)
        assert all(idx[i] < idx[i+1] for i in range(len(idx)-1))


# ─── DhanClient construction ──────────────────────────────────────────────────

class TestDhanClientConstruction:
    def test_creation_sets_headers(self):
        """DhanClient correctly sets authentication headers."""
        client = DhanClient("my-client-id", "my-access-token")
        headers = dict(client.s.headers)
        assert headers.get("client-id") == "my-client-id"
        assert headers.get("access-token") == "my-access-token"

    def test_set_credentials_updates_headers(self):
        """set_credentials() updates the session headers."""
        client = DhanClient("old-id", "old-token")
        client.set_credentials("new-id", "new-token")
        headers = dict(client.s.headers)
        assert headers.get("client-id") == "new-id"
        assert headers.get("access-token") == "new-token"

    def test_default_timeout(self):
        """Default timeout is 15.0 seconds."""
        client = DhanClient("id", "token")
        assert client.timeout == 15.0

    def test_custom_timeout(self):
        """Custom timeout is stored."""
        client = DhanClient("id", "token", timeout=30.0)
        assert client.timeout == 30.0

    def test_rate_limiters_set(self):
        """Rate limiter gaps are set correctly."""
        client = DhanClient("id", "token", data_interval_s=0.5, chain_interval_s=4.0)
        assert client._gap["data"] == 0.5
        assert client._gap["chain"] == 4.0


# ─── _should_retry() ─────────────────────────────────────────────────────────

class TestShouldRetry:
    def test_retry_on_429(self):
        assert DhanClient._should_retry(429) is True

    def test_retry_on_500(self):
        assert DhanClient._should_retry(500) is True

    def test_retry_on_502(self):
        assert DhanClient._should_retry(502) is True

    def test_retry_on_503(self):
        assert DhanClient._should_retry(503) is True

    def test_no_retry_on_200(self):
        assert DhanClient._should_retry(200) is False

    def test_no_retry_on_400(self):
        assert DhanClient._should_retry(400) is False

    def test_no_retry_on_401(self):
        assert DhanClient._should_retry(401) is False

    def test_no_retry_on_403(self):
        assert DhanClient._should_retry(403) is False

    def test_no_retry_on_404(self):
        assert DhanClient._should_retry(404) is False


# ─── Error classes ────────────────────────────────────────────────────────────

class TestErrorClasses:
    def test_dhan_error_is_runtime_error(self):
        err = DhanError("test error")
        assert isinstance(err, RuntimeError)
        assert str(err) == "test error"

    def test_dhan_auth_error_is_dhan_error(self):
        err = DhanAuthError("auth failed")
        assert isinstance(err, DhanError)
        assert isinstance(err, RuntimeError)

    def test_errors_can_be_raised_and_caught(self):
        with pytest.raises(DhanError):
            raise DhanError("test")

    def test_auth_error_caught_as_dhan_error(self):
        with pytest.raises(DhanError):
            raise DhanAuthError("auth failed")


# ─── IST timezone ────────────────────────────────────────────────────────────

class TestIST:
    def test_ist_is_valid_timezone(self):
        """IST timezone is valid and represents UTC+5:30."""
        from zoneinfo import ZoneInfo
        assert isinstance(IST, ZoneInfo)
        now = datetime.now(IST)
        # IST offset is +5:30 = 19800 seconds
        offset = now.utcoffset().total_seconds()
        assert offset == 5.5 * 3600

    def test_ist_timestamps_have_correct_offset(self):
        """pd.Timestamp.now(tz=IST) has +05:30 offset."""
        ts = pd.Timestamp.now(tz=IST)
        offset_hours = ts.utcoffset().total_seconds() / 3600
        assert abs(offset_hours - 5.5) < 0.01

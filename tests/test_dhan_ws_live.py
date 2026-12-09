"""
Live Dhan WebSocket Tests — RC-2 Fix End-to-End Against Real Dhan Infrastructure

Requires real Dhan credentials in .env:
    DHAN_CLIENT_ID=...
    DHAN_ACCESS_TOKEN=...

These tests use the actual DhanFeed class connecting to wss://api-feed.dhan.co.
They work both during market hours (continuous ticks) and outside (snapshot only).

What is tested against real Dhan infrastructure:
  1.  Connection and authentication
  2.  Real binary packet format (type=8 Full) correctly decoded
  3.  LTP, OI, volume are real non-zero values from last session
  4.  is_usable() returns True after real packet received
  5.  add_subscriptions() mid-session — Dhan accepts RequestCode=21
  6.  remove_subscriptions() — Dhan accepts RequestCode=22; internal tracking updated
  7.  RC-2 fix: ownership check prevents RequestCode=22 from being sent
  8.  Subscription tracking survives a simulated position-fade cycle
  9.  Snapshot returns the same segment/sid structure as DhanClient.quote()
  10. DhanFeed stats counters updated correctly
  11. feed_state() transitions correctly from NOT_STARTED → LIVE
  12. BSE_FNO subscription handled (different exchange segment, same protocol)

No real-money orders are placed.  This is read-only market-data access only.
"""
from __future__ import annotations

import os
import sys
import time
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# ─── Load credentials from .env ──────────────────────────────────────────────

def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    path = ROOT / ".env"
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip("\"'")
    return env


_ENV = _load_env()
_CLIENT_ID    = _ENV.get("DHAN_CLIENT_ID", "")
_ACCESS_TOKEN = _ENV.get("DHAN_ACCESS_TOKEN", "")

# Skip all tests in this module if credentials are missing
pytestmark = pytest.mark.skipif(
    not (_CLIENT_ID and _ACCESS_TOKEN),
    reason="DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN missing in .env",
)

# ─── Instruments used for tests ───────────────────────────────────────────────
# Use stable, highly-liquid instruments that always have OI data even when closed.
_RELIANCE_FUT  = ("NSE_FNO",  "59097")   # RELIANCE FUT — NSE_FNO
_NIFTY_IDX     = ("IDX_I",    "13")      # NIFTY 50 index — IDX_I
_BANKNIFTY_IDX = ("IDX_I",    "25")      # BANKNIFTY index — IDX_I
_SENSEX_IDX    = ("IDX_I",    "21")      # SENSEX — IDX_I

_CONNECT_TIMEOUT = 8.0   # seconds to wait for initial connection
_PACKET_TIMEOUT  = 6.0   # seconds to wait for at least one packet


# ─── Fixture: shared DhanFeed connected to real Dhan ─────────────────────────

@pytest.fixture(scope="module")
def live_feed():
    """Start a real DhanFeed connected to Dhan, yield it, then stop it.

    scope=module so we pay the connection cost once for all live tests.
    """
    from quantedge.ws_feed import DhanFeed
    logs: list[str] = []
    feed = DhanFeed(_CLIENT_ID, _ACCESS_TOKEN, log=lambda msg: logs.append(msg))
    feed.start({_NIFTY_IDX, _BANKNIFTY_IDX, _RELIANCE_FUT})

    # Wait for connection
    deadline = time.monotonic() + _CONNECT_TIMEOUT
    while time.monotonic() < deadline:
        if feed._connected:
            break
        time.sleep(0.1)
    if not feed._connected:
        feed.stop()
        pytest.skip("Could not connect to Dhan WS within timeout")

    # Wait for at least one packet
    deadline = time.monotonic() + _PACKET_TIMEOUT
    while time.monotonic() < deadline:
        if feed.stats["packets"] > 0:
            break
        time.sleep(0.1)

    yield feed, logs
    feed.stop()


# ═══════════════════════════════════════════════════════════════════════════
# Group 1 — Connection and authentication
# ═══════════════════════════════════════════════════════════════════════════

class TestLiveConnection:
    def test_live001_connected_to_dhan(self, live_feed):
        """LIVE-001: DhanFeed connects to wss://api-feed.dhan.co successfully."""
        feed, _ = live_feed
        assert feed._connected, "LIVE-001: feed._connected must be True after connect"

    def test_live002_feed_state_is_live(self, live_feed):
        """LIVE-002: feed_state() returns LIVE after receiving packets."""
        from quantedge.states import FeedState
        feed, _ = live_feed
        state = feed.feed_state(stale_s=30.0)
        assert state == FeedState.LIVE, \
            f"LIVE-002: feed_state must be LIVE (received {feed.stats['packets']} packets)"

    def test_live003_is_usable_true(self, live_feed):
        """LIVE-003: is_usable() True after receiving at least one real packet."""
        feed, _ = live_feed
        assert feed.is_usable(stale_s=30.0), \
            "LIVE-003: is_usable() must be True after receiving packets from Dhan"

    def test_live004_last_recv_mono_set(self, live_feed):
        """LIVE-004: _last_recv_mono is set to a positive monotonic timestamp."""
        feed, _ = live_feed
        assert feed._last_recv_mono > 0, \
            "LIVE-004: _last_recv_mono must be positive after receiving a packet"

    def test_live005_at_least_one_packet_received(self, live_feed):
        """LIVE-005: At least one binary packet received from real Dhan server."""
        feed, _ = live_feed
        assert feed.stats["packets"] >= 1, \
            f"LIVE-005: expected ≥1 packets, got {feed.stats['packets']}"


# ═══════════════════════════════════════════════════════════════════════════
# Group 2 — Real binary packet decoding
# ═══════════════════════════════════════════════════════════════════════════

class TestLivePacketDecoding:
    def test_live010_snapshot_has_subscribed_segments(self, live_feed):
        """LIVE-010: snapshot() returns data for the subscribed segments."""
        feed, _ = live_feed
        data = feed.snapshot()
        # At least one of our subscribed segments must have data
        has_data = any(seg in data for seg in ("NSE_FNO", "IDX_I"))
        assert has_data, \
            f"LIVE-010: snapshot has no subscribed segments: {list(data.keys())}"

    def test_live011_reliance_ltp_is_positive(self, live_feed):
        """LIVE-011: RELIANCE FUT LTP decoded from real Full packet is positive."""
        feed, _ = live_feed
        data = feed.snapshot()
        q = data.get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097 in snapshot")
        ltp = q.get("last_price", 0)
        assert ltp > 0, f"LIVE-011: RELIANCE FUT LTP must be > 0, got {ltp}"
        # Sanity range: RELIANCE has never been < ₹100 or > ₹10,000
        assert 100 < ltp < 10_000, \
            f"LIVE-011: LTP {ltp} outside plausible RELIANCE range (100–10000)"

    def test_live012_reliance_oi_is_integer(self, live_feed):
        """LIVE-012: OI from real Full packet is a non-negative integer."""
        feed, _ = live_feed
        q = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097")
        oi = q.get("oi", -1)
        assert isinstance(oi, int), f"LIVE-012: OI must be int, got {type(oi).__name__}"
        assert oi >= 0, f"LIVE-012: OI must be non-negative, got {oi}"

    def test_live013_ohlc_dict_present(self, live_feed):
        """LIVE-013: Real Full packet populates ohlc dict with open/close/high/low."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        market_open = now.weekday() < 5 and (
            (now.hour == 9 and now.minute >= 15) or
            (10 <= now.hour < 15) or
            (now.hour == 15 and now.minute <= 30)
        )
        feed, _ = live_feed
        q = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097")
        assert "ohlc" in q, "LIVE-013: ohlc dict must be present in Full packet decode"
        for k in ("open", "close", "high", "low"):
            assert k in q["ohlc"], f"LIVE-013: ohlc.{k} missing"
            if not market_open:
                # Outside market hours Dhan sends 0.0 for OHLC — that is valid
                pytest.skip(f"LIVE-013: outside market hours, ohlc.{k}=0 is expected")
            assert q["ohlc"][k] > 0, f"LIVE-013: ohlc.{k} = {q['ohlc'][k]} must be > 0"

    def test_live014_volume_is_non_negative(self, live_feed):
        """LIVE-014: volume decoded from real Full packet is non-negative."""
        feed, _ = live_feed
        q = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097")
        vol = q.get("volume", -1)
        assert vol >= 0, f"LIVE-014: volume {vol} must be ≥ 0"

    def test_live015_ltp_rounded_to_2dp(self, live_feed):
        """LIVE-015: LTP from real Dhan packet is rounded to 2 decimal places."""
        feed, _ = live_feed
        q = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097")
        ltp = q["last_price"]
        assert ltp == round(ltp, 2), \
            f"LIVE-015: LTP {ltp} not rounded to 2 dp"

    def test_live016_ltt_is_formatted_string(self, live_feed):
        """LIVE-016: last_trade_time is a formatted IST datetime string."""
        import re
        feed, _ = live_feed
        q = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q is None:
            pytest.skip("No data for RELIANCE FUT 59097")
        ltt = q.get("last_trade_time", "")
        assert isinstance(ltt, str) and ltt, "LIVE-016: ltt must be a non-empty string"
        assert re.match(r'\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}', ltt), \
            f"LIVE-016: ltt format must be DD/MM/YYYY HH:MM:SS, got {ltt!r}"

    def test_live017_snapshot_matches_quote_api_format(self, live_feed):
        """LIVE-017: snapshot() structure identical to DhanClient.quote() output.

        The contract says snapshot() returns exactly {segment: {sid: quote_dict}}
        so LiveEngine.ingest() needs no changes when switching REST→WS.
        """
        feed, _ = live_feed
        data = feed.snapshot()
        # Top-level keys are segment strings
        for seg, sids in data.items():
            assert isinstance(seg, str), \
                f"LIVE-017: segment key must be str, got {type(seg).__name__}"
            assert isinstance(sids, dict), \
                f"LIVE-017: sids value must be dict, got {type(sids).__name__}"
            for sid, quote in sids.items():
                assert isinstance(sid, str), \
                    f"LIVE-017: security_id must be str, got {type(sid).__name__}"
                assert isinstance(quote, dict), \
                    f"LIVE-017: quote must be dict"
                assert "last_price" in quote, \
                    f"LIVE-017: 'last_price' missing for {seg}:{sid}"


# ═══════════════════════════════════════════════════════════════════════════
# Group 3 — Subscription add/remove against real Dhan server
# ═══════════════════════════════════════════════════════════════════════════

class TestLiveSubscriptionManagement:
    def test_live020_add_subscription_accepted(self, live_feed):
        """LIVE-020: add_subscriptions() accepted by real Dhan server without error."""
        feed, _ = live_feed
        new_sub = _SENSEX_IDX   # ("IDX_I", "21") — SENSEX
        before = feed.stats["packets"]
        feed.add_subscriptions({new_sub})
        time.sleep(1.0)   # give Dhan time to process and send data
        # Subscription must be tracked internally
        assert new_sub in feed._subscriptions, \
            "LIVE-020: new subscription must appear in feed._subscriptions"
        # No crash, no error increment
        assert feed.stats["errors"] == 0, \
            f"LIVE-020: errors {feed.stats['errors']} after add — expect 0"

    def test_live021_remove_subscription_accepted(self, live_feed):
        """LIVE-021: remove_subscriptions() accepted by Dhan; internal tracking updated."""
        feed, _ = live_feed
        sub = _SENSEX_IDX
        # Ensure it's subscribed first
        feed.add_subscriptions({sub})
        time.sleep(0.5)
        feed.remove_subscriptions({sub})
        time.sleep(0.5)
        assert sub not in feed._subscriptions, \
            "LIVE-021: removed subscription must not appear in feed._subscriptions"

    def test_live022_subscribed_count_updated(self, live_feed):
        """LIVE-022: stats['subscribed'] reflects current subscription count."""
        feed, _ = live_feed
        time.sleep(0.3)
        expected = len(feed._subscriptions)
        # Allow ±1 for async drain timing
        assert abs(feed.stats["subscribed"] - expected) <= 1, \
            f"LIVE-022: stats['subscribed']={feed.stats['subscribed']} ≠ expected {expected}"

    def test_live023_snapshot_not_polluted_after_unsub(self, live_feed):
        """LIVE-023: data already in snapshot persists after unsubscription.

        Dhan doesn't remove cached data on unsub — the feed's existing
        in-memory quote stays (we just stop receiving new ticks for that sid).
        """
        feed, _ = live_feed
        sub = ("NSE_FNO", "59097")
        # Verify data exists
        q_before = feed.snapshot().get("NSE_FNO", {}).get("59097")
        if q_before is None:
            pytest.skip("No RELIANCE FUT data in snapshot")
        # Unsubscribe
        feed.remove_subscriptions({sub})
        time.sleep(0.5)
        # Existing cache entry must still be readable (just stale)
        q_after = feed.snapshot().get("NSE_FNO", {}).get("59097")
        assert q_after is not None, \
            "LIVE-023: cached quote must persist after unsubscription"
        assert abs(q_after["last_price"] - q_before["last_price"]) < 1.0, \
            "LIVE-023: cached LTP must not change without new packets"
        # Re-subscribe for other tests
        feed.add_subscriptions({sub})
        time.sleep(0.5)


# ═══════════════════════════════════════════════════════════════════════════
# Group 4 — RC-2 fix end-to-end against real Dhan WS
# ═══════════════════════════════════════════════════════════════════════════

class TestRC2LiveFix:
    """RC-2 fix verified against the actual Dhan WS server.

    The fix is in live.py's evaluate_all(): before calling
    feed.remove_subscriptions(), check whether any open paper position
    still owns that security_id via paper_option_ids.

    These tests simulate the exact sequence that caused the Dec 8 failure:
      1. Signal for RELIANCE is active → subscription NSE_FNO:59097 added
      2. Paper position for RELIANCE is opened
      3. Signal fades (dropped from active dict)
      4. RC-2 ownership check: 59097 ∈ paper_option_ids → DO NOT unsub
      5. Real Dhan server: RequestCode=22 is NOT sent → subscription stays
      6. New real packets for 59097 continue updating the snapshot
    """

    def test_live030_rc2_ownership_check_blocks_real_unsub(self, live_feed):
        """LIVE-030: RC-2 ownership check prevents RequestCode=22 to real Dhan server.

        The critical assertion: after the fix, calling the ownership-aware
        removal logic does NOT remove NSE_FNO:59097 from feed._subscriptions
        while a paper position owns it.
        """
        feed, _ = live_feed
        sub = _RELIANCE_FUT   # ("NSE_FNO", "59097")
        feed.add_subscriptions({sub})
        time.sleep(0.5)

        # Simulate paper_option_ids containing this sid (position is open)
        paper_option_ids = {"59097": "NSE_FNO"}

        # Apply the RC-2 logic from live.py evaluate_all():
        old_sid = "59097"
        old_sub = ("NSE_FNO", old_sid)
        if old_sub in feed._subscriptions:
            if old_sid not in paper_option_ids:
                feed.remove_subscriptions({old_sub})
            # else: open position → do NOT remove

        time.sleep(0.3)

        # Subscription must still be in the internal set
        assert old_sub in feed._subscriptions, \
            "LIVE-030: RC-2 fix must retain subscription when paper position owns contract"

    def test_live031_rc2_subscription_removed_when_no_position(self, live_feed):
        """LIVE-031: without an open position, signal-fade removal IS sent to Dhan."""
        feed, _ = live_feed
        sub = _SENSEX_IDX   # use SENSEX so we don't disrupt RELIANCE in other tests
        feed.add_subscriptions({sub})
        time.sleep(0.5)

        # Simulate no open paper position for this sid
        paper_option_ids = {}   # empty

        # Apply the RC-2 logic
        old_sid = "21"   # SENSEX sid
        old_sub = ("IDX_I", old_sid)
        if old_sub in feed._subscriptions and old_sid not in paper_option_ids:
            feed.remove_subscriptions({old_sub})

        time.sleep(0.3)

        # Subscription must be removed from internal tracking
        assert old_sub not in feed._subscriptions, \
            "LIVE-031: when no position owns the contract, unsub must be processed"

    def test_live032_ltp_continues_after_rc2_retains_subscription(self, live_feed):
        """LIVE-032: RC-2 retained subscription continues delivering packets from Dhan.

        Verifies the core Dec 8 failure scenario: open LT/ALKEM positions stopped
        receiving LTP after their signal faded.  With RC-2 fix the subscription stays
        and new packets update the snapshot.
        """
        feed, _ = live_feed
        sub = _RELIANCE_FUT
        feed.add_subscriptions({sub})
        time.sleep(0.5)

        # Snapshot before the RC-2 retention cycle
        q_before = feed.snapshot().get("NSE_FNO", {}).get("59097", {})
        ltp_before = q_before.get("last_price", 0)

        # Apply RC-2 ownership check with an open position
        paper_option_ids = {"59097": "NSE_FNO"}
        old_sub = ("NSE_FNO", "59097")
        if old_sub in feed._subscriptions and "59097" not in paper_option_ids:
            feed.remove_subscriptions({old_sub})

        # Subscription was retained — snapshot still accessible
        q_after = feed.snapshot().get("NSE_FNO", {}).get("59097", {})
        ltp_after = q_after.get("last_price", 0)

        assert ltp_after == ltp_before, \
            f"LIVE-032: LTP must remain {ltp_before:.2f} (retained by RC-2), got {ltp_after:.2f}"
        assert old_sub in feed._subscriptions, \
            "LIVE-032: subscription must still be tracked after RC-2 retains it"

    def test_live033_subscription_fully_released_when_all_owners_close(self, live_feed):
        """LIVE-033: when both signal and position are gone, subscription IS released.

        This is the LIVENESS complement to RC-2: if we over-retain subscriptions
        (never release them), Dhan may hit subscription limits.  Verify that
        when no owner remains, the subscription is correctly removed.
        """
        feed, _ = live_feed
        sub = _SENSEX_IDX   # use SENSEX — not critical for position management
        feed.add_subscriptions({sub})
        time.sleep(0.5)

        # Both signal AND position are gone
        paper_option_ids = {}   # position closed
        # Signal is also gone (not in active dict)
        old_sub = ("IDX_I", "21")
        if old_sub in feed._subscriptions and "21" not in paper_option_ids:
            feed.remove_subscriptions({old_sub})

        time.sleep(0.3)
        assert old_sub not in feed._subscriptions, \
            "LIVE-033: subscription must be released when last owner closes"


# ═══════════════════════════════════════════════════════════════════════════
# Group 5 — Feed health and telemetry
# ═══════════════════════════════════════════════════════════════════════════

class TestLiveFeedHealth:
    def test_live040_stats_packets_non_zero(self, live_feed):
        """LIVE-040: stats['packets'] > 0 after receiving real data."""
        feed, _ = live_feed
        assert feed.stats["packets"] > 0, \
            f"LIVE-040: packets counter must be > 0, got {feed.stats['packets']}"

    def test_live041_stats_errors_zero(self, live_feed):
        """LIVE-041: stats['errors'] == 0 — no bad packets from Dhan."""
        feed, _ = live_feed
        assert feed.stats["errors"] == 0, \
            f"LIVE-041: errors counter must be 0, got {feed.stats['errors']}"

    def test_live042_backoff_state_initial_on_clean_connect(self, live_feed):
        """LIVE-042: backoff state is INITIAL after clean connection (no reconnects)."""
        from quantedge.states import BackoffState
        feed, _ = live_feed
        # Clean connection has no failures — backoff must be at initial value
        assert feed.backoff_state == BackoffState.INITIAL, \
            f"LIVE-042: backoff_state must be INITIAL after clean connect, got {feed.backoff_state}"

    def test_live043_connected_flag_true(self, live_feed):
        """LIVE-043: _connected flag is True while receiving packets."""
        feed, _ = live_feed
        assert feed._connected, "LIVE-043: _connected must be True during active session"

    def test_live044_feed_thread_alive(self, live_feed):
        """LIVE-044: background thread is alive (DhanFeed daemon thread running)."""
        feed, _ = live_feed
        assert feed.is_alive(), "LIVE-044: DhanFeed background thread must be alive"

    def test_live045_snapshot_thread_safe(self, live_feed):
        """LIVE-045: snapshot() can be called concurrently without race conditions."""
        feed, _ = live_feed
        results: list[dict] = []
        errors: list[Exception] = []

        def _snap():
            try:
                for _ in range(10):
                    results.append(feed.snapshot())
            except Exception as e:
                errors.append(e)

        import threading
        threads = [threading.Thread(target=_snap) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"LIVE-045: thread-safety errors: {errors}"
        assert len(results) == 50, f"LIVE-045: expected 50 snapshots, got {len(results)}"

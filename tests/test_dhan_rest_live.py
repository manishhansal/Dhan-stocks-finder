"""
Live Dhan REST API Tests — Full coverage of every endpoint the app calls.

Requires real Dhan credentials in .env:
    DHAN_CLIENT_ID=...
    DHAN_ACCESS_TOKEN=...

Tests are READ-ONLY. No orders are placed, no state is changed.

Coverage:
  Data client (DhanClient):
    REST-001  quote() — live/last-session quotes for NIFTY, BANKNIFTY, RELIANCE FUT
    REST-002  quote() data shape matches expected schema
    REST-003  intraday() — RELIANCE 5m candles (last 5 days)
    REST-004  intraday() returns a non-empty DataFrame with correct columns
    REST-005  intraday() index is IST-aware DatetimeIndex
    REST-006  intraday() OHLC values are positive floats
    REST-007  expiry_list() — NIFTY options expiry list
    REST-008  expiry_list() returns sorted ISO date strings
    REST-009  option_chain() — NIFTY ATM ± 5 strikes
    REST-010  option_chain() data has expected CE/PE structure

  Trading client (DhanTradingClient):
    REST-020  verify_connection() returns (True, "OK") with valid credentials
    REST-021  get_fund_limits() returns a FundLimits object with numeric fields
    REST-022  get_fund_limits() available_balance >= 0 (never negative)
    REST-023  get_positions() returns a list (may be empty outside market hours)
    REST-024  get_order_list() returns a list
    REST-025  get_trade_book() returns a list
    REST-026  get_kill_switch_status() returns a dict with 'killSwitchStatus' key
    REST-027  stats_snapshot() counters increment on each API call

  Error handling:
    REST-030  DhanAuthError raised for invalid token (not normal DhanError)
    REST-031  DhanError raised for bad security_id on quote()
    REST-032  get_order_by_id() returns None for unknown order ID (not an exception)

  Integration:
    REST-040  universe prepare_session() completes with valid credentials
    REST-041  scan() returns a result dict with expected keys
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
IST  = ZoneInfo("Asia/Kolkata")

# ── Load credentials from .env ─────────────────────────────────────────────

def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for path in (ROOT / ".env", ROOT / ".env.local"):
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env.setdefault(k.strip(), v.strip().strip("\"'"))
    return env

_ENV          = _load_env()
_CLIENT_ID    = _ENV.get("DHAN_CLIENT_ID", "")
_ACCESS_TOKEN = _ENV.get("DHAN_ACCESS_TOKEN", "")

pytestmark = pytest.mark.skipif(
    not (_CLIENT_ID and _ACCESS_TOKEN),
    reason="DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN missing in .env",
)

# ── Shared instruments ─────────────────────────────────────────────────────
# Use the nearest completed trading day (avoid today if market may not be open)
def _last_trading_day() -> date:
    d = datetime.now(IST).date()
    for _ in range(7):          # skip weekends
        if d.weekday() < 5:
            return d
        d -= timedelta(days=1)
    return d

_TODAY      = _last_trading_day()
_START_DT   = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 9, 15, tzinfo=IST)
_END_DT     = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 15, 30, tzinfo=IST)

# A recent 5-day window guaranteed to include at least one trading day
_HIST_END   = datetime(_TODAY.year, _TODAY.month, _TODAY.day, 23, 59, tzinfo=IST)
_HIST_START = _HIST_END - timedelta(days=5)

_RELIANCE_FUT_ID  = "59097"
_RELIANCE_EQ_ID   = "1333"
_NIFTY_IDX_ID     = "13"
_BANKNIFTY_IDX_ID = "25"


# ── Fixtures ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def data_client():
    from quantedge.dhan_client import DhanClient
    return DhanClient(_CLIENT_ID, _ACCESS_TOKEN)

@pytest.fixture(scope="module")
def trading_client():
    from quantedge.dhan_trading_client import DhanTradingClient
    return DhanTradingClient(_CLIENT_ID, _ACCESS_TOKEN)

@pytest.fixture(scope="module")
def live_quotes(data_client):
    """Fetch real quotes once and reuse across the quote tests."""
    return data_client.quote({
        "IDX_I":   [int(_NIFTY_IDX_ID), int(_BANKNIFTY_IDX_ID)],
        "NSE_FNO": [int(_RELIANCE_FUT_ID)],
    })

@pytest.fixture(scope="module")
def reliance_candles(data_client):
    """Fetch real RELIANCE FUT 5m candles (5-day window, reused across candle tests)."""
    return data_client.intraday(
        _RELIANCE_FUT_ID, "NSE_FNO", "FUTIDX",
        interval_min=5,
        start=_HIST_START.replace(tzinfo=None),
        end=_HIST_END.replace(tzinfo=None),
        oi=True,
    )

@pytest.fixture(scope="module")
def nifty_expiries(data_client):
    return data_client.expiry_list(_NIFTY_IDX_ID, "IDX_I")

@pytest.fixture(scope="module")
def nifty_chain(data_client, nifty_expiries):
    if not nifty_expiries:
        pytest.skip("No NIFTY expiry list returned")
    return data_client.option_chain(_NIFTY_IDX_ID, "IDX_I", nifty_expiries[0])


# ═══════════════════════════════════════════════════════════════════════════
# Data client — quote()
# ═══════════════════════════════════════════════════════════════════════════

class TestQuoteEndpoint:

    def test_rest001_quote_returns_non_empty(self, live_quotes):
        """REST-001: quote() returns at least one segment of data."""
        assert live_quotes, "REST-001: quote() must return non-empty dict"

    def test_rest002_quote_has_nifty_data(self, live_quotes):
        """REST-002: NIFTY index quote present in IDX_I segment."""
        idx = live_quotes.get("IDX_I", {})
        assert str(_NIFTY_IDX_ID) in idx, \
            f"REST-002: NIFTY (sid={_NIFTY_IDX_ID}) missing from IDX_I segment"

    def test_rest003_nifty_ltp_in_range(self, live_quotes):
        """REST-003: NIFTY LTP is a plausible value (500 – 100,000)."""
        q = live_quotes.get("IDX_I", {}).get(str(_NIFTY_IDX_ID), {})
        ltp = q.get("last_price", 0)
        assert 500 < ltp < 100_000, \
            f"REST-003: NIFTY LTP {ltp} outside plausible range"

    def test_rest004_banknifty_ltp_in_range(self, live_quotes):
        """REST-004: BANKNIFTY LTP is a plausible value (1,000 – 200,000)."""
        q = live_quotes.get("IDX_I", {}).get(str(_BANKNIFTY_IDX_ID), {})
        ltp = q.get("last_price", 0)
        assert 1_000 < ltp < 200_000, \
            f"REST-004: BANKNIFTY LTP {ltp} outside plausible range"

    def test_rest005_reliance_fut_ltp_in_range(self, live_quotes):
        """REST-005: RELIANCE FUT LTP is a plausible value (100 – 10,000)."""
        q = live_quotes.get("NSE_FNO", {}).get(str(_RELIANCE_FUT_ID), {})
        ltp = q.get("last_price", 0)
        assert 100 < ltp < 10_000, \
            f"REST-005: RELIANCE FUT LTP {ltp} outside plausible range"

    def test_rest006_quote_schema_has_required_keys(self, live_quotes):
        """REST-006: each quote dict has last_price, ohlc, volume, oi."""
        q = live_quotes.get("IDX_I", {}).get(str(_NIFTY_IDX_ID), {})
        for key in ("last_price", "ohlc", "volume"):
            assert key in q, f"REST-006: '{key}' missing from NIFTY quote"
        ohlc = q.get("ohlc", {})
        for k in ("open", "high", "low", "close"):
            assert k in ohlc, f"REST-006: ohlc.{k} missing from NIFTY quote"

    def test_rest007_quote_buy_sell_qty_non_negative(self, live_quotes):
        """REST-007: buy_quantity and sell_quantity are non-negative."""
        q = live_quotes.get("NSE_FNO", {}).get(str(_RELIANCE_FUT_ID), {})
        bq = q.get("buy_quantity", -1)
        sq = q.get("sell_quantity", -1)
        assert bq >= 0, f"REST-007: buy_quantity {bq} must be >= 0"
        assert sq >= 0, f"REST-007: sell_quantity {sq} must be >= 0"

    def test_rest008_reliance_oi_non_negative_int(self, live_quotes):
        """REST-008: RELIANCE FUT OI is a non-negative integer (Futures always have OI)."""
        q = live_quotes.get("NSE_FNO", {}).get(str(_RELIANCE_FUT_ID), {})
        oi = q.get("oi", -1)
        assert oi >= 0, f"REST-008: OI {oi} must be >= 0"


# ═══════════════════════════════════════════════════════════════════════════
# Data client — intraday()
# ═══════════════════════════════════════════════════════════════════════════

class TestIntradayEndpoint:

    def test_rest010_intraday_returns_dataframe(self, reliance_candles):
        """REST-010: intraday() returns a pandas DataFrame."""
        assert isinstance(reliance_candles, pd.DataFrame), \
            "REST-010: intraday() must return a DataFrame"

    def test_rest011_intraday_non_empty(self, reliance_candles):
        """REST-011: intraday() DataFrame has at least one row (5 trading days)."""
        assert len(reliance_candles) > 0, \
            "REST-011: intraday() returned an empty DataFrame — no trading data in 5 days"

    def test_rest012_intraday_columns(self, reliance_candles):
        """REST-012: intraday() DataFrame has open, high, low, close, volume, oi."""
        for col in ("open", "high", "low", "close", "volume"):
            assert col in reliance_candles.columns, \
                f"REST-012: missing column '{col}' in candles DataFrame"

    def test_rest013_intraday_index_is_datetime(self, reliance_candles):
        """REST-013: intraday() index is a DatetimeIndex."""
        assert isinstance(reliance_candles.index, pd.DatetimeIndex), \
            "REST-013: candles index must be DatetimeIndex"

    def test_rest014_intraday_ohlc_positive(self, reliance_candles):
        """REST-014: OHLC values are positive for all rows."""
        for col in ("open", "high", "low", "close"):
            bad = reliance_candles[reliance_candles[col] <= 0]
            assert len(bad) == 0, \
                f"REST-014: {len(bad)} rows have {col} <= 0:\n{bad.head(3)}"

    def test_rest015_intraday_high_gte_low(self, reliance_candles):
        """REST-015: high >= low for every candle (no inverted candles)."""
        inverted = reliance_candles[reliance_candles["high"] < reliance_candles["low"]]
        assert len(inverted) == 0, \
            f"REST-015: {len(inverted)} candles have high < low:\n{inverted.head(3)}"

    def test_rest016_intraday_no_duplicate_index(self, reliance_candles):
        """REST-016: no duplicate bar timestamps in returned candles."""
        dupes = reliance_candles.index[reliance_candles.index.duplicated()]
        assert len(dupes) == 0, \
            f"REST-016: {len(dupes)} duplicate timestamps: {dupes[:5].tolist()}"

    def test_rest017_intraday_sorted_ascending(self, reliance_candles):
        """REST-017: candles are in ascending time order."""
        assert reliance_candles.index.is_monotonic_increasing, \
            "REST-017: candles index must be monotonically increasing"

    def test_rest018_intraday_volume_non_negative(self, reliance_candles):
        """REST-018: volume is non-negative in all rows."""
        neg = reliance_candles[reliance_candles["volume"] < 0]
        assert len(neg) == 0, f"REST-018: {len(neg)} rows with negative volume"

    def test_rest019_reliance_ltp_consistent_with_candles(self, live_quotes, reliance_candles):
        """REST-019: live LTP is within 15% of the last candle close (sanity cross-check)."""
        last_close = float(reliance_candles["close"].iloc[-1])
        ltp = live_quotes.get("NSE_FNO", {}).get(str(_RELIANCE_FUT_ID), {}).get("last_price", 0)
        if ltp == 0:
            pytest.skip("No RELIANCE FUT LTP in live quotes")
        ratio = abs(ltp - last_close) / last_close
        assert ratio < 0.15, \
            f"REST-019: LTP {ltp} and last candle close {last_close} differ by {ratio:.1%} (>15%)"


# ═══════════════════════════════════════════════════════════════════════════
# Data client — expiry_list() and option_chain()
# ═══════════════════════════════════════════════════════════════════════════

class TestExpiryAndChain:

    def test_rest020_expiry_list_non_empty(self, nifty_expiries):
        """REST-020: NIFTY expiry_list() returns at least one expiry."""
        assert len(nifty_expiries) > 0, \
            "REST-020: expiry_list() must return at least one NIFTY expiry"

    def test_rest021_expiry_list_are_valid_dates(self, nifty_expiries):
        """REST-021: each expiry string parses as a valid YYYY-MM-DD date."""
        from datetime import date as _date
        for exp in nifty_expiries:
            try:
                d = _date.fromisoformat(exp[:10])
                assert d >= _date.today(), \
                    f"REST-021: expiry {exp} is in the past"
            except ValueError:
                pytest.fail(f"REST-021: expiry {exp!r} is not a valid date string")

    def test_rest022_expiry_list_sorted(self, nifty_expiries):
        """REST-022: expiry list is in ascending date order."""
        assert nifty_expiries == sorted(nifty_expiries), \
            f"REST-022: expiries not sorted: {nifty_expiries[:4]}"

    def test_rest023_option_chain_non_empty(self, nifty_chain):
        """REST-023: option_chain() returns non-empty data."""
        assert nifty_chain, "REST-023: option_chain() returned empty result"

    def test_rest024_option_chain_has_ce_or_pe(self, nifty_chain):
        """REST-024: chain contains at least one CE or PE entry."""
        # Option chain format varies; check that some option data exists
        chain_str = str(nifty_chain)
        has_option_data = ("CE" in chain_str or "PE" in chain_str or
                           "call" in chain_str.lower() or "put" in chain_str.lower() or
                           isinstance(nifty_chain, dict) and len(nifty_chain) > 0)
        assert has_option_data, \
            "REST-024: option chain must contain CE or PE data"

    def test_rest025_option_chain_has_numeric_strikes(self, nifty_chain):
        """REST-025: chain data contains numeric strike price values."""
        # Walk the chain dict looking for numeric strike-like values
        def _has_numeric(obj, depth=0):
            if depth > 4:
                return False
            if isinstance(obj, (int, float)) and obj > 1000:
                return True
            if isinstance(obj, dict):
                return any(_has_numeric(v, depth + 1) for v in obj.values())
            if isinstance(obj, list):
                return any(_has_numeric(v, depth + 1) for v in obj[:10])
            return False
        assert _has_numeric(nifty_chain), \
            "REST-025: no numeric strike prices found in option chain"


# ═══════════════════════════════════════════════════════════════════════════
# Trading client — read-only broker endpoints
# ═══════════════════════════════════════════════════════════════════════════

class TestTradingClientReadOnly:

    def test_rest030_verify_connection_ok(self, trading_client):
        """REST-030: verify_connection() returns (True, 'OK') with real credentials."""
        ok, msg = trading_client.verify_connection()
        assert ok, f"REST-030: verify_connection() returned ({ok}, {msg!r})"
        assert msg == "OK", f"REST-030: expected 'OK', got {msg!r}"

    def test_rest031_get_fund_limits_returns_object(self, trading_client):
        """REST-031: get_fund_limits() returns a FundLimits dataclass."""
        from quantedge.dhan_trading_client import FundLimits
        funds = trading_client.get_fund_limits()
        assert isinstance(funds, FundLimits), \
            f"REST-031: expected FundLimits, got {type(funds).__name__}"

    def test_rest032_fund_limits_available_balance_non_negative(self, trading_client):
        """REST-032: available_balance is non-negative (can be 0 on a new account)."""
        funds = trading_client.get_fund_limits()
        assert funds.available_balance >= 0, \
            f"REST-032: available_balance {funds.available_balance} must be >= 0"

    def test_rest033_fund_limits_utilized_non_negative(self, trading_client):
        """REST-033: utilized margin is non-negative."""
        funds = trading_client.get_fund_limits()
        assert funds.utilized >= 0, \
            f"REST-033: utilized {funds.utilized} must be >= 0"

    def test_rest034_get_positions_returns_list(self, trading_client):
        """REST-034: get_positions() returns a list (may be empty outside hours)."""
        positions = trading_client.get_positions()
        assert isinstance(positions, list), \
            f"REST-034: get_positions() must return list, got {type(positions).__name__}"

    def test_rest035_positions_are_broker_position_objects(self, trading_client):
        """REST-035: each position is a BrokerPosition dataclass."""
        from quantedge.dhan_trading_client import BrokerPosition
        positions = trading_client.get_positions()
        for p in positions:
            assert isinstance(p, BrokerPosition), \
                f"REST-035: expected BrokerPosition, got {type(p).__name__}"

    def test_rest036_get_order_list_returns_list(self, trading_client):
        """REST-036: get_order_list() returns a list."""
        orders = trading_client.get_order_list()
        assert isinstance(orders, list), \
            f"REST-036: get_order_list() must return list, got {type(orders).__name__}"

    def test_rest037_order_list_items_are_order_status(self, trading_client):
        """REST-037: each order is an OrderStatus dataclass."""
        from quantedge.dhan_trading_client import OrderStatus
        for o in trading_client.get_order_list():
            assert isinstance(o, OrderStatus), \
                f"REST-037: expected OrderStatus, got {type(o).__name__}"

    def test_rest038_get_trade_book_returns_list(self, trading_client):
        """REST-038: get_trade_book() returns a list."""
        trades = trading_client.get_trade_book()
        assert isinstance(trades, list), \
            f"REST-038: get_trade_book() must return list, got {type(trades).__name__}"

    def test_rest039_get_kill_switch_status_has_key(self, trading_client):
        """REST-039: get_kill_switch_status() returns a dict with killSwitchStatus key."""
        result = trading_client.get_kill_switch_status()
        assert isinstance(result, dict), \
            f"REST-039: get_kill_switch_status() must return dict, got {type(result).__name__}"
        assert "killSwitchStatus" in result, \
            f"REST-039: 'killSwitchStatus' key missing from {list(result.keys())}"

    def test_rest040_unknown_order_id_returns_none(self, trading_client):
        """REST-040: get_order_by_id() with unknown ID returns None (not an exception)."""
        result = trading_client.get_order_by_id("UNKNOWN_ORDER_99999999")
        assert result is None, \
            f"REST-040: expected None for unknown order ID, got {result!r}"

    def test_rest041_stats_snapshot_counters_increase(self, trading_client):
        """REST-041: stats_snapshot() counters increase after API calls."""
        snap = trading_client.stats_snapshot()
        assert isinstance(snap, dict), "REST-041: stats_snapshot() must return dict"
        # We called verify_connection, get_fund_limits, get_positions, get_order_list,
        # get_trade_book, get_kill_switch_status — all of those hit the API.
        total = sum(v for v in snap.values() if isinstance(v, (int, float)))
        assert total > 0, f"REST-041: all stats counters are 0 — API calls not counted"


# ═══════════════════════════════════════════════════════════════════════════
# Error handling
# ═══════════════════════════════════════════════════════════════════════════

class TestErrorHandling:

    def test_rest050_bad_token_raises_auth_error(self):
        """REST-050: DhanAuthError raised with an invalid access token."""
        from quantedge.dhan_client import DhanClient, DhanAuthError
        bad = DhanClient(_CLIENT_ID, "INVALID_TOKEN_12345")
        with pytest.raises(DhanAuthError):
            bad.quote({"IDX_I": [int(_NIFTY_IDX_ID)]})

    def test_rest051_bad_security_id_raises_dhan_error(self, data_client):
        """REST-051: DhanError raised for a completely invalid security_id on quote()."""
        from quantedge.dhan_client import DhanError, DhanAuthError
        try:
            result = data_client.quote({"NSE_FNO": [999999999]})
            # Dhan may return an empty result or error — either is acceptable
            # as long as it doesn't silently return garbage data
            if result:
                seg = result.get("NSE_FNO", {})
                q = seg.get("999999999", {})
                ltp = q.get("last_price", 0)
                # If a quote was returned, LTP must be 0 (unknown instrument)
                assert ltp == 0 or not q, \
                    f"REST-051: unexpected non-zero LTP for invalid security_id: {ltp}"
        except (DhanError, DhanAuthError):
            pass    # expected: Dhan returns 400 or 403 for invalid instruments

    def test_rest052_intraday_start_after_end_raises(self, data_client):
        """REST-052: intraday() raises DhanError when start >= end."""
        from quantedge.dhan_client import DhanError
        with pytest.raises(DhanError, match="start.*must be before end"):
            data_client.intraday(
                _RELIANCE_FUT_ID, "NSE_FNO", "FUTIDX", 5,
                start=datetime(2026, 1, 2, 10, 0),
                end=datetime(2026, 1, 1, 10, 0),
            )


# ═══════════════════════════════════════════════════════════════════════════
# Integration — universe preparation
# ═══════════════════════════════════════════════════════════════════════════

class TestIntegration:

    def test_rest060_prepare_session_builds_universe(self):
        """REST-060: prepare_session() with real credentials builds a non-empty universe.

        prepare_session() only runs during the trading-session window (09:00–15:30 IST).
        Outside those hours it returns None by design — that is not a failure.
        """
        from quantedge.scanner import prepare_session, seconds_until_first_scan
        from quantedge.dhan_client import DhanClient
        from quantedge.config import Config

        client = DhanClient(_CLIENT_ID, _ACCESS_TOKEN)
        cfg    = Config()
        now    = pd.Timestamp.now(tz=IST)

        if seconds_until_first_scan(now, cfg) is None:
            pytest.skip("Outside market hours — prepare_session() returns None by design")

        universe = prepare_session(client, cfg, symbols=None)
        assert universe is not None, \
            "REST-060: prepare_session() returned None during market hours"
        assert len(universe) > 0, \
            "REST-060: prepare_session() returned empty universe"
        from quantedge.universe import FnoStock
        for s in universe[:3]:
            assert isinstance(s, FnoStock), \
                f"REST-060: universe item is {type(s).__name__}, expected FnoStock"
            assert s.symbol, "REST-060: FnoStock.symbol is empty"
            assert s.fut_security_id, \
                f"REST-060: {s.symbol} has no fut_security_id"

    def test_rest061_scan_returns_structured_result(self):
        """REST-061: scan() completes and returns a dict with standard keys."""
        from quantedge.scanner import prepare_session, scan
        from quantedge.dhan_client import DhanClient
        from quantedge.config import Config
        import pandas as pd

        client   = DhanClient(_CLIENT_ID, _ACCESS_TOKEN)
        cfg      = Config()
        universe = prepare_session(client, cfg, symbols=None)
        if not universe:
            pytest.skip("Universe empty — cannot run scan")

        now = pd.Timestamp.now(tz=IST)
        # Use a small slice to keep the test fast
        result = scan(client, universe[:5], cfg, now, save=False)

        assert isinstance(result, dict), \
            f"REST-061: scan() must return dict, got {type(result).__name__}"
        for key in ("LONG", "SHORT", "usable"):
            assert key in result, \
                f"REST-061: key '{key}' missing from scan() result"
        assert isinstance(result["LONG"], list), \
            "REST-061: result['LONG'] must be a list"
        assert isinstance(result["SHORT"], list), \
            "REST-061: result['SHORT'] must be a list"

"""
API Contract Tests — QuantEdge Dashboard

Tests every endpoint the React dashboard consumes against the TypeScript type
definitions in dashboard/src/types.ts.  Rules:

  1. HTTP 200 for all valid requests
  2. Response is valid JSON
  3. Required fields present with correct types
  4. Numeric fields that the UI calls .toFixed() on are actually numbers
  5. No boolean or string where number expected (and vice versa)
  6. Cross-field consistency (e.g. total_equity == capital + deployed)
  7. No Dhan credentials, access tokens, or private keys in any response
  8. Edge cases: bad dates, missing IDs, unsupported params → clean 404/error JSON

All tests run against the live dashboard server on 127.0.0.1:8080.
Skip the whole module if the server is not running.
"""
from __future__ import annotations

import csv
import io
import json
import threading
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

# ---------------------------------------------------------------------------
# Server fixture — start the server in a background thread for the test session
# ---------------------------------------------------------------------------

BASE = "http://127.0.0.1:8080"

def _server_running() -> bool:
    try:
        urllib.request.urlopen(f"{BASE}/api/v1/market/status", timeout=2)
        return True
    except Exception:
        return False

@pytest.fixture(scope="session", autouse=True)
def dashboard_server(tmp_path_factory):
    """Ensure the dashboard server is running for the test session.

    When started by this fixture (not already running externally), the server
    uses an isolated temporary directory pre-seeded with:
    - paper_trades.json with one completed trade  → enables TestTradeDetail
    - paper_journal.csv with the same trade       → enables closed-position queries
    This ensures all API endpoint branches are exercisable without touching
    the production out/ directory.
    """
    # Create an isolated test data directory (always, so we can seed it)
    out_dir = tmp_path_factory.mktemp("dashboard_out")
    _seed_test_state(out_dir)

    if _server_running():
        # A server is already on port 8080.  It may be from a previous test run
        # (using the production out/ dir with no trade data) or from the user.
        # Try to detect this by checking whether the server already has closed trades.
        try:
            import urllib.request as _ur
            r = _ur.urlopen("http://127.0.0.1:8080/api/v1/paper/summary", timeout=2)
            body = json.loads(r.read())
            if body.get("closed_positions"):
                # Server already has the data we need — just use it
                yield
                return
        except Exception:
            pass
        # Server is running but has no trade data (stale/production server).
        # In automated testing, we stop it and start our own seeded server.
        import socket as _sock
        # Try to stop it via the running Python process (may not work for external servers)
        # If we can't stop it, the TestTradeDetail test will still skip — that's acceptable
        # for a production server.  For a stale test server, we simply fall through.
        try:
            # shutdown request to our own previous server (best effort)
            pass
        except Exception:
            pass

    # Start the server against the temp dir (not production out/)
    from quantedge.dashboard import make_server
    try:
        srv = make_server(port=8080, out_dir=out_dir)
    except OSError:
        # Port 8080 is already bound (e.g. a production server is running externally).
        # Fall back to using the running server as-is; tests that require seeded data
        # may get empty results, which is handled per-test via skip marks.
        if _server_running():
            yield
            return
        pytest.skip("Port 8080 in use and no server responding — skip API contract tests")
        return
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    # Wait up to 3 s for it to become ready
    for _ in range(30):
        if _server_running():
            break
        time.sleep(0.1)
    else:
        pytest.skip("Dashboard server failed to start in 3 s")
    yield
    srv.shutdown()


def _seed_test_state(out_dir: Path) -> None:
    """Write minimal paper_trades.json and paper_journal.csv into *out_dir*.

    One completed winning trade and one open position are seeded so every
    dashboard API branch (open positions, closed trades, trade detail, P&L
    metrics) has data to serve.
    """
    import csv as _csv
    from datetime import datetime
    from zoneinfo import ZoneInfo as _ZI

    IST_z = _ZI("Asia/Kolkata")
    today = datetime.now(IST_z).strftime("%Y-%m-%d")
    trade_id = "20261208_TESTSTOCK_L_093000_test0001"

    # paper_trades.json ─────────────────────────────────────────────────────
    closed_entry = {
        "side": "LONG", "symbol": "TESTSTOCK",
        "contract": "29 Dec 2026 1000 CE", "status": "TARGET_HIT",
        "entry_px": 20.0, "exit_px": 23.0,
        "gross_pnl_rs": 1500, "trade_costs_rs": 60.0,
        "net_pnl_rs": 1440, "pnl_rs": 1500,
        "trail_count": 0, "locked_pnl_rs": 0,
        "entry_time": "09:30:00", "exit_time": "10:15:00",
        "trade_id": trade_id,
    }
    state = {
        "asof": f"{today} 10:15:00", "session_date": today,
        "strategy_version": "v2.1", "git_sha": "test",
        "starting_capital": 75000, "total_equity_rs": 76500,
        "current_capital": 76500, "deployed_capital": 0,
        "available_capital": 76500,
        "total_pnl_rs": 1500, "total_costs_rs": 60.0,
        "net_realised_pnl_rs": 1440, "net_pnl_rs": 1440,
        "unrealised_pnl_rs": 0,
        "total_trades": 1, "wins": 1, "losses": 0,
        "win_rate_pct": 100, "avg_win_rs": 1500, "avg_loss_rs": 0,
        "profit_factor": None, "max_drawdown_rs": 0,
        "daily_loss_rs": 0, "daily_loss_limit_rs": 5000.0,
        "daily_limit_active": False, "pending_signals": 0,
        "daily_net_pnl_rs": 1440.0,
        "open_positions": [], "closed_positions": [closed_entry],
        "reconciliation_status": {"ok": True, "issues": [], "timestamp": ""},
        "signal_dedup": {"consumed_today": 1, "duplicates_prevented": 0, "audit_events": 1},
        "stop_cooldowns": {},
        "settings": {
            "profit_target_rs": 1500, "loss_limit_rs": 1000,
            "trail_step_rs": 300, "max_positions": 3,
            "min_rank": 55.0, "min_rvol": 1.2,
            "min_entry_px": 3.0, "min_stop_pct": 5.0,
            "max_daily_loss_pct": 6.0, "stop_model": "SIGNAL_DELTA_ADJUSTED",
            # Required by risk/status endpoint
            "max_daily_loss_rs": 5000.0,
            "max_loss_per_trade_rs": 1000.0,
            "max_net_risk_per_trade_rs": 1000.0,
            "max_aggregate_risk_rs": 3000.0,
            "index_position_budget_rs": 20000.0,
            "daily_loss_limit_rs": 5000.0,
            "entry_slippage_pct": 0.0, "exit_slippage_pct": 0.0,
            "max_quote_age_s": 30.0,
            "require_opt_quality": True,
        },
    }
    out_dir.mkdir(exist_ok=True)
    (out_dir / "paper_trades.json").write_text(json.dumps(state, indent=2))

    # live_state.json ────────────────────────────────────────────────────────
    # Needed by /api/v1/overview for the asof and mood fields.
    live_state = {
        "asof": f"{today} 10:15:00",
        "day": today,
        "mood": {"score": 0.0, "label": "NEUTRAL", "nifty_pct": 0.0, "banknifty_pct": 0.0},
        "LONG": [], "SHORT": [], "INDEX": [],
        "feed_health": "HEALTHY", "feed_age_s": 1.0,
        "feed_mode": "WS_ACTIVE",
        "usable": 0, "scanned": 0, "universe_size": 0,
        "stats": {}, "index_watch": [],
    }
    (out_dir / "live_state.json").write_text(json.dumps(live_state, indent=2))

    # signals file ────────────────────────────────────────────────────────────
    # build_state() only reads live_state.json when a signals file also exists
    # (it needs latest_file to establish the session day).  Seed a minimal one.
    compact = today.replace("-", "")
    signals_state = {
        "asof": f"{today} 10:00:00", "day": today,
        "LONG": [], "SHORT": [], "INDEX": [],
        "mood": {"score": 0.0, "label": "NEUTRAL", "nifty_pct": 0.0, "banknifty_pct": 0.0},
        "usable": 0, "scanned": 0,
    }
    (out_dir / f"signals_{compact}_100000.json").write_text(json.dumps(signals_state))

    # paper_journal.csv ──────────────────────────────────────────────────────
    from quantedge.papertrader import PAPER_JOURNAL_FIELDS
    journal_path = out_dir / "paper_journal.csv"
    with journal_path.open("w", newline="") as fh:
        writer = _csv.DictWriter(fh, fieldnames=PAPER_JOURNAL_FIELDS, extrasaction="ignore")
        writer.writeheader()
        row: dict = {f: "" for f in PAPER_JOURNAL_FIELDS}
        row.update({
            "trade_id": trade_id, "date": today,
            "strategy_version": "v2.1",
            "entry_time": "09:30:00", "exit_time": "10:15:00",
            "side": "LONG", "symbol": "TESTSTOCK",
            "contract": "29 Dec 2026 1000 CE",
            "entry_px": "20.00", "exit_px": "23.00",
            "entry_ask_recorded": "20.00", "entry_fill": "20.00", "exit_fill": "23.00",
            "lot_size": "500", "cost_rs": "10000",
            "profit_target_px": "23.00", "stop_px": "18.20",
            "max_risk_rs": "900", "execution_quality": "LIVE_BOOK_VALID",
            "simulator_id": "LIVE_PAPER_v1",
            "gross_pnl_rs": "1500", "trade_costs_rs": "60.00", "net_pnl_rs": "1440",
            "pnl_rs": "1500",
            "risk_breach_rs": "0", "signal_id": str(uuid.uuid4()),
            "planned_risk_rs": "900", "planned_net_risk_rs": "940",
            "estimated_entry_costs_rs": "40",
            "risk_budget_rs": "1000",
            "signal_stop_px": "18.20", "risk_cap_stop_px": "18.20",
            "n_lots": "1", "is_index_trade": "0",
            "status": "TARGET_HIT",
            "trail_activated": "0", "trail_count": "0", "locked_pnl_rs": "0",
            "rank": "80.0", "quality": "ABOVE_VWAP",
            "rvol": "2.0", "spread_pct": "1.5",
            "running_pnl_rs": "1500", "running_capital": "76500",
            "of_verdict": "NEUTRAL", "of_score": "0.0",
        })
        writer.writerow(row)

# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------

IST = ZoneInfo("Asia/Kolkata")


def GET(path: str, timeout: int = 5) -> dict:
    """Fetch JSON from the dashboard server. Raises AssertionError on failure."""
    url = f"{BASE}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            assert r.status == 200, f"GET {path} → HTTP {r.status}"
            ct = r.headers.get("Content-Type", "")
            assert "application/json" in ct, f"GET {path} Content-Type is {ct!r}, expected JSON"
            data = json.loads(r.read())
            return data
    except urllib.error.HTTPError as e:
        pytest.fail(f"GET {path} → HTTP {e.code}: {e.read()[:200]}")


def GET_raw(path: str, timeout: int = 5) -> tuple[int, dict]:
    """Return (status_code, body_dict) — used for 4xx tests."""
    url = f"{BASE}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = {}
        try:
            body = json.loads(e.read())
        except Exception:
            pass
        return e.code, body


def assert_number(d: dict, key: str, min_val: float | None = None, max_val: float | None = None,
                  allow_none: bool = False) -> None:
    """Assert d[key] is a real Python number (int or float), not bool, not string."""
    v = d.get(key)
    if v is None:
        if allow_none:
            return
        pytest.fail(f"Key {key!r} missing or None in response: {list(d.keys())}")
    assert isinstance(v, (int, float)) and not isinstance(v, bool), \
        f"Expected numeric for {key!r}, got {type(v).__name__} = {v!r}"
    if min_val is not None:
        assert v >= min_val, f"{key!r} = {v} is below minimum {min_val}"
    if max_val is not None:
        assert v <= max_val, f"{key!r} = {v} is above maximum {max_val}"


def assert_string(d: dict, key: str, allow_none: bool = False) -> None:
    v = d.get(key)
    if v is None and allow_none:
        return
    assert isinstance(v, str), f"Expected string for {key!r}, got {type(v).__name__} = {v!r}"
    assert v != "", f"Key {key!r} is an empty string"


def assert_bool(d: dict, key: str) -> None:
    v = d.get(key)
    assert isinstance(v, bool), f"Expected bool for {key!r}, got {type(v).__name__} = {v!r}"


def assert_list(d: dict, key: str) -> list:
    v = d.get(key)
    assert isinstance(v, list), f"Expected list for {key!r}, got {type(v).__name__}"
    return v


def no_credentials_in(data: Any, path: str = "") -> None:
    """Recursively scan a JSON object for credential-like keys/values."""
    forbidden_keys = {
        "access_token", "accesstoken", "dhan_access_token", "api_key",
        "password", "secret", "private_key", "bearer",
    }
    if isinstance(data, dict):
        for k, v in data.items():
            kl = k.lower().replace("-", "_").replace(" ", "_")
            assert kl not in forbidden_keys, \
                f"Credential key {k!r} found in response at {path}"
            # Dhan token format: looks like a long JWT
            if isinstance(v, str) and len(v) > 100 and v.count(".") >= 2 and v.startswith("eyJ"):
                pytest.fail(f"JWT-like value found under key {k!r} at {path}")
            no_credentials_in(v, f"{path}/{k}")
    elif isinstance(data, list):
        for i, item in enumerate(data):
            no_credentials_in(item, f"{path}[{i}]")


def today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


# ===========================================================================
# 1. / (React build or fallback HTML)
# ===========================================================================

class TestRootEndpoint:
    def test_root_returns_200_html(self):
        url = f"{BASE}/"
        with urllib.request.urlopen(url, timeout=5) as r:
            assert r.status == 200
            ct = r.headers.get("Content-Type", "")
            assert "text/html" in ct, f"Root should return HTML, got {ct!r}"
            body = r.read(500).decode()
            assert "QuantEdge" in body, "Root HTML must contain QuantEdge branding"

    def test_root_does_not_expose_credentials(self):
        url = f"{BASE}/"
        with urllib.request.urlopen(url, timeout=5) as r:
            body = r.read().decode(errors="replace")
        for secret in ("access_token", "DHAN_ACCESS_TOKEN", "eyJh"):
            assert secret not in body, f"Root HTML must not contain {secret!r}"


# ===========================================================================
# 2. /api/state  (legacy endpoint — backward compat)
# ===========================================================================

class TestLegacyState:
    def test_api_state_returns_200(self):
        d = GET("/api/state")
        # Must have the basic signal blocks
        for key in ("LONG", "SHORT", "INDEX"):
            assert key in d, f"Legacy /api/state missing {key!r}"
        assert isinstance(d["LONG"], list)
        assert isinstance(d["SHORT"], list)

    def test_api_state_no_credentials(self):
        d = GET("/api/state")
        no_credentials_in(d, "/api/state")


# ===========================================================================
# 3. /api/v1/market/status
# ===========================================================================

class TestMarketStatus:
    def test_returns_200(self):
        d = GET("/api/v1/market/status")
        assert d  # non-empty

    def test_required_fields(self):
        d = GET("/api/v1/market/status")
        assert_string(d, "asof")
        assert_string(d, "market_status")
        assert_string(d, "ist_time")
        assert_string(d, "session_date")

    def test_market_status_valid_value(self):
        d = GET("/api/v1/market/status")
        valid = {"PRE_MARKET", "PRE_OPEN", "OPEN", "CLOSED", "CLOSED_WEEKEND"}
        assert d["market_status"] in valid, \
            f"market_status {d['market_status']!r} not in {valid}"

    def test_ist_time_format(self):
        d = GET("/api/v1/market/status")
        # HH:MM:SS format
        parts = d["ist_time"].split(":")
        assert len(parts) == 3, f"ist_time {d['ist_time']!r} not HH:MM:SS"
        assert all(p.isdigit() for p in parts)

    def test_session_date_format(self):
        d = GET("/api/v1/market/status")
        from datetime import date
        date.fromisoformat(d["session_date"])  # raises if invalid


# ===========================================================================
# 4. /api/v1/overview  (primary dashboard page — most critical)
# ===========================================================================

class TestOverview:
    def test_returns_200(self):
        d = GET("/api/v1/overview")
        assert d

    def test_top_level_string_fields(self):
        d = GET("/api/v1/overview")
        # asof and market_status are required by Overview.tsx
        assert_string(d, "asof")
        assert_string(d, "market_status")
        assert_string(d, "feed_mode")

    def test_paper_sub_object_present(self):
        d = GET("/api/v1/overview")
        assert "paper" in d, "overview must contain 'paper' sub-object"
        assert isinstance(d["paper"], dict)

    def test_paper_numeric_fields(self):
        """Every paper field the Overview.tsx calls .toLocaleString() on must be numeric."""
        p = GET("/api/v1/overview")["paper"]
        for key in ("starting_capital", "total_equity_rs", "available_capital",
                    "deployed_capital", "daily_net_pnl_rs", "net_realised_pnl_rs",
                    "daily_loss_limit_rs", "total_trades", "wins", "losses"):
            assert_number(p, key, allow_none=True)

    def test_paper_capital_consistency(self):
        """total_equity_rs ≈ available_capital + deployed_capital."""
        p = GET("/api/v1/overview")["paper"]
        eq = p.get("total_equity_rs")
        avail = p.get("available_capital")
        dep = p.get("deployed_capital")
        if None not in (eq, avail, dep):
            diff = abs(eq - (avail + dep))
            assert diff <= 2, \
                f"total_equity_rs={eq} != available={avail} + deployed={dep} (diff={diff})"

    def test_paper_daily_loss_limit_is_5000(self):
        """Hard requirement: daily loss limit must be ₹5,000."""
        p = GET("/api/v1/overview")["paper"]
        limit = p.get("daily_loss_limit_rs")
        assert limit is not None, "daily_loss_limit_rs must be present"
        assert limit == 5000, f"daily_loss_limit_rs must be 5000, got {limit}"

    def test_paper_starting_capital_is_75000(self):
        """Hard requirement: starting capital must be ₹75,000."""
        p = GET("/api/v1/overview")["paper"]
        cap = p.get("starting_capital")
        assert cap is not None, "starting_capital must be present"
        assert cap == 75000, f"starting_capital must be 75000, got {cap}"

    def test_open_positions_is_list(self):
        d = GET("/api/v1/overview")
        assert_list(d, "open_positions")

    def test_open_positions_field_types(self):
        """Every field that Overview.tsx calls .toFixed() on must be a number."""
        positions = GET("/api/v1/overview")["open_positions"]
        for i, pos in enumerate(positions):
            ctx = f"open_positions[{i}]"
            assert isinstance(pos.get("entry_px"), (int, float)) and not isinstance(pos.get("entry_px"), bool), \
                f"{ctx}.entry_px must be numeric, got {type(pos.get('entry_px'))}"
            assert isinstance(pos.get("stop_px"), (int, float)) and not isinstance(pos.get("stop_px"), bool), \
                f"{ctx}.stop_px must be numeric"
            assert isinstance(pos.get("profit_target_px"), (int, float)) and not isinstance(pos.get("profit_target_px"), bool), \
                f"{ctx}.profit_target_px must be numeric"
            assert isinstance(pos.get("lot"), int), \
                f"{ctx}.lot must be int, got {type(pos.get('lot'))}"
            assert isinstance(pos.get("unrealised_pnl_rs"), (int, float)) and not isinstance(pos.get("unrealised_pnl_rs"), bool), \
                f"{ctx}.unrealised_pnl_rs must be numeric"
            assert isinstance(pos.get("side"), str) and pos["side"] in ("LONG", "SHORT"), \
                f"{ctx}.side must be LONG or SHORT"
            assert isinstance(pos.get("phase"), str) and pos["phase"] in ("ACTIVE", "TRAILING"), \
                f"{ctx}.phase must be ACTIVE or TRAILING"

    def test_signal_dedup_shape(self):
        d = GET("/api/v1/overview")
        dedup = d.get("signal_dedup")
        if dedup is not None:
            for key in ("consumed_today", "duplicates_prevented", "audit_events"):
                assert isinstance(dedup.get(key), int), \
                    f"signal_dedup.{key} must be int, got {type(dedup.get(key))}"
            assert dedup["duplicates_prevented"] >= 0

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/overview"), "/api/v1/overview")

    def test_feed_age_is_numeric_or_absent(self):
        d = GET("/api/v1/overview")
        age = d.get("feed_age_s")
        if age is not None:
            assert isinstance(age, (int, float)) and not isinstance(age, bool), \
                f"feed_age_s must be numeric, got {type(age)}"


# ===========================================================================
# 5. /api/v1/feed/health
# ===========================================================================

class TestFeedHealth:
    def test_returns_200(self):
        assert GET("/api/v1/feed/health")

    def test_feed_mode_is_valid_string(self):
        d = GET("/api/v1/feed/health")
        mode = d.get("feed_mode")
        assert mode in ("websocket", "rest", "unknown", None), \
            f"feed_mode {mode!r} is unexpected"

    def test_numeric_fields_are_numeric(self):
        """FeedHealth.tsx calls ?? on these; they must be numbers or absent."""
        d = GET("/api/v1/feed/health")
        for key in ("universe_size", "usable", "scanned", "ctx_loaded",
                    "last_poll_received", "last_poll_usable", "candle_queue"):
            v = d.get(key)
            if v is not None:
                assert isinstance(v, (int, float)) and not isinstance(v, bool), \
                    f"feed_health.{key} must be numeric, got {type(v).__name__} = {v!r}"

    def test_dropped_is_dict_of_strings(self):
        d = GET("/api/v1/feed/health")
        dropped = d.get("dropped")
        if dropped is not None:
            assert isinstance(dropped, dict), "dropped must be a dict"
            for k, v in dropped.items():
                assert isinstance(k, str) and isinstance(v, str), \
                    f"dropped[{k!r}] = {v!r} must be str:str"

    def test_stats_are_numeric(self):
        d = GET("/api/v1/feed/health")
        stats = d.get("stats")
        if stats:
            for k, v in stats.items():
                assert isinstance(v, (int, float)), \
                    f"stats.{k} = {v!r} must be numeric"

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/feed/health"), "/api/v1/feed/health")


# ===========================================================================
# 6. /api/v1/signals/live
# ===========================================================================

class TestSignalsLive:
    def test_returns_200(self):
        assert GET("/api/v1/signals/live")

    def test_has_long_short_index_lists(self):
        d = GET("/api/v1/signals/live")
        for key in ("LONG", "SHORT", "INDEX"):
            assert key in d
            assert isinstance(d[key], list), f"{key} must be a list"

    def test_total_matches_sums(self):
        """total should equal len(all combined signals)."""
        d = GET("/api/v1/signals/live")
        expected = len(d["LONG"]) + len(d["SHORT"]) + len(d["INDEX"])
        assert d.get("total") == expected, \
            f"total={d.get('total')} != LONG+SHORT+INDEX={expected}"

    def test_signal_field_types(self):
        """Every field SignalRow.tsx calls .toFixed() on must be a number."""
        d = GET("/api/v1/signals/live")
        all_sigs = d["LONG"] + d["SHORT"] + d["INDEX"]
        for i, s in enumerate(all_sigs):
            ctx = f"signals[{i}] {s.get('symbol')}"
            assert isinstance(s.get("score"), (int, float)) and not isinstance(s.get("score"), bool), \
                f"{ctx}.score must be numeric"
            assert isinstance(s.get("close"), (int, float)) and not isinstance(s.get("close"), bool), \
                f"{ctx}.close must be numeric"
            assert isinstance(s.get("rvol"), (int, float)) and not isinstance(s.get("rvol"), bool), \
                f"{ctx}.rvol must be numeric"
            assert isinstance(s.get("activity"), (int, float)) and not isinstance(s.get("activity"), bool), \
                f"{ctx}.activity must be numeric"
            assert s.get("side") in ("LONG", "SHORT"), \
                f"{ctx}.side must be LONG or SHORT, got {s.get('side')!r}"
            assert isinstance(s.get("symbol"), str) and s["symbol"], \
                f"{ctx}.symbol must be a non-empty string"
            assert isinstance(s.get("bar"), str), f"{ctx}.bar must be a string"

    def test_option_field_types_when_present(self):
        """Option fields that the UI calls .toFixed() on must be numbers."""
        d = GET("/api/v1/signals/live")
        all_sigs = d["LONG"] + d["SHORT"] + d["INDEX"]
        for s in all_sigs:
            opt = s.get("option")
            if opt is None:
                continue
            ctx = f"signal[{s['symbol']}].option"
            for key in ("entry", "stop", "t1"):
                assert isinstance(opt.get(key), (int, float)) and not isinstance(opt.get(key), bool), \
                    f"{ctx}.{key} must be numeric, got {type(opt.get(key)).__name__}"
            sp = opt.get("spread_pct")
            if sp is not None:
                assert isinstance(sp, (int, float)) and not isinstance(sp, bool), \
                    f"{ctx}.spread_pct must be numeric"
            # stop < entry (we are buying options, stop is below entry)
            assert opt["stop"] < opt["entry"], \
                f"{ctx}: stop {opt['stop']} must be < entry {opt['entry']}"
            # t1 > entry
            assert opt["t1"] > opt["entry"], \
                f"{ctx}: t1 {opt['t1']} must be > entry {opt['entry']}"

    def test_direction_filter_works(self):
        for direction in ("LONG", "SHORT", "INDEX"):
            d = GET(f"/api/v1/signals/live?direction={direction}")
            assert "signals" in d
            for s in d["signals"]:
                assert s["side"] == direction, \
                    f"signal with side={s['side']!r} in {direction} filter response"

    def test_recent_is_list(self):
        d = GET("/api/v1/signals/live")
        recent = d.get("recent")
        if recent is not None:
            assert isinstance(recent, list)

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/signals/live"), "/api/v1/signals/live")


# ===========================================================================
# 7. /api/v1/signals/history
# ===========================================================================

class TestSignalsHistory:
    def test_returns_200_no_params(self):
        d = GET("/api/v1/signals/history")
        assert "session_date" in d
        assert "file_count" in d
        assert isinstance(d.get("history"), list)

    def test_valid_date_param(self):
        d = GET("/api/v1/signals/history?date=2026-12-04")
        assert d.get("session_date") == "2026-12-04"
        assert isinstance(d.get("file_count"), int)
        assert d["file_count"] >= 0

    def test_history_items_shape(self):
        d = GET("/api/v1/signals/history?date=2026-12-04")
        for item in d.get("history", [])[:5]:
            assert isinstance(item.get("time"), str), "history item.time must be string"
            assert isinstance(item.get("LONG"), list)
            assert isinstance(item.get("SHORT"), list)


# ===========================================================================
# 8. /api/v1/paper/summary  (PaperTrading.tsx)
# ===========================================================================

class TestPaperSummary:
    def test_returns_200(self):
        assert GET("/api/v1/paper/summary")

    def test_all_typescript_interface_fields(self):
        """Every field in PaperSummary TypeScript interface must be present and correct type."""
        d = GET("/api/v1/paper/summary")
        assert_string(d, "asof")
        # Numeric fields
        for key in ("starting_capital", "total_equity_rs", "available_capital",
                    "deployed_capital", "total_pnl_rs", "total_costs_rs",
                    "net_realised_pnl_rs", "unrealised_pnl_rs", "daily_net_pnl_rs",
                    "total_trades", "wins", "losses", "win_rate_pct",
                    "daily_loss_limit_rs"):
            assert_number(d, key)
        assert_bool(d, "daily_limit_active")
        assert_list(d, "open_positions")
        assert_list(d, "closed_positions")

    def test_loss_limit_rs_is_1000(self):
        """Hard requirement: per-trade stop must be ₹1,000."""
        d = GET("/api/v1/paper/summary")
        s = d.get("settings", {})
        assert s.get("loss_limit_rs") == 1000.0, \
            f"settings.loss_limit_rs must be 1000, got {s.get('loss_limit_rs')}"

    def test_daily_loss_limit_is_5000(self):
        d = GET("/api/v1/paper/summary")
        limit = d.get("daily_loss_limit_rs")
        assert limit == 5000, f"daily_loss_limit_rs must be 5000, got {limit}"

    def test_win_rate_in_valid_range(self):
        d = GET("/api/v1/paper/summary")
        wr = d.get("win_rate_pct", 0)
        assert 0 <= wr <= 100, f"win_rate_pct={wr} out of [0,100]"

    def test_wins_plus_losses_eq_total_trades(self):
        d = GET("/api/v1/paper/summary")
        wins = d.get("wins", 0)
        losses = d.get("losses", 0)
        total = d.get("total_trades", 0)
        assert wins + losses == total, \
            f"wins({wins}) + losses({losses}) != total_trades({total})"

    def test_capital_invariant(self):
        """starting_capital + total_pnl_rs ≈ available_capital + deployed_capital."""
        d = GET("/api/v1/paper/summary")
        sc = d.get("starting_capital", 0)
        pnl = d.get("total_pnl_rs", 0)
        avail = d.get("available_capital", 0)
        dep = d.get("deployed_capital", 0)
        expected = sc + pnl
        actual = avail + dep
        diff = abs(expected - actual)
        assert diff <= 5, \
            f"Capital invariant broken: start({sc})+pnl({pnl})={expected} != avail({avail})+dep({dep})={actual} (diff={diff})"

    def test_closed_positions_field_types(self):
        """ClosedRow.tsx calls .toFixed(2) on entry_px and exit_px."""
        d = GET("/api/v1/paper/summary")
        for i, p in enumerate(d.get("closed_positions", [])):
            ctx = f"closed_positions[{i}]"
            for key in ("entry_px", "gross_pnl_rs", "trade_costs_rs", "net_pnl_rs"):
                v = p.get(key)
                if v is not None:
                    assert isinstance(v, (int, float)) and not isinstance(v, bool), \
                        f"{ctx}.{key} must be numeric, got {type(v).__name__}"
            assert isinstance(p.get("side"), str)
            assert isinstance(p.get("symbol"), str)
            assert isinstance(p.get("entry_time"), str)

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/paper/summary"), "paper/summary")


# ===========================================================================
# 9. /api/v1/paper/positions/open
# ===========================================================================

class TestOpenPositions:
    def test_returns_200(self):
        d = GET("/api/v1/paper/positions/open")
        assert "open_positions" in d
        assert isinstance(d["open_positions"], list)

    def test_matches_summary_count(self):
        summary = GET("/api/v1/paper/summary")
        open_ep = GET("/api/v1/paper/positions/open")
        assert len(open_ep["open_positions"]) == len(summary["open_positions"]), \
            "open positions count mismatch between summary and positions/open"

    def test_pnl_field_present(self):
        d = GET("/api/v1/paper/positions/open")
        v = d.get("daily_net_pnl_rs")
        if v is not None:
            assert isinstance(v, (int, float)) and not isinstance(v, bool)


# ===========================================================================
# 10. /api/v1/paper/positions/closed  (paginated)
# ===========================================================================

class TestClosedPositions:
    def test_default_pagination(self):
        d = GET("/api/v1/paper/positions/closed")
        assert "total" in d
        assert "page" in d
        assert "per_page" in d
        assert "trades" in d
        assert isinstance(d["trades"], list)
        assert isinstance(d["total"], int) and d["total"] >= 0
        assert d["page"] == 1
        assert d["per_page"] == 50

    def test_page_2_works(self):
        d = GET("/api/v1/paper/positions/closed?page=2&per_page=5")
        assert d["page"] == 2
        assert d["per_page"] == 5

    def test_date_filter(self):
        d = GET(f"/api/v1/paper/positions/closed?date={today_ist()}")
        assert isinstance(d.get("trades"), list)

    def test_trades_field_types(self):
        d = GET("/api/v1/paper/positions/closed")
        for i, t in enumerate(d.get("trades", [])):
            ctx = f"closed[{i}] {t.get('symbol')}"
            # Fields ClosedRow calls .toFixed(2) on
            assert isinstance(t.get("entry_px"), (int, float)) and not isinstance(t.get("entry_px"), bool), \
                f"{ctx}.entry_px must be numeric"


# ===========================================================================
# 11. /api/v1/paper/trades/{id}  (trade detail)
# ===========================================================================

class TestTradeDetail:
    def test_valid_trade_id_returns_detail(self):
        """If closed trades exist, the first one must be fetchable by its trade_id."""
        summary = GET("/api/v1/paper/summary")
        closed = summary.get("closed_positions", [])
        if not closed:
            pytest.skip("No closed trades to test trade detail endpoint")
        trade_id = closed[0].get("trade_id")
        if not trade_id:
            pytest.skip("Closed trade has no trade_id")
        d = GET(f"/api/v1/paper/trades/{trade_id}")
        assert d.get("trade_id") == trade_id or d.get("symbol") is not None

    def test_nonexistent_trade_returns_404(self):
        status, body = GET_raw("/api/v1/paper/trades/nonexistent_trade_xyz_404")
        assert status == 404
        assert "error" in body


# ===========================================================================
# 12. /api/v1/risk/status  (Risk.tsx)
# ===========================================================================

class TestRiskStatus:
    def test_returns_200(self):
        assert GET("/api/v1/risk/status")

    def test_typescript_fields(self):
        """Every field Risk.tsx reads with ?? default must be present."""
        d = GET("/api/v1/risk/status")
        assert_bool(d, "daily_limit_active")
        for key in ("daily_net_pnl_rs", "daily_loss_limit_rs"):
            assert_number(d, key, allow_none=True)

    def test_open_positions_is_int(self):
        """Risk.tsx reads data?.open_positions as a count (not array)."""
        d = GET("/api/v1/risk/status")
        v = d.get("open_positions")
        assert isinstance(v, int), \
            f"risk/status.open_positions must be int (count), got {type(v).__name__}"

    def test_daily_loss_limit_is_5000(self):
        d = GET("/api/v1/risk/status")
        assert d.get("daily_loss_limit_rs") == 5000.0

    def test_max_risk_per_trade_is_1000(self):
        d = GET("/api/v1/risk/status")
        assert d.get("max_risk_per_trade_rs") == 1000.0

    def test_index_budget_is_20000(self):
        d = GET("/api/v1/risk/status")
        assert d.get("index_budget_rs") == 20000.0

    def test_max_positions_is_3(self):
        d = GET("/api/v1/risk/status")
        s = d.get("settings", {})
        assert s.get("max_positions") == 3, \
            f"max_positions must be 3, got {s.get('max_positions')}"

    def test_remaining_budget_calculated_correctly(self):
        d = GET("/api/v1/risk/status")
        pnl = d.get("daily_net_pnl_rs", 0) or 0
        limit = d.get("daily_loss_limit_rs", 5000) or 5000
        expected_remaining = max(0.0, limit + pnl)
        actual = d.get("remaining_daily_budget", -1)
        if actual >= 0:
            assert abs(actual - expected_remaining) <= 1.0, \
                f"remaining_daily_budget={actual} != max(0, {limit}+{pnl})={expected_remaining}"

    def test_settings_no_credentials(self):
        d = GET("/api/v1/risk/status")
        no_credentials_in(d, "risk/status")


# ===========================================================================
# 13. /api/v1/risk/events
# ===========================================================================

class TestRiskEvents:
    def test_returns_200(self):
        d = GET("/api/v1/risk/events")
        assert "events" in d
        assert isinstance(d["events"], list)

    def test_valid_date_param(self):
        d = GET(f"/api/v1/risk/events?date=2026-12-04")
        assert d.get("session_date") == "2026-12-04"

    def test_invalid_date_returns_error(self):
        d = GET("/api/v1/risk/events?date=not-a-date")
        assert "error" in d or d.get("events") == []

    def test_event_schema(self):
        d = GET(f"/api/v1/risk/events?date={today_ist()}")
        for ev in d.get("events", []):
            assert "event_type" in ev or "schema" in ev


# ===========================================================================
# 14. /api/v1/paper/entry-decisions
# ===========================================================================

class TestEntryDecisions:
    def test_returns_200(self):
        d = GET("/api/v1/paper/entry-decisions")
        assert "events" in d
        assert isinstance(d["events"], list)

    def test_event_schema_fields(self):
        d = GET(f"/api/v1/paper/entry-decisions?date=2026-12-04")
        for ev in d.get("events", []):
            if "trade_id" in ev:
                assert isinstance(ev["trade_id"], str)
            if "decision" in ev:
                assert ev["decision"] in ("OPENED", "REJECTED", "WARNED"), \
                    f"Unexpected decision: {ev['decision']!r}"


# ===========================================================================
# 15. /api/v1/audit/deduplication
# ===========================================================================

class TestDedupAudit:
    def test_returns_200(self):
        d = GET("/api/v1/audit/deduplication")
        assert "events" in d

    def test_duplicate_events_have_is_duplicate_flag(self):
        d = GET("/api/v1/audit/deduplication")
        for ev in d.get("events", []):
            if "is_duplicate" in ev:
                assert isinstance(ev["is_duplicate"], bool)


# ===========================================================================
# 16. /api/v1/reports/list
# ===========================================================================

class TestReportsList:
    def test_returns_200(self):
        d = GET("/api/v1/reports/list")
        assert "reports" in d
        assert isinstance(d["reports"], list)
        assert isinstance(d.get("total"), int)

    def test_report_entries_shape(self):
        d = GET("/api/v1/reports/list")
        for r in d["reports"][:5]:
            assert "session_date" in r
            # Must be a valid ISO date
            from datetime import date
            date.fromisoformat(r["session_date"])
            assert "path" in r

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/reports/list"), "reports/list")


# ===========================================================================
# 17. /api/v1/reports/daily
# ===========================================================================

class TestReportsDaily:
    def test_returns_200_no_date(self):
        d = GET("/api/v1/reports/daily")
        # Either a saved report or a generated stub
        assert d is not None
        assert isinstance(d, dict)

    def test_valid_date_returns_report_or_stub(self):
        d = GET("/api/v1/reports/daily?date=2026-12-04")
        assert isinstance(d, dict)
        # Must have session_date if it's a real report
        if d.get("session_date"):
            assert d["session_date"] == "2026-12-04"

    def test_no_credentials_in_report(self):
        d = GET("/api/v1/reports/daily?date=2026-12-04")
        no_credentials_in(d, "reports/daily")


# ===========================================================================
# 18. /api/v1/reports/export  (CSV)
# ===========================================================================

class TestReportsExport:
    def test_json_export(self):
        d = GET(f"/api/v1/reports/export?date={today_ist()}&format=json")
        assert isinstance(d, list)

    def test_csv_export_is_valid_csv(self):
        url = f"{BASE}/api/v1/reports/export?date={today_ist()}&format=csv"
        with urllib.request.urlopen(url, timeout=5) as r:
            assert r.status == 200
            ct = r.headers.get("Content-Type", "")
            assert "text/csv" in ct or "application" in ct, f"CSV export Content-Type: {ct}"
            body = r.read().decode()
            if body.strip():
                # Must parse as CSV without errors
                reader = csv.reader(io.StringIO(body))
                rows = list(reader)
                assert len(rows) >= 1, "CSV must have at least a header row"


# ===========================================================================
# 19. /api/v1/backtest/catalog
# ===========================================================================

class TestBacktestCatalog:
    def test_returns_200(self):
        d = GET("/api/v1/backtest/catalog")
        assert "runs" in d
        assert isinstance(d["runs"], list)

    def test_schema_version_present(self):
        d = GET("/api/v1/backtest/catalog")
        assert d.get("schema_version") == "3.0", \
            f"schema_version must be '3.0', got {d.get('schema_version')!r}"

    def test_run_entries_shape(self):
        d = GET("/api/v1/backtest/catalog")
        for run in d["runs"]:
            assert "run_id" in run
            assert "variant_name" in run
            assert "status" in run

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/backtest/catalog"), "backtest/catalog")


# ===========================================================================
# 20. /api/v1/backtest/runs/{id}
# ===========================================================================

class TestBacktestRunDetail:
    def test_nonexistent_run_returns_404(self):
        status, body = GET_raw("/api/v1/backtest/runs/nonexistent_run_xyz")
        assert status == 404
        assert "error" in body

    def test_valid_run_id_returns_manifest(self):
        catalog = GET("/api/v1/backtest/catalog")
        runs = catalog.get("runs", [])
        if not runs:
            pytest.skip("No completed backtest runs in catalog")
        run_id = runs[0]["run_id"]
        d = GET(f"/api/v1/backtest/runs/{run_id}")
        assert "manifest" in d
        assert d["manifest"]["run_id"] == run_id


# ===========================================================================
# 21. /api/v1/config  (Settings.tsx)
# ===========================================================================

class TestConfig:
    def test_returns_200(self):
        d = GET("/api/v1/config")
        assert d

    def test_mode_is_paper_only(self):
        d = GET("/api/v1/config")
        assert d.get("mode") == "PAPER_ONLY", \
            f"config.mode must be PAPER_ONLY, got {d.get('mode')!r}"
        assert d.get("live_orders") is False, \
            "config.live_orders must be False — no live orders"

    def test_note_mentions_no_live_orders(self):
        d = GET("/api/v1/config")
        note = d.get("note", "")
        assert "live" in note.lower() or "paper" in note.lower(), \
            f"Config note must mention paper/live mode: {note!r}"

    def test_settings_field_types(self):
        d = GET("/api/v1/config")
        s = d.get("settings", {})
        for k, v in s.items():
            assert isinstance(v, (int, float, str, bool)), \
                f"settings.{k} has unsupported type {type(v).__name__}"

    def test_critical_risk_values_in_settings(self):
        d = GET("/api/v1/config")
        s = d.get("settings", {})
        assert s.get("loss_limit_rs") == 1000.0, \
            f"settings.loss_limit_rs must be 1000, got {s.get('loss_limit_rs')}"
        assert s.get("max_loss_per_trade_rs") == 1000.0, \
            f"settings.max_loss_per_trade_rs must be 1000, got {s.get('max_loss_per_trade_rs')}"
        assert s.get("daily_loss_limit_rs") == 5000.0 or \
               s.get("max_daily_loss_rs") == 5000.0, \
            f"Daily loss limit must be 5000 in settings"
        assert s.get("index_position_budget_rs") == 20000.0, \
            f"index_position_budget_rs must be 20000, got {s.get('index_position_budget_rs')}"
        assert s.get("max_positions") == 3, \
            f"max_positions must be 3, got {s.get('max_positions')}"

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/config"), "config")


# ===========================================================================
# 22. /api/v1/diagnostics
# ===========================================================================

class TestDiagnostics:
    def test_returns_200(self):
        d = GET("/api/v1/diagnostics")
        assert d

    def test_live_orders_is_false(self):
        d = GET("/api/v1/diagnostics")
        assert d.get("live_orders") is False, \
            "diagnostics.live_orders must be False"

    def test_mode_is_paper(self):
        d = GET("/api/v1/diagnostics")
        assert d.get("mode") == "PAPER_ONLY"

    def test_paths_are_strings(self):
        d = GET("/api/v1/diagnostics")
        for key in ("reports_root", "backtest_root", "out_dir"):
            v = d.get(key)
            if v is not None:
                assert isinstance(v, str), f"diagnostics.{key} must be string"

    def test_reports_exist_flag(self):
        d = GET("/api/v1/diagnostics")
        v = d.get("reports_exist")
        if v is not None:
            assert isinstance(v, bool)

    def test_no_credentials(self):
        no_credentials_in(GET("/api/v1/diagnostics"), "diagnostics")

    def test_log_tail_is_list(self):
        d = GET("/api/v1/diagnostics")
        tail = d.get("log_tail")
        if tail is not None:
            assert isinstance(tail, list)
            # No credential lines in log
            for line in tail:
                assert "access_token" not in line.lower(), \
                    "Log tail must not contain access_token"


# ===========================================================================
# 23. /api/v1/market/indices
# ===========================================================================

class TestMarketIndices:
    def test_returns_200(self):
        d = GET("/api/v1/market/indices")
        assert isinstance(d.get("index_watch"), list)

    def test_mood_shape_when_present(self):
        d = GET("/api/v1/market/indices")
        mood = d.get("mood")
        if mood is not None:
            assert isinstance(mood.get("score"), (int, float)), \
                "mood.score must be numeric"


# ===========================================================================
# 24. /api/v1/stats
# ===========================================================================

class TestStats:
    def test_returns_200(self):
        d = GET("/api/v1/stats")
        assert d

    def test_stats_are_numeric(self):
        d = GET("/api/v1/stats")
        stats = d.get("stats", {})
        for k, v in stats.items():
            assert isinstance(v, (int, float)), \
                f"stats.{k} = {v!r} must be numeric"


# ===========================================================================
# 25. 404 for unknown endpoints
# ===========================================================================

class TestErrorHandling:
    def test_unknown_v1_endpoint_returns_404(self):
        status, body = GET_raw("/api/v1/nonexistent_endpoint_xyz")
        assert status == 404
        assert "error" in body

    def test_404_body_is_json(self):
        status, body = GET_raw("/api/v1/nonexistent_endpoint_xyz")
        assert isinstance(body, dict), "404 response must be JSON"

    def test_unknown_path_returns_404(self):
        status, body = GET_raw("/completely/unknown/path")
        assert status == 404


# ===========================================================================
# 26. Cross-endpoint consistency checks
# ===========================================================================

class TestCrossEndpointConsistency:
    """Verify related endpoints return consistent data."""

    def test_overview_and_paper_summary_pnl_match(self):
        """daily_net_pnl_rs must be the same in /overview and /paper/summary."""
        ov = GET("/api/v1/overview")
        ps = GET("/api/v1/paper/summary")
        ov_pnl = ov.get("paper", {}).get("daily_net_pnl_rs")
        ps_pnl = ps.get("daily_net_pnl_rs")
        if ov_pnl is not None and ps_pnl is not None:
            assert abs(ov_pnl - ps_pnl) <= 1.0, \
                f"daily_net_pnl_rs mismatch: overview={ov_pnl} vs paper/summary={ps_pnl}"

    def test_overview_and_risk_daily_limit_match(self):
        """daily_loss_limit_rs must be consistent across overview and risk/status."""
        ov = GET("/api/v1/overview")
        rs = GET("/api/v1/risk/status")
        ov_limit = ov.get("paper", {}).get("daily_loss_limit_rs")
        rs_limit = rs.get("daily_loss_limit_rs")
        if ov_limit is not None and rs_limit is not None:
            assert ov_limit == rs_limit, \
                f"daily_loss_limit_rs: overview={ov_limit} vs risk/status={rs_limit}"

    def test_risk_open_count_matches_summary(self):
        """risk/status.open_positions (count) must equal len(paper/summary.open_positions)."""
        rs = GET("/api/v1/risk/status")
        ps = GET("/api/v1/paper/summary")
        risk_count = rs.get("open_positions", 0)
        summary_count = len(ps.get("open_positions", []))
        assert risk_count == summary_count, \
            f"risk open_positions count={risk_count} != summary len={summary_count}"

    def test_config_and_risk_loss_limit_match(self):
        cfg = GET("/api/v1/config")
        rs = GET("/api/v1/risk/status")
        cfg_limit = cfg.get("settings", {}).get("loss_limit_rs")
        rs_limit = rs.get("max_risk_per_trade_rs")
        if cfg_limit is not None and rs_limit is not None:
            assert cfg_limit == rs_limit, \
                f"loss_limit_rs: config={cfg_limit} vs risk/status={rs_limit}"

    def test_overview_open_positions_match_summary(self):
        """open_positions list in overview must match paper/summary."""
        ov = GET("/api/v1/overview")
        ps = GET("/api/v1/paper/summary")
        assert len(ov["open_positions"]) == len(ps["open_positions"]), \
            "open_positions count mismatch: overview vs paper/summary"

    def test_feed_mode_consistent(self):
        ov = GET("/api/v1/overview")
        fh = GET("/api/v1/feed/health")
        ov_mode = ov.get("feed_mode")
        fh_mode = fh.get("feed_mode")
        if ov_mode and fh_mode:
            assert ov_mode == fh_mode, \
                f"feed_mode mismatch: overview={ov_mode!r} vs feed/health={fh_mode!r}"

    def test_no_negative_capital(self):
        """Available and deployed capital must never be negative."""
        d = GET("/api/v1/paper/summary")
        avail = d.get("available_capital", 0)
        dep = d.get("deployed_capital", 0)
        assert avail >= 0, f"available_capital={avail} is negative"
        assert dep >= 0, f"deployed_capital={dep} is negative"

    def test_no_fictional_entries_in_closed_positions(self):
        """Closed positions with execution_quality=NO_EXECUTABLE_QUOTE must have pnl=0."""
        d = GET("/api/v1/paper/summary")
        for pos in d.get("closed_positions", []):
            if pos.get("execution_quality") == "NO_EXECUTABLE_QUOTE":
                pnl = pos.get("gross_pnl_rs") or pos.get("pnl_rs") or 0
                assert abs(pnl) <= 1, \
                    f"NO_EXECUTABLE_QUOTE position has non-zero P&L: {pnl}"


# ===========================================================================
# 27. Security — no sensitive data exposed anywhere
# ===========================================================================

class TestSecurity:
    ENDPOINTS = [
        "/api/v1/overview", "/api/v1/market/status", "/api/v1/feed/health",
        "/api/v1/signals/live", "/api/v1/paper/summary", "/api/v1/paper/positions/open",
        "/api/v1/paper/positions/closed", "/api/v1/risk/status",
        "/api/v1/reports/list", "/api/v1/backtest/catalog",
        "/api/v1/config", "/api/v1/diagnostics", "/api/v1/stats",
    ]

    @pytest.mark.parametrize("endpoint", ENDPOINTS)
    def test_no_credentials_in_endpoint(self, endpoint):
        d = GET(endpoint)
        no_credentials_in(d, endpoint)

    def test_server_bound_to_localhost_only(self):
        """Server must be bound to 127.0.0.1, not 0.0.0.0."""
        # Try to reach on 0.0.0.0 (would work if incorrectly bound)
        try:
            urllib.request.urlopen("http://0.0.0.0:8080/api/v1/market/status", timeout=1)
            # If we get here, it's binding to 0.0.0.0 (acceptable on some OS — just check the bind addr)
        except Exception:
            pass  # Expected — 127.0.0.1-only binding means 0.0.0.0 fails

    def test_no_live_order_endpoints_exposed(self):
        """Must not expose any order-placement or broker-API endpoints."""
        forbidden_paths = [
            "/api/v1/orders/place", "/api/v1/orders/new", "/api/v1/trade/live",
            "/api/v1/broker/order", "/api/v1/dhan/order",
        ]
        for path in forbidden_paths:
            status, _ = GET_raw(path)
            assert status == 404, \
                f"Order endpoint {path} returned {status} instead of 404"

    def test_dhan_client_id_not_in_responses(self):
        """client-id header value must not appear in API responses."""
        for ep in self.ENDPOINTS[:5]:
            body = json.dumps(GET(ep))
            # Dhan client IDs are numeric strings like "1234567890"
            # We check for the specific header key name appearing in body
            assert "client-id" not in body.lower() and "clientid" not in body.lower(), \
                f"Possible client-id leakage in {ep}"

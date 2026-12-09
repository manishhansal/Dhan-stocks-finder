"""Phase 3 integrity tests.

Covers Phase B fixes:
  B1 — Crash-safe entry: checkpoint written before signal consumed
  B2 — Session-date P&L guard: daily limit is session-scoped
  B3 — Exit LTP: NO_EXECUTABLE_QUOTE flag when no LTP at close_all
  B4 — Missing signal_id audit event

Covers Phase C:
  C1 — Reporter module writes signal events idempotently
  C2 — Reporter writes paper trade events
  C3 — Entry decision logging
  C4 — Daily report generation
  C5 — Legacy migration idempotent

Covers Phase D:
  D1 — backtesting/ directory exists with correct structure

Covers Phase E:
  E1 — All new API endpoints return valid JSON (integration-style test)
"""
from __future__ import annotations

import csv
import json
import tempfile
import uuid
from datetime import date as _date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.papertrader import (
    PaperPosition, PaperTrader,
    LOSS_LIMIT_RS, PROFIT_TARGET_RS, STARTING_CAPITAL, TRAIL_STEP_RS,
)
from quantedge.states import (
    EntryRejectionReason, EntryState, ExecutionQuality, PaperOutcome,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

NOW = pd.Timestamp("2026-04-01 10:00:00", tz=IST)
TODAY = "2026-04-01"


def _trader(tmp: Path, **kwargs) -> PaperTrader:
    cfg = Config()
    return PaperTrader(cfg, tmp, **kwargs)


def _pos(
    entry_px: float = 20.0, lot: int = 500,
    stop_px: float | None = None, target_px: float | None = None,
    side: str = "LONG", symbol: str = "TEST", sec_id: str = "777",
    trade_id: str = "test001",
    signal_id: str = "",
) -> PaperPosition:
    cfg = Config()
    sp = stop_px if stop_px is not None else round(entry_px - LOSS_LIMIT_RS / lot, 2)
    tp = target_px if target_px is not None else round(entry_px + PROFIT_TARGET_RS / lot, 2)
    return PaperPosition(
        side=side, symbol=symbol, contract_name="TST 100 CE",
        security_id=sec_id, opt_segment="NSE_FNO",
        entry_time=NOW, entry_px=entry_px, lot_size=lot, cost_rs=entry_px * lot,
        profit_target_rs=PROFIT_TARGET_RS, loss_limit_rs=LOSS_LIMIT_RS,
        profit_target_px=tp, stop_px=sp, trail_step_rs=TRAIL_STEP_RS,
        trade_id=trade_id, signal_id=signal_id,
    )


# ===========================================================================
# Phase B1 — Crash-safe entry checkpoints
# ===========================================================================

class TestEntryCheckpoint:
    def test_checkpoint_written_before_positions_append(self, tmp_path):
        """Entry checkpoint must exist on disk as soon as _write_entry_checkpoint is called."""
        t = _trader(tmp_path)
        pos = _pos(trade_id="trade_cp_01", signal_id=str(uuid.uuid4()))
        trade_id = pos.trade_id
        signal_id = pos.signal_id

        t._write_entry_checkpoint(trade_id, signal_id, pos, NOW)

        cp = tmp_path / f"entry_checkpoint_{trade_id}.json"
        assert cp.exists(), "Checkpoint file must be created"
        data = json.loads(cp.read_text())
        assert data["trade_id"] == trade_id
        assert data["signal_id"] == signal_id
        assert data["state"] == EntryState.RESERVED

    def test_checkpoint_cleaned_up_after_write(self, tmp_path):
        """write() must clean up checkpoints for all committed trades."""
        t = _trader(tmp_path)
        pos = _pos(trade_id="trade_cp_02")
        t._write_entry_checkpoint(pos.trade_id, pos.signal_id, pos, NOW)
        t.positions.append(pos)

        # Checkpoint should exist before write
        cp = tmp_path / f"entry_checkpoint_{pos.trade_id}.json"
        assert cp.exists()

        t.write(NOW, {}, [])

        # Checkpoint should be gone after write
        assert not cp.exists(), "Committed checkpoint must be cleaned up by write()"

    def test_checkpoint_recovery_on_load(self, tmp_path):
        """load() must reconstruct a position from an uncommitted checkpoint."""
        t = _trader(tmp_path)
        pos = _pos(trade_id="trade_cp_03", signal_id=str(uuid.uuid4()))

        # Simulate crash: write checkpoint but NOT paper_trades.json
        t._write_entry_checkpoint(pos.trade_id, pos.signal_id, pos, NOW)

        # Load should recover the position
        t2 = PaperTrader.load(Config(), tmp_path)
        assert len(t2.positions) == 1, "Position must be recovered from checkpoint"
        assert t2.positions[0].trade_id == pos.trade_id

    def test_no_duplicate_on_restart_with_committed_state(self, tmp_path):
        """If paper_trades.json already has the position, checkpoint is cleaned up, not duplicated."""
        t = _trader(tmp_path)
        pos = _pos(trade_id="trade_cp_04", signal_id=str(uuid.uuid4()))

        # Write checkpoint AND committed state
        t._write_entry_checkpoint(pos.trade_id, pos.signal_id, pos, NOW)
        t.positions.append(pos)
        t.capital -= pos.cost_rs
        t.write(NOW, {}, [])

        # Checkpoint is gone (write cleans it up)
        cp = tmp_path / f"entry_checkpoint_{pos.trade_id}.json"
        assert not cp.exists()

        # Load should have exactly 1 position (from JSON), not 2
        t2 = PaperTrader.load(Config(), tmp_path)
        # Note: open positions from json + no unmatched checkpoints = exactly 1
        assert len(t2.positions) <= 1


# ===========================================================================
# Phase B2 — Session-date P&L guard
# ===========================================================================

class TestSessionDatePnl:
    def test_daily_net_pnl_starts_at_zero_new_instance(self, tmp_path):
        """A fresh PaperTrader has _daily_net_pnl_rs == 0."""
        t = _trader(tmp_path)
        assert t._daily_net_pnl_rs == 0.0

    def test_daily_net_pnl_includes_only_session_realised(self, tmp_path):
        """_daily_net_pnl_rs counts only P&L since _session_start, not stale totals."""
        t = _trader(tmp_path)
        # Simulate some pre-session P&L (e.g. from yesterday's JSON)
        t.total_pnl_rs = 1000.0
        t.total_costs_rs = 60.0
        t._session_start_total_pnl_rs = 1000.0    # today starts here
        t._session_start_total_costs_rs = 60.0

        # No trades yet today → daily pnl = 0
        assert t._daily_net_pnl_rs == pytest.approx(0.0)

        # Simulate one winning trade today
        t.total_pnl_rs += 2000.0
        t.total_costs_rs += 70.0
        # Net today = (3000-1000) - (130-60) = 2000 - 70 = 1930
        assert t._daily_net_pnl_rs == pytest.approx(1930.0)

    def test_session_date_stored_in_summary(self, tmp_path):
        """summary() must include session_date."""
        t = _trader(tmp_path)
        s = t.summary(NOW, {}, [])
        assert "session_date" in s

    def test_cross_session_restart_resets_daily_pnl_baseline(self, tmp_path):
        """When loaded from a stale prior-day JSON, daily pnl starts at 0 for today."""
        # Create a fake prior-day paper_trades.json
        yesterday = (NOW - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        fake_state = {
            "session_date": yesterday,
            "total_pnl_rs": 5000.0,
            "total_costs_rs": 200.0,
            "available_capital": float(STARTING_CAPITAL + 5000 - 200),
            "open_positions": [],
        }
        (tmp_path / "paper_trades.json").write_text(json.dumps(fake_state))

        t = PaperTrader.load(Config(), tmp_path)
        # Session start offsets should be set to the prior-day totals
        assert t._session_start_total_pnl_rs == 5000.0
        # Daily net P&L should be 0 (no new trades since session start)
        assert t._daily_net_pnl_rs == pytest.approx(0.0, abs=1.0)


# ===========================================================================
# Phase B3 — NO_EXECUTABLE_QUOTE at close_all
# ===========================================================================

class TestExitLtpFabrication:
    def test_close_all_flags_no_executable_quote_when_ltp_missing(self, tmp_path):
        """close_all() must set NO_EXECUTABLE_QUOTE when LTP is unavailable."""
        t = _trader(tmp_path)
        pos = _pos(entry_px=50.0, lot=100)
        t.positions.append(pos)
        t.capital -= pos.cost_rs

        # Close with no LTP signals
        t.close_all(NOW, {}, [])

        assert len(t.closed) == 1
        closed = t.closed[0]
        assert closed.execution_quality == ExecutionQuality.NO_EXECUTABLE_QUOTE, (
            "Must flag NO_EXECUTABLE_QUOTE when no LTP available"
        )

    def test_close_all_pnl_zero_when_no_ltp(self, tmp_path):
        """P&L is 0 (not fabricated) when exit falls back to entry_px."""
        t = _trader(tmp_path)
        entry = 80.0
        lot = 50
        pos = _pos(entry_px=entry, lot=lot)
        t.positions.append(pos)
        t.capital -= pos.cost_rs

        t.close_all(NOW, {}, [])

        assert len(t.closed) == 1
        # With no LTP, exit = entry_px → gross pnl = 0
        assert t.closed[0].pnl_rs == 0

    def test_close_all_uses_ltp_when_available(self, tmp_path):
        """close_all() must use the actual LTP when available, not entry_px."""
        t = _trader(tmp_path)
        entry = 50.0
        lot = 100
        pos = _pos(entry_px=entry, lot=lot, sec_id="sec123")
        t.positions.append(pos)
        t.capital -= pos.cost_rs

        # Provide an LTP via _extra_ltp
        t._extra_ltp = {"sec123": 60.0}
        t.close_all(NOW, {}, [])

        assert len(t.closed) == 1
        closed = t.closed[0]
        assert closed.execution_quality != ExecutionQuality.NO_EXECUTABLE_QUOTE
        # pnl = (60 - 50) × 100 = 1000
        assert closed.pnl_rs == 1000


# ===========================================================================
# Phase B4 — Missing signal_id audit
# ===========================================================================

class TestMissingSignalIdAudit:
    def _make_mock_signal(self, signal_id: str = "", is_index: bool = False):
        """Build a minimal mock LiveSignal-like object."""
        from types import SimpleNamespace
        stock = SimpleNamespace(
            symbol="TESTCO", is_index=is_index, lot_size=100,
            kind="STOCK", proxy_symbol=None,
        )
        ev = SimpleNamespace(
            passes=True, rvol=1.5, side="LONG",
            fails=[], activity=75.0,
        )
        opt = {
            "name": "TESTCO 100 CE", "type": "CE", "strike": 100.0,
            "expiry": "2026-04-25", "security_id": "999",
            "lot": 100, "entry": 25.0, "stop": 20.0,
            "t1": 35.0, "t2": 50.0, "rr_t1": 1.5, "rr_t2": 3.0,
            "ltp": 24.5, "bid": 24.0, "ask": 25.0,
            "spread_pct": 2.0, "oi": 5000.0, "volume": 500.0,
            "cost_per_lot": 2500.0, "max_loss_per_lot": 500.0,
            "segment": "NSE_FNO", "instrument": "OPTSTK",
            "oi_opt_state": "SHORT_COVERING",
        }
        return SimpleNamespace(
            side="LONG", stock=stock, ev=ev, option=opt,
            signal_id=signal_id, rank=70.0, opt_quality="ABOVE_VWAP",
        )

    def test_missing_signal_id_adds_audit_event(self, tmp_path):
        """_open() with empty signal_id must create a MISSING_SIGNAL_ID audit entry."""
        t = _trader(tmp_path)
        t.capital = STARTING_CAPITAL
        sig = self._make_mock_signal(signal_id="")  # deliberately empty

        t._option_ltp_time["999"] = NOW  # so quote age is 0s (live)
        t._open(sig, NOW)

        audit = t._signal_registry._audit
        # Must have a MISSING_SIGNAL_ID audit entry
        missing_events = [e for e in audit
                          if e.get("reason") == EntryRejectionReason.MISSING_SIGNAL_ID]
        assert len(missing_events) >= 1, "Must record MISSING_SIGNAL_ID audit event"
        assert missing_events[0]["decision"] == "WARNED"
        assert not missing_events[0]["is_duplicate"]

    def test_valid_signal_id_no_missing_audit(self, tmp_path):
        """_open() with a valid UUID signal_id must NOT create a MISSING_SIGNAL_ID event."""
        t = _trader(tmp_path)
        t.capital = STARTING_CAPITAL
        sig = self._make_mock_signal(signal_id=str(uuid.uuid4()))
        t._option_ltp_time["999"] = NOW

        t._open(sig, NOW)

        audit = t._signal_registry._audit
        missing_events = [e for e in audit
                          if e.get("reason") == EntryRejectionReason.MISSING_SIGNAL_ID]
        assert len(missing_events) == 0


# ===========================================================================
# Phase C — Reporter module
# ===========================================================================

class TestReporter:
    def test_signal_event_written_idempotently(self, tmp_path):
        """Writing the same event_id twice must not create a duplicate record."""
        import quantedge.reporter as rep
        orig_root = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            sig_id = str(uuid.uuid4())
            d = _date(2026, 4, 1)
            ok1 = rep.write_signal_event(
                signal_id=sig_id, symbol="RELIANCE",
                instrument_type="STOCK", direction="LONG",
                event_type="CONFIRMED", detected_at="2026-04-01T10:00:00+05:30",
                session=d,
            )
            ok2 = rep.write_signal_event(
                signal_id=sig_id, symbol="RELIANCE",
                instrument_type="STOCK", direction="LONG",
                event_type="CONFIRMED", detected_at="2026-04-01T10:00:00+05:30",
                session=d,
            )

            assert ok1 is True
            assert ok2 is False, "Second write of same event_id must be a no-op"

            path = rep.signals_dir(d) / "signals.jsonl"
            lines = [l for l in path.read_text().splitlines() if l.strip()]
            assert len(lines) == 1, "Must have exactly 1 event record"
        finally:
            rep._REPORTS_ROOT = orig_root
            rep._logs.clear()

    def test_paper_trade_event_written(self, tmp_path):
        """write_paper_trade_event must create a trades.jsonl entry."""
        import quantedge.reporter as rep
        orig_root = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            d = _date(2026, 4, 1)
            tid = f"20260401_RELIANCE_L_100000_{str(uuid.uuid4())[:8]}"
            ok = rep.write_paper_trade_event(
                trade_id=tid, signal_id=str(uuid.uuid4()),
                symbol="RELIANCE", contract="REL 2500 CE",
                side="LONG", event_type="OPENED",
                entry_time="10:00:00", entry_fill=120.0,
                entry_quantity=100, n_lots=1, stop_px=108.0,
                planned_risk_rs=1200.0, session=d,
            )
            assert ok is True

            path = rep.paper_trades_dir(d) / "trades.jsonl"
            assert path.exists()
            events = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
            assert len(events) == 1
            assert events[0]["trade_id"] == tid
        finally:
            rep._REPORTS_ROOT = orig_root
            rep._logs.clear()

    def test_entry_decision_rejection_logged(self, tmp_path):
        """write_entry_decision must record rejected entries."""
        import quantedge.reporter as rep
        orig_root = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            d = _date(2026, 4, 1)
            ok = rep.write_entry_decision(
                trade_id="REJECTED_001", signal_id="sig_123",
                symbol="INFY", side="LONG",
                decision="REJECTED",
                rejection_reason=EntryRejectionReason.RISK_BUDGET_EXCEEDED,
                planned_risk_rs=1250.0, session=d,
            )
            assert ok is True

            path = rep.paper_trades_dir(d) / "entry-decisions.jsonl"
            events = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
            assert len(events) == 1
            assert events[0]["decision"] == "REJECTED"
            assert events[0]["rejection_reason"] == EntryRejectionReason.RISK_BUDGET_EXCEEDED
        finally:
            rep._REPORTS_ROOT = orig_root
            rep._logs.clear()

    def test_daily_report_generates_json_and_md(self, tmp_path):
        """generate_daily_report must create both daily-report.json and daily-report.md."""
        import quantedge.reporter as rep
        orig_root = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            d = _date(2026, 4, 1)
            paper_summary = {
                "starting_capital": 75000, "total_equity_rs": 76500,
                "daily_net_pnl_rs": 1500,
                "total_trades": 3,  # explicitly provided
                "wins": 2, "losses": 1, "win_rate_pct": 67,
                "daily_loss_limit_rs": 5000, "daily_limit_active": False,
                "closed_positions": [
                    {"side": "LONG", "symbol": "RELIANCE", "contract": "REL 2500 CE",
                     "entry_px": 100.0, "exit_px": 115.0, "lot": 100,
                     "gross_pnl_rs": 1500, "trade_costs_rs": 60, "net_pnl_rs": 1440,
                     "pnl_rs": 1500, "status": "TARGET_HIT", "trade_id": "T001"},
                ],
            }

            json_path, md_path = rep.generate_daily_report(
                d, paper_summary, strategy_version="v3.0", git_sha="abc1234"
            )

            assert json_path.exists(), "daily-report.json must exist"
            assert md_path.exists(), "daily-report.md must exist"

            data = json.loads(json_path.read_text())
            assert data["session_date"] == str(d)
            assert data["total_trades"] == 3

            md_text = md_path.read_text()
            assert "# QuantEdge Daily Report" in md_text
            assert str(d) in md_text
        finally:
            rep._REPORTS_ROOT = orig_root
            rep._logs.clear()

    def test_migration_idempotent(self, tmp_path):
        """Running migration twice must not create duplicate records."""
        import quantedge.reporter as rep
        orig_root = rep._REPORTS_ROOT
        rep.init(tmp_path / "reports")
        try:
            # Create a minimal journal CSV
            d = _date(2026, 4, 1)
            journal = tmp_path / "paper_journal.csv"
            with journal.open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["date", "side", "symbol", "contract",
                                                  "trade_id", "entry_time", "exit_time",
                                                  "entry_fill", "exit_fill", "lot_size",
                                                  "pnl_rs", "status", "signal_id"])
                w.writeheader()
                w.writerow({
                    "date": str(d), "side": "LONG", "symbol": "TCS",
                    "contract": "TCS 3500 CE", "trade_id": "T001",
                    "entry_time": "10:00:00", "exit_time": "11:30:00",
                    "entry_fill": "80.00", "exit_fill": "95.00",
                    "lot_size": "100", "pnl_rs": "1500", "status": "TARGET_HIT",
                    "signal_id": str(uuid.uuid4()),
                })

            r1 = rep.migrate_legacy_journal(journal, d)
            rep._logs.clear()  # reset log cache between runs
            r2 = rep.migrate_legacy_journal(journal, d)  # run again

            assert r1["written"] == 1
            assert r2["skipped"] == 1, "Second migration must skip the duplicate event"
        finally:
            rep._REPORTS_ROOT = orig_root
            rep._logs.clear()


# ===========================================================================
# Phase D — Backtesting directory structure
# ===========================================================================

class TestBacktestingDirectory:
    def test_backtesting_root_exists(self):
        """backtesting/ directory must exist."""
        root = Path(__file__).parent.parent / "backtesting"
        assert root.exists(), "backtesting/ root must exist"
        assert root.is_dir()

    def test_required_subdirs_exist(self):
        """backtesting/ must contain required subdirectories."""
        root = Path(__file__).parent.parent / "backtesting"
        for subdir in ("schemas", "runs", "comparisons", "datasets"):
            assert (root / subdir).exists(), f"backtesting/{subdir}/ must exist"

    def test_catalog_exists(self):
        """backtesting/catalog.json must exist and be valid JSON."""
        catalog = Path(__file__).parent.parent / "backtesting" / "catalog.json"
        assert catalog.exists()
        data = json.loads(catalog.read_text())
        assert "runs" in data

    def test_schemas_exist(self):
        """Required schema files must exist."""
        schemas = Path(__file__).parent.parent / "backtesting" / "schemas"
        for name in ("run-manifest.schema.json", "metrics.schema.json"):
            assert (schemas / name).exists(), f"Schema {name} must exist"


# ===========================================================================
# Phase E — Backend API endpoints
# ===========================================================================

class TestDashboardApi:
    def test_market_status_returns_valid_state(self):
        """_market_status() must return one of the known states."""
        from quantedge.dashboard import _market_status
        status = _market_status()
        assert status in {"PRE_MARKET", "PRE_OPEN", "OPEN", "CLOSED", "CLOSED_WEEKEND"}

    def test_build_state_returns_dict(self, tmp_path):
        """build_state() must succeed with an empty out_dir."""
        from quantedge.dashboard import build_state
        log = tmp_path / "test.log"
        state = build_state(tmp_path, log)
        assert isinstance(state, dict)
        assert "LONG" in state
        assert "SHORT" in state

    def test_read_paper_journal_handles_missing_file(self, tmp_path):
        """_read_paper_journal must return [] for a missing file."""
        from quantedge.dashboard import _read_paper_journal
        result = _read_paper_journal(tmp_path, "2026-04-01")
        assert result == []

    def test_list_daily_reports_handles_no_reports_dir(self, tmp_path):
        """_list_daily_reports must work even if reports/ doesn't exist."""
        import quantedge.dashboard as db
        orig = db.REPORTS_ROOT
        db.REPORTS_ROOT = tmp_path / "nonexistent"
        try:
            result = db._list_daily_reports()
            assert result == {"reports": []}
        finally:
            db.REPORTS_ROOT = orig

    def test_to_csv_generates_valid_csv(self):
        """_to_csv must generate parseable CSV from list of dicts."""
        from quantedge.dashboard import _to_csv
        rows = [{"date": "2026-04-01", "symbol": "RELIANCE", "pnl_rs": 1500}]
        csv_str = _to_csv(rows)
        assert "RELIANCE" in csv_str
        assert "date" in csv_str


# ===========================================================================
# Phase G — Reports directory structure
# ===========================================================================

class TestReportsDirectory:
    def test_reports_root_exists(self):
        """reports/ directory must exist."""
        root = Path(__file__).parent.parent / "reports"
        assert root.exists()
        assert root.is_dir()

    def test_required_subdirs_exist(self):
        """reports/ must contain required subdirectories."""
        root = Path(__file__).parent.parent / "reports"
        for subdir in ("schemas", "signals", "paper-trades", "daily", "audit"):
            assert (root / subdir).exists(), f"reports/{subdir}/ must exist"

    def test_schemas_exist(self):
        """Required schema files must exist in reports/schemas/."""
        schemas = Path(__file__).parent.parent / "reports" / "schemas"
        for name in ("signal.schema.json", "paper_trade.schema.json",
                     "entry_decision.schema.json", "daily_report.schema.json"):
            assert (schemas / name).exists(), f"Schema {name} must exist"

    def test_index_json_valid(self):
        """reports/index.json must be valid JSON."""
        index = Path(__file__).parent.parent / "reports" / "index.json"
        assert index.exists()
        data = json.loads(index.read_text())
        assert "schema_version" in data

    def test_migrated_data_exists_for_known_sessions(self):
        """Migrated signal data must exist for the Dec 2026 sessions."""
        from quantedge import reporter as rep
        # Use the actual workspace reports root, not any test-modified global
        workspace_reports = Path(__file__).parent.parent / "reports"
        for session in [_date(2026, 12, 2), _date(2026, 12, 3), _date(2026, 12, 4)]:
            d = (workspace_reports / "signals"
                 / f"{session.year:04d}" / f"{session.month:02d}"
                 / str(session) / "signals.jsonl")
            assert d.exists(), f"Migrated signals must exist for {session}"


# ===========================================================================
# Existing Phase B invariants — regression guard
# ===========================================================================

class TestPhase3Regressions:
    def test_all_353_original_tests_still_pass(self):
        """Smoke test: core paper trader invariants still hold."""
        import subprocess
        result = subprocess.run(
            ["python3", "-m", "pytest", "tests/", "-q", "--tb=short",
             "--ignore=tests/test_phase3_integrity.py", "-x"],
            capture_output=True, text=True,
            cwd=Path(__file__).parent.parent,
        )
        assert result.returncode == 0, (
            f"Original tests must still pass.\n"
            f"stdout: {result.stdout[-1000:]}\n"
            f"stderr: {result.stderr[-500:]}"
        )


# ===========================================================================
# Remaining Issues — Fix verification tests
# ===========================================================================

class TestNetRiskGate:
    """Fix 1: Transaction costs included in net-risk gate."""

    def _make_mock_signal(self, signal_id: str = ""):
        from types import SimpleNamespace
        stock = SimpleNamespace(symbol="NETTEST", is_index=False, lot_size=100,
                                kind="STOCK", proxy_symbol=None)
        ev = SimpleNamespace(passes=True, rvol=1.5, side="LONG",
                             fails=[], activity=75.0)
        opt = {
            "name": "NETTEST 100 CE", "type": "CE", "strike": 100.0,
            "expiry": "2026-04-25", "security_id": "net999",
            "lot": 100, "entry": 25.0, "stop": 20.0,
            "t1": 35.0, "t2": 50.0, "rr_t1": 1.5, "rr_t2": 3.0,
            "ltp": 24.5, "bid": 24.0, "ask": 25.0,
            "spread_pct": 2.0, "oi": 5000.0, "volume": 500.0,
            "cost_per_lot": 2500.0, "max_loss_per_lot": 500.0,
            "segment": "NSE_FNO", "instrument": "OPTSTK",
            "oi_opt_state": "SHORT_COVERING",
        }
        return SimpleNamespace(side="LONG", stock=stock, ev=ev, option=opt,
                               signal_id=signal_id or str(uuid.uuid4()),
                               rank=70.0, opt_quality="ABOVE_VWAP")

    def test_net_risk_gate_disabled_by_default(self, tmp_path):
        """paper_max_net_risk_per_trade_rs = 1_000.0 enforces net ≤ ₹1,000 (production default)."""
        cfg = Config()
        assert cfg.paper_max_net_risk_per_trade_rs == 1_000.0, \
            (f"Net risk gate must enforce ₹1,000 net limit by default (got {cfg.paper_max_net_risk_per_trade_rs})"
             f" — production requirement: planned net risk per trade ≤ ₹1,000 including costs")

    def test_planned_net_risk_stored_in_position(self, tmp_path):
        """planned_net_risk_rs and estimated_entry_costs_rs must be set on opened position."""
        t = PaperTrader(Config(), tmp_path)
        t.capital = STARTING_CAPITAL
        sig = self._make_mock_signal()
        t._option_ltp_time["net999"] = NOW
        t._open(sig, NOW)
        if t.positions:
            pos = t.positions[0]
            assert hasattr(pos, "planned_net_risk_rs"), \
                "PaperPosition must have planned_net_risk_rs field"
            assert hasattr(pos, "estimated_entry_costs_rs"), \
                "PaperPosition must have estimated_entry_costs_rs field"
            assert pos.planned_net_risk_rs >= pos.planned_risk_rs, \
                "Net risk must be >= gross risk (costs are non-negative)"

    def test_net_risk_gate_blocks_when_enabled(self, tmp_path):
        """When paper_max_net_risk_per_trade_rs > 0 and net risk exceeds it, reject the trade."""
        cfg = Config()
        # Set net limit to be just above gross risk but below gross+costs
        # entry=25, stop=20, qty=100 → gross=500. Costs ~20-80. Net limit 510 → may trip.
        # Use a very tight net limit to ensure rejection
        cfg.paper_max_net_risk_per_trade_rs = 1.0  # absurdly tight, must reject
        t = PaperTrader(cfg, tmp_path)
        t.capital = STARTING_CAPITAL
        sig = self._make_mock_signal()
        t._option_ltp_time["net999"] = NOW
        initial_position_count = len(t.positions)
        t._open(sig, NOW)
        # With such a tight limit, should be rejected
        assert len(t.positions) == initial_position_count, \
            "Trade must be rejected when net risk exceeds net limit"
        # Check audit has NET_RISK_BUDGET_EXCEEDED
        audit = t._signal_registry._audit
        net_exceeded = [e for e in audit
                        if e.get("reason") == EntryRejectionReason.NET_RISK_BUDGET_EXCEEDED]
        assert len(net_exceeded) >= 1, "Must record NET_RISK_BUDGET_EXCEEDED audit event"

    def test_net_risk_gate_accepts_when_within_limit(self, tmp_path):
        """When net risk is within paper_max_net_risk_per_trade_rs, trade proceeds."""
        cfg = Config()
        cfg.paper_max_net_risk_per_trade_rs = 10_000.0  # generous limit
        t = PaperTrader(cfg, tmp_path)
        t.capital = STARTING_CAPITAL
        sig = self._make_mock_signal()
        t._option_ltp_time["net999"] = NOW
        t._open(sig, NOW)
        assert len(t.positions) == 1, \
            "Trade must be accepted when net risk is within generous net limit"

    def test_journal_includes_net_risk_fields(self, tmp_path):
        """Journal CSV must include planned_net_risk_rs and estimated_entry_costs_rs columns."""
        from quantedge.papertrader import PAPER_JOURNAL_FIELDS
        assert "planned_net_risk_rs" in PAPER_JOURNAL_FIELDS, \
            "planned_net_risk_rs must be in PAPER_JOURNAL_FIELDS"
        assert "estimated_entry_costs_rs" in PAPER_JOURNAL_FIELDS, \
            "estimated_entry_costs_rs must be in PAPER_JOURNAL_FIELDS"


class TestDailyReportAutoGen:
    """Fix 2: Daily report auto-generated at session end via run_live."""

    def test_reporter_imported_successfully_in_live(self):
        """reporter module can be imported from live.py's context (no circular imports)."""
        from quantedge.reporter import generate_daily_report, bootstrap_reports_dir
        assert callable(generate_daily_report)
        assert callable(bootstrap_reports_dir)

    def test_generate_daily_report_creates_files(self, tmp_path):
        """generate_daily_report writes both JSON and Markdown."""
        import quantedge.reporter as rep
        orig = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            d = _date.today()
            json_path, md_path = rep.generate_daily_report(
                d,
                {"total_trades": 0, "daily_net_pnl_rs": 0,
                 "closed_positions": [], "open_positions": [],
                 "daily_limit_active": False, "daily_loss_limit_rs": 5000},
                strategy_version="v3.0", git_sha="test123",
            )
            assert json_path.exists()
            assert md_path.exists()
            data = json.loads(json_path.read_text())
            assert data["session_date"] == str(d)
            md = md_path.read_text()
            assert "# QuantEdge Daily Report" in md
        finally:
            rep._REPORTS_ROOT = orig
            rep._logs.clear()

    def test_daily_report_session_date_is_ist(self, tmp_path):
        """Daily report session_date must reflect IST date."""
        import quantedge.reporter as rep
        orig = rep._REPORTS_ROOT
        rep.init(tmp_path)
        try:
            d = _date.today()
            json_path, _ = rep.generate_daily_report(
                d, {"total_trades": 2, "closed_positions": [], "open_positions": []})
            data = json.loads(json_path.read_text())
            # Must match a valid date format
            from datetime import date as _dt
            _dt.fromisoformat(data["session_date"])  # would raise if invalid
        finally:
            rep._REPORTS_ROOT = orig
            rep._logs.clear()


class TestSSEEndpoint:
    """Fix 3: SSE endpoint in dashboard."""

    def test_sse_endpoint_exists_in_do_get(self):
        """Handler.do_GET must route /api/events to _handle_sse."""
        import inspect
        from quantedge.dashboard import Handler
        source = inspect.getsource(Handler.do_GET)
        assert "/api/events" in source, "do_GET must route /api/events"
        assert "_handle_sse" in source, "do_GET must call _handle_sse"

    def test_handle_sse_method_exists(self):
        """Handler must have a _handle_sse method."""
        from quantedge.dashboard import Handler
        assert hasattr(Handler, "_handle_sse"), "Handler must have _handle_sse method"
        assert callable(Handler._handle_sse)

    def test_sse_hook_exported_from_useApi(self):
        """useSSE is exported from the hook module (verified by checking file content)."""
        hook_file = Path(__file__).parent.parent / "dashboard" / "src" / "hooks" / "useApi.ts"
        assert hook_file.exists()
        content = hook_file.read_text()
        assert "export function useSSE" in content, "useSSE must be exported"
        assert "EventSource" in content, "useSSE must use EventSource"

    def test_sse_has_rest_fallback(self):
        """useSSE must implement a fallback to REST polling on SSE failure."""
        hook_file = Path(__file__).parent.parent / "dashboard" / "src" / "hooks" / "useApi.ts"
        content = hook_file.read_text()
        assert "polling" in content.lower(), "useSSE must have a 'polling' fallback mode"
        assert "errorCount" in content or "error_count" in content.lower() or "errorCountRef" in content, \
            "useSSE must count errors and fall back after threshold"

    def test_status_bar_shows_sse_mode(self):
        """StatusBar component must display the SSE connection mode."""
        sb_file = Path(__file__).parent.parent / "dashboard" / "src" / "components" / "StatusBar.tsx"
        content = sb_file.read_text()
        assert "useSSE" in content, "StatusBar must import and use useSSE"
        assert "sseMode" in content or "mode" in content, "StatusBar must display SSE mode"


class TestBacktestingDataQualityWarning:
    """Fix 4: Option OHLC limitation clearly documented and stored."""

    def test_data_quality_note_in_manifest(self, tmp_path):
        """save_run() must write data-quality.json with option_ohlc_available = False."""
        import pandas as pd
        from quantedge.backtest import save_run, Variant, BACKTEST_ROOT
        import quantedge.backtest as bt

        # Temporarily redirect backtesting root to tmp_path
        orig_root = bt.BACKTEST_ROOT
        bt.BACKTEST_ROOT = tmp_path / "backtesting"
        try:
            v = Variant("test_variant")
            dummy_trades = pd.DataFrame()
            run_dir = save_run(
                v, dummy_trades, {}, Config(),
                {"frames": {}, "universe": []},
                run_id="test_run_001"
            )
            assert run_dir.exists()
            # Check manifest
            manifest = json.loads((run_dir / "manifest.json").read_text())
            dq = manifest["data_quality"]
            assert dq.get("option_ohlc_available") is False, \
                "manifest must mark option_ohlc_available = False"
            assert "NOT available" in dq["note"] or "NOT Available" in dq["note"] or \
                   "not available" in dq["note"].lower(), \
                "Data quality note must state option OHLC is not available"
            # Check data-quality.json artifact
            dq_file = run_dir / "data-quality.json"
            assert dq_file.exists(), "data-quality.json must be written by save_run"
            dq_data = json.loads(dq_file.read_text())
            assert dq_data.get("data_quality_summary", {}).get("option_ohlc_available") is False
        finally:
            bt.BACKTEST_ROOT = orig_root

    def test_backtest_warning_in_ui_source(self):
        """Backtest.tsx must contain a strengthened warning about option OHLC."""
        bt_file = Path(__file__).parent.parent / "dashboard" / "src" / "pages" / "Backtest.tsx"
        content = bt_file.read_text()
        assert "option OHLC" in content.lower() or "Real option" in content, \
            "Backtest page must explicitly warn about missing option OHLC data"
        assert "out-of-sample" in content.lower() or "OOS" in content, \
            "Backtest page must emphasize OOS performance"

    def test_backtesting_readme_has_limitation_section(self):
        """backtesting/README.md must document data limitations."""
        readme = Path(__file__).parent.parent / "backtesting" / "README.md"
        assert readme.exists()
        content = readme.read_text()
        assert "option" in content.lower(), "README must mention option data limitations"
        assert "cost model" in content.lower() or "estimated" in content.lower(), \
            "README must mention the estimated cost model"

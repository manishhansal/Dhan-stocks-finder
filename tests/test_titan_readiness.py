"""Permanent regression tests for the TITAN readiness requirements.

Migrated from TITAN_Readiness_43639126/test_titan_readiness.py (commit 43639126).
Run from the repository root:  python -m pytest tests/test_titan_readiness.py

The 15 original checks (12 failures + 3 passing controls) are reproduced
here verbatim.  Two end-to-end controls are appended:
  test_sufficient_coverage_completes_successfully – positive: valid inputs finish rc==0
  test_decoy_csv_in_backtesting_dir_is_not_read   – decoy CSV is never loaded

Uses synthetic fills and a tiny local cache only.  No live API calls.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import requests
from quantedge import scanner
from quantedge.account_simulator import AccountBook

DAY = date(2026, 4, 8)
CAPITAL = 50_000.0


def book():
    ledger = AccountBook(capital=CAPITAL)
    ledger.daily_open(DAY)
    return ledger


def enter(ledger, i, *, when="09:35", result=-10.0, risk=1.0):
    return ledger.try_enter(dict(rule="T0", symbol="S" + str(i), isin="ID" + str(i),
        date=str(DAY), side=1, entry_price=100., entry=when, exit="11:50",
        unit_r=risk, gross_bp=result, reason="time"))


def qty(fill):
    return fill.quantity if fill else 0


# ── Capital and position guards (§1) ─────────────────────────────────────────

def test_cash_stays_reserved_until_exit():
    ledger = book()
    sizes = [qty(enter(ledger, i)) for i in range(4)]
    assert sizes[0] > 0
    assert sum(sizes) * 100 <= CAPITAL, sizes


def test_position_limit_binds_even_when_cash_is_available():
    ledger = book()
    sizes = [qty(enter(ledger, i, risk=20.0)) for i in range(4)]
    assert sizes[0] > 0
    assert sum(n > 0 for n in sizes) <= 3, sizes


def test_second_position_in_same_underlying_is_blocked():
    ledger = book()
    assert qty(enter(ledger, 1, risk=20.0)) > 0
    assert qty(enter(ledger, 1, when="09:40", risk=20.0)) == 0


def test_future_outcome_cannot_change_earlier_buying_power():
    def snapshot(result):
        ledger = book()
        first = enter(ledger, 1, result=result)
        before = round(ledger.free_cash, 2)
        second = enter(ledger, 2, when="09:40")
        return qty(first), before, qty(second)
    assert snapshot(90.) == snapshot(-90.)


def test_cash_reusable_after_actual_exit():
    ledger = book()
    assert qty(enter(ledger, 1)) > 0
    second = dict(rule="T0", symbol="S2", isin="ID2", date=str(DAY), side=1,
                  entry_price=100., entry="12:00", exit="12:30", unit_r=1.,
                  gross_bp=10., reason="time")
    assert qty(ledger.try_enter(second)) > 0


def test_closed_position_is_counted_once():
    ledger = book()
    first = enter(ledger, 1)
    assert qty(first) > 0
    ledger.daily_close(DAY)
    assert ledger.equity_curve[-1]["equity_rs"] == pytest.approx(
        CAPITAL + first.net_pnl_rs, abs=.01)


# ── Offline isolation (§2) ────────────────────────────────────────────────────

@pytest.fixture
def offline(monkeypatch, tmp_path):
    from quantedge import universe, nse_fno_universe
    monkeypatch.delenv("DHAN_CLIENT_ID", raising=False)
    monkeypatch.delenv("DHAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(scanner, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(universe, "CACHE_DIR", tmp_path / "dhan")
    monkeypatch.setattr(nse_fno_universe, "DEFAULT_CACHE", tmp_path / "nse")
    replay = tmp_path / "replay"
    replay.mkdir()
    bars = []
    for day in (9, 10, 11, 14, 15, 16, 17, 18):
        start = int(datetime(2026, 12, day, 9, 15, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()*1000)
        bars.extend([start+i*300000, 100, 101, 99, 100, 1000] for i in range(75))
    item = dict(symbol="TESTCO", isin="INE000X01001", tick=0.05, lot=100, bars=bars)
    (replay / "stock_bars.jsonl").write_text(json.dumps(item)+"\n", encoding="utf8")
    args = ["--titan-backtest", "--stock-only", "--offline", "--from", "2025-12-19",
            "--to", "2026-12-18", "--strategy", "T0,T1_30_PROTECTED", "--kit", str(tmp_path)]
    with patch("requests.sessions.Session.request",
               side_effect=requests.ConnectionError("test forbids network")) as http, \
         patch("socket.socket.connect", side_effect=OSError("offline")) as sock:
        yield args, http, sock


def invoke(args):
    try:
        return scanner.main(args)
    except SystemExit as exc:
        return exc.code


def test_offline_cli_never_attempts_http(offline):
    args, http, sock = offline
    try:
        rc = invoke(args)
    except (requests.ConnectionError, OSError):
        rc = 1
    assert http.call_count == 0 and sock.call_count == 0, (http.call_count, sock.call_count)
    assert isinstance(rc, int) and rc != 0, "Incomplete local inputs must fail clearly"


@pytest.fixture
def single_stock(offline):
    stock = SimpleNamespace(symbol="TESTCO", eq_security_id="INE000X01001",
                            tick_size=.05, is_index=False, lot_size=100)
    with patch("quantedge.universe.build_universe", return_value=[stock]), \
         patch("quantedge.nse_fno_universe.get_fo_universe_on_date", return_value={}):
        yield offline[0]


def test_eight_sessions_cannot_pass_as_annual_validation(single_stock):
    rc = invoke(single_stock)
    assert isinstance(rc, int) and rc != 0, "Eight sessions supplied for an annual backtest"


def test_nonexistent_frozen_plan_stops_before_comparison(single_stock, tmp_path, capsys):
    plan = tmp_path / "missing-frozen-plan.json"
    with patch("quantedge.research_strategies.run_multi_strategy_backtest",
               return_value=0) as run:
        rc = invoke(single_stock + ["--walk-forward", "--research-plan", str(plan)])
    out = capsys.readouterr()
    assert not run.called, "An explicit missing plan must be rejected before dispatch"
    assert isinstance(rc, int) and rc != 0
    assert "plan" in (out.out + out.err).lower()


# ── ORB future-data and eligibility guards (§3) ───────────────────────────────

def opening_paths(*, break_bar=4, volume=20000., half_range=1.):
    """Synthetic 75-bar days. Break bar 4 opens at 09:35 and closes at 09:40."""
    import pandas as pd
    from quantedge.research_strategies import MultiStrategyRunner
    dates = [d for d in pd.bdate_range("2026-04-20", periods=17)
             if str(d.date()) != "2026-05-01"]
    idx = pd.DatetimeIndex([d + pd.Timedelta(minutes=555+5*k)
                            for d in dates for k in range(75)], tz="Asia/Kolkata")
    df = pd.DataFrame(dict(open=100., high=100.+half_range, low=100.-half_range,
                           close=100., volume=volume), index=idx)
    df.iloc[-75] = [100., 101., 99., 100.5, volume*2]
    df.iloc[-74:] = [100.5, 100.8, 100., 100.5, volume]
    df.iloc[-75+break_bar] = [100.5, 102.5, 100.4, 102., volume]
    df.iloc[-74+break_bar:] = [102., 102.2, 101.9, 102., volume]
    day = dates[-1].date()
    setup = dict(session_date=str(day), setup_id="A", label_bar="09:25",
                 label_time="09:25", side="BUY", confirmation="09:35", unit_r=1.,
                 confirmation_atr=.5, stock_eligible=True)
    runner = MultiStrategyRunner(["ORB", "T_ORB"])
    runner.add_symbol("INE000X01001", "TESTCO", df, [setup], [day])
    return {p["rule"]: p for p in runner.finalize()["paths"]}


def test_later_orb_close_cannot_confirm_a_past_titan_entry():
    paths = opening_paths(break_bar=4)
    assert paths["ORB"]["entry"] == "09:40"
    assert "T_ORB" not in paths, "09:40 breakout used for 09:35 entry"


def test_simultaneous_confirmation_is_allowed():
    assert opening_paths(break_bar=3)["T_ORB"]["entry"] == "09:35"


def test_low_prior_daily_volume_is_excluded_before_ranking():
    assert not opening_paths(break_bar=3, volume=1000.)  # 75,000 shares/day


def test_normalized_atr_at_or_below_one_percent_is_excluded():
    assert not opening_paths(break_bar=3, half_range=.4)  # 0.8 percent


def test_orb_hard_stop_uses_tenth_of_prior_daily_atr():
    path = opening_paths()["ORB"]
    assert path["unit_r"] == pytest.approx(.2)  # prior daily true range is 2


# ── Shadow service guard (§4) ─────────────────────────────────────────────────

def test_shadow_rejects_missing_plan_before_starting_service(monkeypatch, tmp_path, offline):
    """Mock both broker and service. No actual connection, market loop, or order."""
    monkeypatch.setenv("DHAN_CLIENT_ID", "unit-test-placeholder")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "unit-test-placeholder")
    args = ["--auto", "--titan-mode", "review", "--shadow-only",
            "--research-plan", str(tmp_path / "absent-plan.json")]
    with patch.object(scanner, "_load_dotenv"), patch.object(scanner, "DhanClient"), \
         patch.object(scanner, "seconds_until_first_scan", side_effect=[0, 0, None]), \
         patch.object(scanner, "prepare_session", return_value=[object()]), \
         patch("quantedge.titan_service.run_titan_service", return_value=0) as service:
        rc = invoke(args)
    assert not service.called, "Ordinary review service launched despite absent plan"
    assert isinstance(rc, int) and rc != 0


# ── Positive end-to-end controls (§2 — "valid inputs can finish") ─────────────

@pytest.fixture
def sufficient_stock(tmp_path, monkeypatch):
    """30 sessions of bar data — more than the 10 % minimum of 247 expected sessions.

    Coverage check: sessions_with_data=30 >= max(1, 247//10)=24 → passes.
    Volume: 75 bars × 20,000 = 1,500,000 / day ≥ 1,000,000 threshold.
    Normalized ATR: 2.0 / 100 = 2 % > 1 % threshold.
    """
    import pandas as pd
    from quantedge import universe, nse_fno_universe

    monkeypatch.delenv("DHAN_CLIENT_ID", raising=False)
    monkeypatch.delenv("DHAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(scanner, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(universe, "CACHE_DIR", tmp_path / "dhan")
    monkeypatch.setattr(nse_fno_universe, "DEFAULT_CACHE", tmp_path / "nse")

    replay = tmp_path / "replay"
    replay.mkdir()

    # 30 business days within the 2025-12-19 → 2026-12-18 range
    IST = ZoneInfo("Asia/Kolkata")
    bdays = list(pd.bdate_range("2026-01-05", "2026-03-20", freq="B"))[:30]

    bars: list = []
    for d in bdays:
        start_ms = int(datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp() * 1000)
        bars.extend(
            [start_ms + i * 300_000, 100, 101, 99, 100, 20_000]
            for i in range(75)
        )

    item = dict(symbol="TESTCO", isin="INE000X01001", tick=0.05, lot=100, bars=bars)
    (replay / "stock_bars.jsonl").write_text(json.dumps(item) + "\n", encoding="utf8")

    stock = SimpleNamespace(symbol="TESTCO", eq_security_id="INE000X01001",
                            tick_size=.05, is_index=False, lot_size=100)
    base_args = [
        "--titan-backtest", "--stock-only", "--offline",
        "--from", "2025-12-19", "--to", "2026-12-18",
        "--strategy", "T0,T1_30_PROTECTED",
        "--kit", str(tmp_path),
    ]
    with patch("quantedge.universe.build_universe", return_value=[stock]), \
         patch("quantedge.nse_fno_universe.get_fo_universe_on_date", return_value={}):
        yield base_args, tmp_path


def test_sufficient_coverage_completes_successfully(sufficient_stock):
    """Positive control: 30 sessions with valid bar data finishes with rc == 0."""
    args, _ = sufficient_stock
    rc = invoke(args)
    assert rc == 0, f"Expected rc=0 but got rc={rc}"


def test_decoy_csv_in_backtesting_dir_is_not_read(sufficient_stock):
    """A CSV from a differently-labelled run must never contaminate this run's output.

    Plants a CSV under a wrong run_label before the backtest runs, then verifies
    the actual output directory was created fresh and contains no value from the
    decoy file.
    """
    args, tmp_path = sufficient_stock

    # Plant a decoy that only matches a different run label
    backtesting_dir = tmp_path / "out" / "backtesting"
    backtesting_dir.mkdir(parents=True, exist_ok=True)
    decoy_dir = backtesting_dir / "multi_DECOY_20260101_20261201"
    decoy_dir.mkdir()
    (decoy_dir / "candidate_paths.csv").write_text(
        "rule,date,isin,gross_bp\n"
        "T0,2026-01-05,INE000X01001,9999\n"  # absurd value reveals contamination
    )

    rc = invoke(args)
    assert rc == 0, f"Expected rc=0 but got rc={rc}"

    # The correct run directory must have been created with run_label "A"
    actual_runs = list(backtesting_dir.glob("multi_A_*"))
    assert actual_runs, "No run directory was created for run_label A"

    # The correct candidate CSV must NOT contain the decoy's sentinel value
    csv_path = actual_runs[0] / "candidate_paths.csv"
    if csv_path.exists():
        content = csv_path.read_text()
        assert "9999" not in content, (
            "Decoy CSV gross_bp=9999 appeared in the actual run's candidate_paths.csv"
        )

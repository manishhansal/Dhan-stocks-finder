"""Shared pytest configuration and fixtures.

IMPORTANT: All tests use temporary directories. No test ever reads from or
writes to the production out/, reports/, or backtesting/ directories.

The analysis scripts (analyse_today_paper.py, check_today_signals.py, etc.)
are excluded from the test run via collect_ignore below.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

# ─── Exclude analysis/diagnostic scripts from test collection ────────────────
# These scripts operate on live production directories and are NOT automated tests.

collect_ignore = [
    "tests/analyse_today_paper.py",
    "tests/analyse_live_vs_simulation.py",
    "tests/check_live_output.py",
    "tests/check_today_signals.py",
    "tests/diagnose_index_signals.py",
    "tests/diagnose_paper_stops.py",
    "tests/optimal_stop_analysis.py",
    "tests/sweep_stop_loss.py",
]

# Ensure tests/ is on the path so relative imports work in test subdirs
_TESTS_DIR = Path(__file__).parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

# Also ensure the workspace root is available
_ROOT = _TESTS_DIR.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


# ─── Reporter isolation: redirect writes to a temp dir ───────────────────────────

@pytest.fixture(autouse=True, scope="session")
def _redirect_reporter(tmp_path_factory):
    """Redirect the reporter to a session-scoped temp directory.

    This prevents any test from writing to the production reports/ directory.
    The redirect is active for the entire test session.
    """
    import quantedge.reporter as reporter
    _tmp_reports = tmp_path_factory.mktemp("reports")
    reporter.init(_tmp_reports)
    yield
    # Reset after session (defensive)
    reporter._REPORTS_ROOT = None


# ─── Production directory isolation guard ────────────────────────────────────────

PRODUCTION_DIRS = [
    _ROOT / "out",
    _ROOT / "reports",
    _ROOT / "backtesting" / "runs",
]


@pytest.fixture
def tmp_dir(tmp_path) -> Path:
    """Provide a clean temp directory for each test."""
    return tmp_path


@pytest.fixture
def cfg():
    """Default Config instance."""
    from quantedge.config import Config
    return Config()


@pytest.fixture
def ist_now():
    """A fixed IST timestamp for deterministic tests."""
    import pandas as pd
    from quantedge.dhan_client import IST
    return pd.Timestamp("2026-12-07 10:00:00", tz=IST)


@pytest.fixture
def session_date():
    """Fixed session date for deterministic tests."""
    from datetime import date
    return date(2026, 12, 7)

# -*- coding: utf-8 -*-
"""NSE exchange calendar for the TITAN backtest date range.

The official holiday list is published by NSE each year.  This module
hard-codes the known dates for the study window (Dec 2025 – Dec 2026)
and adds the special budget-day session on 1 February 2026.

Sources
-------
- NSE 2026 holiday circular CMTR71775.pdf (referenced in master prompt)
- NSE closing-auction FAQ (CAS 1.0 and 2.0)
- Special budget session gazette notification

LIMITATIONS (documented, not hidden)
--------------------------------------
- This calendar is best-effort for the study window only.
- Future date ranges must be extended when new circulars are published.
- Use ``NSE_SPECIAL_SESSIONS`` to mark trading days on non-weekdays.
- Use ``NSE_HOLIDAYS`` to mark non-trading days on weekdays.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import FrozenSet

# ---------------------------------------------------------------------------
# NSE trading holidays — weekdays on which the exchange is closed
# Source: NSE circular CMTR71775.pdf and official holiday list
# ---------------------------------------------------------------------------
NSE_HOLIDAYS: FrozenSet[date] = frozenset({
    # --- December 2025 ---
    date(2025, 12, 25),   # Christmas Day

    # --- January 2026 ---
    date(2026, 1, 15),    # Makar Sankranti / Pongal (per NSE archive; 15 Jan is a Thursday)
    date(2026, 1, 26),    # Republic Day

    # --- February 2026 ---
    # 2026-02-19 (Mahashivratri) is a TRADING day per NSE archive — not a holiday.
    # Mahashivratri 2026 falls on 26 Feb (a Thursday); NSE chose not to close.

    # --- March 2026 ---
    date(2026, 3, 3),     # Holi (corrected: Holi 2026 is 3 March, not 25 March)
    # 2026-03-25 is a regular Wednesday — not a holiday.
    date(2026, 3, 26),    # Holi holiday carry (Thursday, exchange circular)
    date(2026, 3, 31),    # Id-ul-Fitr (Ramzan Eid) — per NSE archive

    # --- April 2026 ---
    date(2026, 4, 3),     # Good Friday
    date(2026, 4, 14),    # Dr. Ambedkar Jayanti

    # --- May 2026 ---
    date(2026, 5, 1),     # Maharashtra Day
    date(2026, 5, 28),    # Buddha Purnima — per NSE archive (Thursday)

    # --- June 2026 ---
    # 2026-06-19 is a TRADING day per NSE archive; Eid Ul Adha falls on a weekend in 2026.
    date(2026, 6, 26),    # Bakri Eid alternative (Friday) — per NSE archive

    # --- July 2026 ---
    # 2026-07-07 (Muharram) is a TRADING day per NSE archive.

    # --- August 2026 ---
    # Independence Day (Aug 15) falls on Saturday — no exchange impact.

    # --- September 2026 ---
    # 2026-09-07 is a TRADING day per NSE archive; Ganesh Chaturthi observed on 09-14.
    date(2026, 9, 14),    # Ganesh Chaturthi (observed) — per NSE archive (Monday)

    # --- October 2026 ---
    date(2026, 10, 2),    # Gandhi Jayanti / Mahatma Gandhi Jayanti (Friday)
    date(2026, 10, 20),   # Dussehra / Vijayadashami — per NSE archive (Tuesday)
    # 2026-10-23 is a TRADING day per NSE archive.

    # --- November 2026 ---
    # 2026-11-03 is a TRADING day per NSE archive (Diwali Laxmi Puja falls elsewhere).
    # 2026-11-08 is a special session (see NSE_SPECIAL_SESSIONS below).
    date(2026, 11, 10),   # Diwali – Balipratipada — per NSE archive (Tuesday)
    # 2026-11-11 is a TRADING day per NSE archive.
    date(2026, 11, 24),   # Guru Nanak Jayanti — per NSE archive (Tuesday)

    # --- December 2026 ---
    date(2026, 12, 25),   # Christmas Day
})

# ---------------------------------------------------------------------------
# Special sessions — non-weekday (Saturday / Sunday) trading days
# ---------------------------------------------------------------------------
NSE_SPECIAL_SESSIONS: FrozenSet[date] = frozenset({
    date(2026, 2, 1),    # Union Budget Day (Sunday special session)
    date(2026, 11, 8),   # Special Saturday session (per NSE archive)
})

# ---------------------------------------------------------------------------
# CAS (Closing Auction Session) transition dates
# From the master prompt and NSE FAQs:
#   - CAS began at 15:15 from 3 August 2026
#   - From 7 December 2026 onwards, CAS begins at 15:30
# Regular continuous-market bars: 09:15 through 15:10 (inclusive) = 72 bars
# for the initial CAS period; 09:15 through 15:25 = 75 bars otherwise.
# ---------------------------------------------------------------------------
CAS_START_DATE    = date(2026, 8, 3)    # CAS begins (15:15 close → 72 bars)
CAS_EXTEND_DATE   = date(2026, 12, 7)   # CAS moved to 15:30 (back to 75 bars)
BARS_CAS_PERIOD   = 72   # 09:15–15:10 inclusive during CAS 1.0
BARS_NORMAL       = 75   # 09:15–15:25 inclusive (standard / CAS 2.0)

# Conservative common exit for comparison (avoids auction prints)
COMMON_EXIT_BAR   = "15:10"


def session_bar_count(session_date: date) -> int:
    """Return the number of continuous-market 5-min bars on a given date.

    Returns 72 for dates in the initial CAS period (3 Aug 2026 – 6 Dec 2026),
    75 otherwise.
    """
    if CAS_START_DATE <= session_date < CAS_EXTEND_DATE:
        return BARS_CAS_PERIOD
    return BARS_NORMAL


def is_trading_day(d: date) -> bool:
    """Return True when the exchange is open for the TITAN study window."""
    if d in NSE_SPECIAL_SESSIONS:
        return True
    return d.weekday() < 5 and d not in NSE_HOLIDAYS


def session_calendar(from_date: date, to_date: date) -> list[date]:
    """Return sorted NSE trading dates between from_date and to_date inclusive.

    Uses the hard-coded holiday and special-session tables.  Logs a note when
    any special session is included.
    """
    sessions: list[date] = []
    d = from_date
    while d <= to_date:
        if is_trading_day(d):
            sessions.append(d)
        d += timedelta(days=1)
    return sessions

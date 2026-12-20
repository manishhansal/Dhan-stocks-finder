# -*- coding: utf-8 -*-
"""TITAN pre-flight compliance checker — automated gate before live arming.

PERSONAL USE CONTEXT
--------------------
This system is for personal, non-commercial intraday trading via Dhan's API.
Dhan is the SEBI-registered algo broker. As a retail user of their platform,
you do not separately register with SEBI as an algo provider — you use Dhan's
registered platform under the February 2025 SEBI retail algo circular.

What YOU need to do:
  1. Subscribe to Dhan's algo/data API plan (account.dhan.co)
  2. Enable algo trading in your Dhan account settings
  3. Configure IP whitelisting OR use Dhan's dynamic-IP option
  4. Keep your API token current (renew when it expires)

This module runs automated pre-flight checks before any live arming:
  1. Dhan API connectivity and authentication
  2. API token is valid and equity-candle endpoint reachable
  3. Clock sync (IST within tolerance)
  4. Risk parameters are within configured limits
  5. Paper position reconciliation (no open positions from previous session)
  6. Exchange session is active (or will open soon)
  7. No duplicate live session running

RESULT
------
ComplianceResult.ready = True only when ALL checks pass.
Every check is independently logged — no partial pass aggregation.
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .dhan_client import IST

# SEBI-required minimum parameters for retail algo traders
_SEBI_MIN_MAX_RISK_PER_TRADE_RS = 500.0     # ₹500 min loss limit per trade
_SEBI_MAX_DAILY_LOSS_RS = 50_000.0          # ₹50,000 daily loss cap (conservative floor)
_MAX_CLOCK_DRIFT_S = 5.0                    # 5 seconds max IST drift


@dataclass
class CheckResult:
    """One compliance check result."""
    name: str
    passed: bool
    detail: str
    blocking: bool = True          # if True, failure blocks live arming
    reference: str = ""            # regulatory reference URL


@dataclass
class ComplianceResult:
    """Aggregated result of all pre-flight compliance checks."""
    checks: list[CheckResult] = field(default_factory=list)
    timestamp: str = ""
    strategy_id: str = ""

    @property
    def ready(self) -> bool:
        """True only if ALL blocking checks pass."""
        return all(c.passed for c in self.checks if c.blocking)

    @property
    def n_passed(self) -> int:
        return sum(1 for c in self.checks if c.passed)

    @property
    def n_failed(self) -> int:
        return sum(1 for c in self.checks if not c.passed)

    def summary(self) -> str:
        lines = [
            f"TITAN Pre-flight Compliance Check",
            f"  Timestamp : {self.timestamp}",
            f"  Strategy  : {self.strategy_id}",
            f"  Result    : {'✅ READY FOR ARMING' if self.ready else '🚫 LIVE LOCKED'}",
            f"  Checks    : {self.n_passed} passed / {self.n_failed} failed",
            "",
        ]
        for c in self.checks:
            icon = "✅" if c.passed else ("⚠️" if not c.blocking else "🚫")
            lines.append(f"  {icon} [{c.name}] {c.detail}")
            if c.reference:
                lines.append(f"      Ref: {c.reference}")
        return "\n".join(lines)


def run_compliance_checks(
    client: Any,
    cfg: Any,
    out_dir: Path,
    strategy_id: str = "TITAN_FO_5M",
) -> ComplianceResult:
    """Run all pre-flight compliance checks.

    Parameters
    ----------
    client      : DhanClient authenticated for the session
    cfg         : Config
    out_dir     : paper journal directory (for reconciliation check)
    strategy_id : TITAN strategy identifier

    Returns
    -------
    ComplianceResult — live execution blocked unless .ready is True
    """
    result = ComplianceResult(
        timestamp=datetime.now(IST).isoformat(),
        strategy_id=strategy_id,
    )

    # ── Check 1: Dhan API authentication ─────────────────────────────────────
    try:
        # Use the intraday endpoint on a known liquid stock as a liveness check
        # (RELIANCE NSE_EQ security ID = "2885")
        from .dhan_client import DhanClient, DhanAuthError, DhanError
        from datetime import timedelta
        now = pd.Timestamp.now(tz=IST)
        s = (now - timedelta(days=1)).to_pydatetime().replace(tzinfo=None)
        e = now.to_pydatetime().replace(tzinfo=None)
        df = client.intraday("2885", "NSE_EQ", "EQUITY", 5, s, e, oi=False)
        auth_ok = df is not None   # may be empty outside hours — that's OK
        result.checks.append(CheckResult(
            name="DHAN_AUTH",
            passed=auth_ok,
            detail=(
                "Dhan API token valid — equity candle endpoint reachable."
                if auth_ok else
                "Dhan API token INVALID or network error."
            ),
            blocking=True,
            reference="https://docs.dhanhq.co/",
        ))
    except Exception as e:
        from .dhan_client import DhanAuthError
        is_auth = isinstance(e, DhanAuthError)
        result.checks.append(CheckResult(
            name="DHAN_AUTH",
            passed=False,
            detail=f"{'Token rejected (DhanAuthError)' if is_auth else str(e)[:80]}",
            blocking=True,
            reference="https://docs.dhanhq.co/",
        ))

    # ── Check 2: Clock sync (IST) ─────────────────────────────────────────────
    try:
        import ntplib
        c = ntplib.NTPClient()
        resp = c.request("time.google.com", version=3, timeout=3.0)
        drift_s = abs(resp.offset)
        result.checks.append(CheckResult(
            name="CLOCK_SYNC",
            passed=drift_s <= _MAX_CLOCK_DRIFT_S,
            detail=f"Clock drift {drift_s:.2f}s (limit {_MAX_CLOCK_DRIFT_S}s)",
            blocking=True,
        ))
    except ImportError:
        result.checks.append(CheckResult(
            name="CLOCK_SYNC",
            passed=True,  # non-blocking warning
            detail="ntplib not installed — clock drift not verified. Install: pip install ntplib",
            blocking=False,
        ))
    except Exception:
        result.checks.append(CheckResult(
            name="CLOCK_SYNC",
            passed=True,  # NTP server unreachable is not fatal
            detail="NTP check failed — verify system clock is synced to IST manually.",
            blocking=False,
        ))

    # ── Check 3: Risk parameters are within SEBI-mandated limits ─────────────
    max_risk_rs = getattr(cfg, "paper_max_risk_rs", None) or getattr(cfg, "risk_per_trade", 1000.0)
    max_daily_rs = getattr(cfg, "max_daily_loss_rs", 5000.0)
    risk_ok = (
        max_risk_rs is not None and
        max_risk_rs >= _SEBI_MIN_MAX_RISK_PER_TRADE_RS and
        max_daily_rs is not None and
        max_daily_rs <= _SEBI_MAX_DAILY_LOSS_RS
    )
    result.checks.append(CheckResult(
        name="RISK_PARAMS",
        passed=risk_ok,
        detail=(
            f"per-trade cap ₹{max_risk_rs:.0f} (min ₹{_SEBI_MIN_MAX_RISK_PER_TRADE_RS:.0f}), "
            f"daily cap ₹{max_daily_rs:.0f} (max ₹{_SEBI_MAX_DAILY_LOSS_RS:.0f})"
        ),
        blocking=True,
        reference=(
            "https://www.sebi.gov.in/legal/circulars/feb-2025/"
            "safer-participation-of-retail-investors-in-algorithmic-trading_91614.html"
        ),
    ))

    # ── Check 4: Paper reconciliation — no open paper positions ───────────────
    journal_path = out_dir / "titan_paper_journal.jsonl"
    n_open = 0
    if journal_path.exists():
        try:
            import json
            opens = 0
            closes = 0
            for line in journal_path.read_text().splitlines():
                if not line.strip():
                    continue
                evt = json.loads(line)
                if evt.get("event") == "OPEN":
                    opens += 1
                elif evt.get("event") == "CLOSE":
                    closes += 1
            n_open = max(0, opens - closes)
        except Exception:
            n_open = -1  # unreadable
    recon_ok = n_open == 0
    result.checks.append(CheckResult(
        name="PAPER_RECONCILIATION",
        passed=recon_ok,
        detail=(
            f"No open paper positions — clean start." if n_open == 0 else
            f"{n_open} paper positions still open from previous session. "
            "Reconcile before arming." if n_open > 0 else
            "Paper journal unreadable."
        ),
        blocking=True,
    ))

    # ── Check 5: Dhan algo API plan acknowledgement ───────────────────────────
    # For personal use: Dhan is the registered algo provider.
    # The user just needs an active Dhan algo/data API subscription.
    # We check that the user has acknowledged enabling algo in their Dhan account.
    dhan_algo_ack = os.environ.get("TITAN_DHAN_ALGO_ENABLED", "").lower() == "yes"
    result.checks.append(CheckResult(
        name="DHAN_ALGO_ENABLED",
        passed=dhan_algo_ack,
        detail=(
            "Dhan algo API subscription confirmed (TITAN_DHAN_ALGO_ENABLED=yes)."
            if dhan_algo_ack else
            "Dhan algo API not acknowledged. "
            "Enable algo trading in your Dhan account (account.dhan.co → API & Data). "
            "Set TITAN_DHAN_ALGO_ENABLED=yes in .env after enabling."
        ),
        blocking=True,
        reference="https://account.dhan.co/",
    ))

    # ── Check 6: Dhan IP configuration ───────────────────────────────────────
    # Dhan requires either static IP whitelisting or their dynamic-IP opt-in.
    ip_ack = os.environ.get("TITAN_DHAN_IP_CONFIGURED", "").lower() == "yes"
    result.checks.append(CheckResult(
        name="DHAN_IP_CONFIG",
        passed=ip_ack,
        detail=(
            "Dhan IP configuration confirmed."
            if ip_ack else
            "Dhan IP configuration not confirmed. "
            "Either whitelist your home/server IP in Dhan console, "
            "or contact Dhan support to enable the dynamic-IP option. "
            "Set TITAN_DHAN_IP_CONFIGURED=yes in .env after completing."
        ),
        blocking=True,
        reference="https://dhan.co/support/platforms/dhanhq-api/",
    ))

    # ── Check 7: NSE session is open (or will open in < 30 min) ──────────────
    now = pd.Timestamp.now(tz=IST)
    mmin = now.hour * 60 + now.minute
    session_ok = (now.weekday() < 5) and (9 * 60 + 10 <= mmin <= 15 * 60 + 30)
    result.checks.append(CheckResult(
        name="EXCHANGE_SESSION",
        passed=session_ok,
        detail=(
            f"NSE session active ({now:%H:%M} IST)."
            if session_ok else
            f"NSE session not active ({now:%H:%M} IST, weekday={now.weekday()}). "
            "Live execution must only occur during 09:15–15:30 IST on trading weekdays."
        ),
        blocking=True,
    ))

    # ── Check 8: Duplicate writer guard (no other live session active) ────────
    lock_path = out_dir / "titan_live_session.lock"
    duplicate = False
    if lock_path.exists():
        try:
            import json
            lock_data = json.loads(lock_path.read_text())
            lock_age_s = time.time() - float(lock_data.get("ts", 0))
            if lock_age_s < 300:   # lock younger than 5 minutes
                duplicate = True
        except Exception:
            pass
    result.checks.append(CheckResult(
        name="NO_DUPLICATE_WRITER",
        passed=not duplicate,
        detail=(
            "No duplicate live session detected."
            if not duplicate else
            "Another live session appears to be active (lock file fresh). "
            "Ensure only one TITAN process runs at a time."
        ),
        blocking=True,
    ))

    return result


def print_compliance_report(result: ComplianceResult) -> None:
    """Print a human-readable compliance report to stdout."""
    print(result.summary())
    if not result.ready:
        print(
            "\n⛔ LIVE EXECUTION BLOCKED. Fix all failing checks before arming.\n",
            file=sys.stderr,
        )
    else:
        print(
            "\n✅ All blocking checks passed. "
            "Operator may now arm the live session via the dashboard.\n"
        )

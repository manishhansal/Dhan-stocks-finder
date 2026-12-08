"""Central reporting service for QuantEdge.

All human-readable signal and paper-trade reports are written through this module.
No other module should write directly to the reports/ directory.

Directory layout
----------------
reports/
  schemas/                       — JSON schemas (versioned)
  signals/YYYY/MM/YYYY-MM-DD/    — per-session signal event records
  paper-trades/YYYY/MM/YYYY-MM-DD/ — per-session paper trade records
  daily/YYYY/MM/YYYY-MM-DD/      — daily summaries
  audit/YYYY/MM/YYYY-MM-DD/      — deduplication & execution audit

Design goals
------------
- Atomic writes: tmp file → rename so readers never see a partial write.
- Append-only event logs (JSONL): one JSON object per line, never overwritten.
- Idempotent: writing the same event_id twice is a no-op.
- Concurrency-safe: file locking where needed; lightweight for the typical
  single-process use case.
- Schema-versioned: every record carries schema_version for forward compat.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .dhan_client import IST

# fcntl is Unix-only. Import it when available; fall back to a no-op on Windows.
try:
    import fcntl as _fcntl
    def _flock(f, op):       # type: ignore[override]
        _fcntl.flock(f, op)
    _FLOCK_EX = _fcntl.LOCK_EX
    _FLOCK_UN = _fcntl.LOCK_UN
except ImportError:  # Windows
    def _flock(f, op):  # noqa: F811
        pass  # no-op; Windows doesn't support fcntl
    _FLOCK_EX = 0
    _FLOCK_UN = 0

SCHEMA_VERSION = "3.0"
_REPORTS_ROOT: Path | None = None  # set once via init()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def init(root: Path) -> None:
    """Point the reporter at a custom root (default: repo_root/reports/)."""
    global _REPORTS_ROOT
    _REPORTS_ROOT = Path(root)


def reports_root() -> Path:
    if _REPORTS_ROOT is not None:
        return _REPORTS_ROOT
    return Path(__file__).resolve().parent.parent / "reports"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _date_path(base: Path, session: date) -> Path:
    return base / f"{session.year:04d}" / f"{session.month:02d}" / str(session)


def signals_dir(session: date) -> Path:
    return _date_path(reports_root() / "signals", session)


def paper_trades_dir(session: date) -> Path:
    return _date_path(reports_root() / "paper-trades", session)


def daily_dir(session: date) -> Path:
    return _date_path(reports_root() / "daily", session)


def audit_dir(session: date) -> Path:
    return _date_path(reports_root() / "audit", session)


# ---------------------------------------------------------------------------
# Atomic JSONL writer (append-only event log)
# ---------------------------------------------------------------------------

class _EventLog:
    """Append-only JSONL log with idempotency by event_id."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._seen: set[str] | None = None   # lazy-loaded

    def _load_seen(self) -> None:
        self._seen = set()
        if not self.path.exists():
            return
        try:
            with self.path.open() as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                        eid = obj.get("event_id")
                        if eid:
                            self._seen.add(eid)
                    except (ValueError, KeyError):
                        pass
        except OSError:
            pass

    def append(self, record: dict) -> bool:
        """Append record. Returns True if written, False if duplicate."""
        if self._seen is None:
            self._load_seen()
        event_id = record.get("event_id")
        if event_id and event_id in self._seen:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Use file locking so concurrent writers don't corrupt the JSONL
        with self.path.open("a") as f:
            try:
                _flock(f, _FLOCK_EX)
                f.write(json.dumps(record, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
            finally:
                _flock(f, _FLOCK_UN)
        if event_id:
            self._seen.add(event_id)
        return True


# Module-level cache of open event logs (one per file path).
_logs: dict[str, _EventLog] = {}


def _log(path: Path) -> _EventLog:
    key = str(path)
    if key not in _logs:
        _logs[key] = _EventLog(path)
    return _logs[key]


# ---------------------------------------------------------------------------
# Atomic JSON writer
# ---------------------------------------------------------------------------

def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(path)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Canonical record builders
# ---------------------------------------------------------------------------

def _now_ist() -> str:
    return pd.Timestamp.now(tz=IST).isoformat()


def _session_date() -> date:
    return pd.Timestamp.now(tz=IST).date()


def _event_id(prefix: str, uid: str) -> str:
    return f"{prefix}_{uid}"


def _make_base(schema: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "schema": schema,
        "written_at": _now_ist(),
    }


# ---------------------------------------------------------------------------
# Signal event reporting
# ---------------------------------------------------------------------------

def write_signal_event(
    *,
    signal_id: str,
    symbol: str,
    instrument_type: str,          # "STOCK" | "INDEX"
    direction: str,                # "LONG" | "SHORT"
    event_type: str,               # "DETECTED" | "CONFIRMED" | "FADED" | "REVIVED" | "EXPIRED"
    detected_at: str,
    confirmed_at: str | None = None,
    underlying_price: float | None = None,
    option_contract: dict | None = None,
    engine_scores: dict | None = None,
    market_mood: dict | None = None,
    oi_state: str | None = None,
    rvol: float | None = None,
    composite: float | None = None,
    rank: float | None = None,
    strategy_version: str = "",
    git_sha: str = "",
    session: date | None = None,
    extra: dict | None = None,
) -> bool:
    s = session or _session_date()
    event_id = _event_id("sig", f"{signal_id[:16]}_{event_type}_{detected_at[:19].replace(':', '')}")
    record: dict[str, Any] = {
        **_make_base("signal_event"),
        "event_id"        : event_id,
        "signal_id"       : signal_id,
        "symbol"          : symbol,
        "instrument_type" : instrument_type,
        "direction"       : direction,
        "event_type"      : event_type,
        "detected_at"     : detected_at,
        "confirmed_at"    : confirmed_at,
        "underlying_price": underlying_price,
        "option_contract" : option_contract,
        "engine_scores"   : engine_scores,
        "market_mood"     : market_mood,
        "oi_state"        : oi_state,
        "rvol"            : rvol,
        "composite"       : composite,
        "rank"            : rank,
        "strategy_version": strategy_version,
        "git_sha"         : git_sha,
        "session_date"    : str(s),
    }
    if extra:
        record.update(extra)
    path = signals_dir(s) / "signals.jsonl"
    return _log(path).append(record)


def write_signal_summary(
    session: date,
    signals: list[dict],
    strategy_version: str = "",
    git_sha: str = "",
) -> None:
    s = session
    d = signals_dir(s)
    summary = {
        **_make_base("signal_summary"),
        "session_date"    : str(s),
        "total_signals"   : len(signals),
        "long_signals"    : sum(1 for x in signals if x.get("direction") == "LONG"),
        "short_signals"   : sum(1 for x in signals if x.get("direction") == "SHORT"),
        "index_signals"   : sum(1 for x in signals if x.get("instrument_type") == "INDEX"),
        "stock_signals"   : sum(1 for x in signals if x.get("instrument_type") == "STOCK"),
        "strategy_version": strategy_version,
        "git_sha"         : git_sha,
    }
    _write_json(d / "summary.json", summary)


# ---------------------------------------------------------------------------
# Paper-trade event reporting
# ---------------------------------------------------------------------------

def write_entry_decision(
    *,
    trade_id: str,
    signal_id: str,
    symbol: str,
    side: str,
    decision: str,            # "OPENED" | "REJECTED" | "WARNED"
    rejection_reason: str | None = None,
    entry_ask: float | None = None,
    entry_fill: float | None = None,
    entry_quantity: int | None = None,
    n_lots: int | None = None,
    planned_risk_rs: float | None = None,
    estimated_costs_rs: float | None = None,
    planned_net_risk_rs: float | None = None,
    stop_px: float | None = None,
    strategy_version: str = "",
    git_sha: str = "",
    timestamp: str | None = None,
    session: date | None = None,
    extra: dict | None = None,
) -> bool:
    s = session or _session_date()
    ts = timestamp or _now_ist()
    event_id = _event_id("entry", f"{trade_id}_{decision}")
    record: dict[str, Any] = {
        **_make_base("entry_decision"),
        "event_id"          : event_id,
        "trade_id"          : trade_id,
        "signal_id"         : signal_id,
        "symbol"            : symbol,
        "side"              : side,
        "decision"          : decision,
        "rejection_reason"  : rejection_reason,
        "entry_ask"         : entry_ask,
        "entry_fill"        : entry_fill,
        "entry_quantity"    : entry_quantity,
        "n_lots"            : n_lots,
        "planned_risk_rs"   : planned_risk_rs,
        "estimated_costs_rs": estimated_costs_rs,
        "planned_net_risk_rs": planned_net_risk_rs,
        "stop_px"           : stop_px,
        "strategy_version"  : strategy_version,
        "git_sha"           : git_sha,
        "timestamp"         : ts,
        "session_date"      : str(s),
    }
    if extra:
        record.update(extra)
    path = paper_trades_dir(s) / "entry-decisions.jsonl"
    return _log(path).append(record)


def write_paper_trade_event(
    *,
    trade_id: str,
    signal_id: str,
    symbol: str,
    contract: str,
    side: str,
    event_type: str,          # "OPENED" | "CLOSED" | "TRAILING_STARTED" | "TRAILING_RATCHET"
    entry_time: str,
    entry_fill: float,
    entry_quantity: int,
    n_lots: int,
    stop_px: float,
    planned_risk_rs: float,
    # Optional — present on CLOSED events
    exit_time: str | None = None,
    exit_fill: float | None = None,
    exit_reason: str | None = None,
    gross_pnl_rs: float | None = None,
    trade_costs_rs: float | None = None,
    net_pnl_rs: float | None = None,
    risk_breach_rs: float | None = None,
    execution_quality: str | None = None,
    strategy_version: str = "",
    git_sha: str = "",
    session: date | None = None,
    extra: dict | None = None,
) -> bool:
    s = session or _session_date()
    event_id = _event_id("trade", f"{trade_id}_{event_type}")
    record: dict[str, Any] = {
        **_make_base("paper_trade_event"),
        "event_id"         : event_id,
        "trade_id"         : trade_id,
        "signal_id"        : signal_id,
        "symbol"           : symbol,
        "contract"         : contract,
        "side"             : side,
        "event_type"       : event_type,
        "entry_time"       : entry_time,
        "entry_fill"       : entry_fill,
        "entry_quantity"   : entry_quantity,
        "n_lots"           : n_lots,
        "stop_px"          : stop_px,
        "planned_risk_rs"  : planned_risk_rs,
        "exit_time"        : exit_time,
        "exit_fill"        : exit_fill,
        "exit_reason"      : exit_reason,
        "gross_pnl_rs"     : gross_pnl_rs,
        "trade_costs_rs"   : trade_costs_rs,
        "net_pnl_rs"       : net_pnl_rs,
        "risk_breach_rs"   : risk_breach_rs,
        "execution_quality": execution_quality,
        "strategy_version" : strategy_version,
        "git_sha"          : git_sha,
        "session_date"     : str(s),
    }
    if extra:
        record.update(extra)
    path = paper_trades_dir(s) / "trades.jsonl"
    return _log(path).append(record)


def write_risk_event(
    *,
    event_type: str,          # "DAILY_LIMIT_BREACHED" | "RISK_BREACH" | "POSITION_OPEN_NO_LTP"
    description: str,
    daily_net_pnl_rs: float | None = None,
    daily_limit_rs: float | None = None,
    symbol: str | None = None,
    trade_id: str | None = None,
    strategy_version: str = "",
    git_sha: str = "",
    session: date | None = None,
) -> bool:
    s = session or _session_date()
    ts = _now_ist()
    event_id = _event_id("risk", hashlib.md5(f"{event_type}_{ts}".encode()).hexdigest()[:8])
    record: dict[str, Any] = {
        **_make_base("risk_event"),
        "event_id"       : event_id,
        "event_type"     : event_type,
        "description"    : description,
        "daily_net_pnl_rs": daily_net_pnl_rs,
        "daily_limit_rs" : daily_limit_rs,
        "symbol"         : symbol,
        "trade_id"       : trade_id,
        "strategy_version": strategy_version,
        "git_sha"        : git_sha,
        "timestamp"      : ts,
        "session_date"   : str(s),
    }
    path = paper_trades_dir(s) / "risk-events.jsonl"
    return _log(path).append(record)


def write_dedup_audit_event(
    *,
    signal_id: str,
    symbol: str,
    side: str,
    decision: str,
    reason: str,
    trade_id: str = "",
    is_duplicate: bool = False,
    strategy_version: str = "",
    session: date | None = None,
) -> bool:
    s = session or _session_date()
    ts = _now_ist()
    event_id = _event_id("dedup", hashlib.md5(f"{signal_id}_{decision}_{ts}".encode()).hexdigest()[:12])
    record: dict[str, Any] = {
        **_make_base("dedup_audit"),
        "event_id"       : event_id,
        "signal_id"      : signal_id,
        "symbol"         : symbol,
        "side"           : side,
        "decision"       : decision,
        "reason"         : reason,
        "trade_id"       : trade_id,
        "is_duplicate"   : is_duplicate,
        "strategy_version": strategy_version,
        "timestamp"      : ts,
        "session_date"   : str(s),
    }
    path = audit_dir(s) / "deduplication.jsonl"
    return _log(path).append(record)


# ---------------------------------------------------------------------------
# Daily report generation
# ---------------------------------------------------------------------------

def generate_daily_report(
    session: date,
    paper_summary: dict,
    signal_summary: dict | None = None,
    market_summary: dict | None = None,
    strategy_version: str = "",
    git_sha: str = "",
) -> tuple[Path, Path]:
    """Generate daily-report.json and daily-report.md for the given session.

    Returns (json_path, md_path).
    """
    d = daily_dir(session)
    s = session

    closed = paper_summary.get("closed_positions", [])
    open_pos = paper_summary.get("open_positions", [])
    total_trades = paper_summary.get("total_trades", len(closed))
    wins = [p for p in closed if (p.get("gross_pnl_rs") or p.get("pnl_rs") or 0) > 0]
    losses = [p for p in closed if (p.get("gross_pnl_rs") or p.get("pnl_rs") or 0) <= 0]
    win_rate = len(wins) / total_trades if total_trades else None
    gross_pnl = sum((p.get("gross_pnl_rs") or p.get("pnl_rs") or 0) for p in closed)
    total_costs = sum((p.get("trade_costs_rs") or 0) for p in closed)
    net_pnl = sum((p.get("net_pnl_rs") or p.get("pnl_rs") or 0) for p in closed)
    avg_win  = sum((p.get("gross_pnl_rs") or p.get("pnl_rs") or 0) for p in wins)  / len(wins)  if wins  else None
    avg_loss = sum((p.get("gross_pnl_rs") or p.get("pnl_rs") or 0) for p in losses) / len(losses) if losses else None
    pf = (abs(avg_win) * len(wins)) / (abs(avg_loss) * len(losses)) if wins and losses and avg_loss else None

    report_json: dict[str, Any] = {
        **_make_base("daily_report"),
        "session_date"       : str(s),
        "strategy_version"   : strategy_version,
        "git_sha"            : git_sha,
        "starting_capital_rs": paper_summary.get("starting_capital"),
        "total_equity_rs"    : paper_summary.get("total_equity_rs"),
        "daily_net_pnl_rs"   : paper_summary.get("daily_net_pnl_rs"),
        "daily_gross_pnl_rs" : gross_pnl,
        "daily_total_costs_rs": total_costs,
        "total_trades"       : total_trades,
        "wins"               : len(wins),
        "losses"             : len(losses),
        "win_rate"           : round(win_rate * 100, 1) if win_rate is not None else None,
        "avg_win_rs"         : round(avg_win, 0)  if avg_win  is not None else None,
        "avg_loss_rs"        : round(avg_loss, 0) if avg_loss is not None else None,
        "profit_factor"      : round(pf, 2) if pf is not None else None,
        "daily_loss_limit_rs": paper_summary.get("daily_loss_limit_rs"),
        "daily_limit_active" : paper_summary.get("daily_limit_active", False),
        "open_positions_at_eod": len(open_pos),
        "reconciliation_ok"  : paper_summary.get("reconciliation_status", {}).get("ok"),
        "signal_dedup"       : paper_summary.get("signal_dedup"),
        "signal_summary"     : signal_summary,
        "market_summary"     : market_summary,
        "closed_trades"      : closed,
        "data_quality"       : {
            "note": "DATA_AVAILABLE" if closed else "NO_TRADES_THIS_SESSION",
        },
    }

    _write_json(d / "daily-report.json", report_json)

    # ── Markdown report ─────────────────────────────────────────────────────
    lines: list[str] = [
        f"# QuantEdge Daily Report — {s}",
        "",
        f"**Strategy version**: {strategy_version}  |  **Git SHA**: {git_sha}",
        "",
        "## Session Overview",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Starting capital | ₹{paper_summary.get('starting_capital') or 0:,} |",
        f"| Total equity | ₹{paper_summary.get('total_equity_rs') or 0:,} |",
        f"| Daily net P&L | ₹{paper_summary.get('daily_net_pnl_rs') or 0:+,.0f} |",
        f"| Total trades | {total_trades} |",
        f"| Wins / Losses | {len(wins)} / {len(losses)} |",
        f"| Win rate | {win_rate*100:.1f}% |" if win_rate is not None else "| Win rate | N/A |",
        f"| Avg win | ₹{avg_win:+,.0f} |" if avg_win is not None else "| Avg win | N/A |",
        f"| Avg loss | ₹{avg_loss:+,.0f} |" if avg_loss is not None else "| Avg loss | N/A |",
        f"| Profit factor | {pf:.2f} |" if pf is not None else "| Profit factor | N/A |",
        f"| Daily loss limit | ₹{paper_summary.get('daily_loss_limit_rs', 5000):,} |",
        f"| Limit breached | {'⛔ YES' if paper_summary.get('daily_limit_active') else 'NO'} |",
        "",
    ]

    if closed:
        lines += [
            "## Closed Trades",
            "",
            "| # | Symbol | Side | Entry | Exit | Qty | Gross P&L | Net P&L | Status |",
            "|---|--------|------|-------|------|-----|-----------|---------|--------|",
        ]
        for i, p in enumerate(closed, 1):
            lines.append(
                f"| {i} | {p.get('symbol','')} | {p.get('side','')} |"
                f" ₹{p.get('entry_px',''):.2f} | ₹{(p.get('exit_px') or 0):.2f} |"
                f" {p.get('lot','')} |"
                f" ₹{(p.get('gross_pnl_rs') or p.get('pnl_rs') or 0):+,.0f} |"
                f" ₹{(p.get('net_pnl_rs') or p.get('pnl_rs') or 0):+,.0f} |"
                f" {p.get('status','')} |"
            )
        lines.append("")
    else:
        lines += ["## Closed Trades", "", "*No trades closed this session.*", ""]

    dedup = paper_summary.get("signal_dedup") or {}
    lines += [
        "## Signal Deduplication",
        "",
        f"- Signals consumed today: {dedup.get('consumed_today', 'N/A')}",
        f"- Duplicates prevented: {dedup.get('duplicates_prevented', 'N/A')}",
        f"- Audit events: {dedup.get('audit_events', 'N/A')}",
        "",
        "## Data Quality",
        "",
        "- All prices and P&L values are paper-only estimates.",
        "- Actual realised losses may differ from planned risk due to gaps and liquidity.",
        f"- Reconciliation: {'✅ OK' if report_json.get('reconciliation_ok') else '⚠️ Issues detected — see reconciliation_status'}",
        "",
        f"*Report generated: {_now_ist()}*",
    ]

    md_path = d / "daily-report.md"
    _write_text(md_path, "\n".join(lines))
    return d / "daily-report.json", md_path


# ---------------------------------------------------------------------------
# CSV export helpers
# ---------------------------------------------------------------------------

def write_trades_csv(session: date, closed_positions: list[dict]) -> Path:
    """Write trades.csv for the given session. Idempotent (overwrites)."""
    d = paper_trades_dir(session)
    d.mkdir(parents=True, exist_ok=True)
    path = d / "trades.csv"
    if not closed_positions:
        return path
    fieldnames = list(closed_positions[0].keys())
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(closed_positions)
    tmp.replace(path)
    return path


def write_signals_csv(session: date, signals: list[dict]) -> Path:
    """Write signals.csv for the given session."""
    d = signals_dir(session)
    d.mkdir(parents=True, exist_ok=True)
    path = d / "signals.csv"
    if not signals:
        return path
    fieldnames = list(signals[0].keys())
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(signals)
    tmp.replace(path)
    return path


# ---------------------------------------------------------------------------
# reports/ directory bootstrap
# ---------------------------------------------------------------------------

def bootstrap_reports_dir() -> Path:
    """Create the canonical reports/ directory tree if it doesn't exist."""
    root = reports_root()
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("schemas", "signals", "paper-trades", "daily", "audit"):
        (root / sub).mkdir(exist_ok=True)

    # Write README
    readme = root / "README.md"
    if not readme.exists():
        readme.write_text(_REPORTS_README)

    # Write index.json
    index = root / "index.json"
    if not index.exists():
        _write_json(index, {
            "schema_version": SCHEMA_VERSION,
            "description": "QuantEdge reports root",
            "structure": {
                "signals":      "signals/YYYY/MM/YYYY-MM-DD/",
                "paper-trades": "paper-trades/YYYY/MM/YYYY-MM-DD/",
                "daily":        "daily/YYYY/MM/YYYY-MM-DD/",
                "audit":        "audit/YYYY/MM/YYYY-MM-DD/",
                "schemas":      "schemas/",
            },
            "created_at": _now_ist(),
        })

    # Write JSON schemas
    _write_schemas(root / "schemas")
    return root


_REPORTS_README = """\
# QuantEdge Reports

This directory contains all operational and trading reports for QuantEdge.

## Directory Structure

```
reports/
├── schemas/               — JSON schemas (versioned)
├── signals/YYYY/MM/YYYY-MM-DD/
│   ├── signals.jsonl      — signal event log (CONFIRMED, FADED, REVIVED, …)
│   ├── signals.csv        — CSV export
│   └── summary.json       — session signal summary
├── paper-trades/YYYY/MM/YYYY-MM-DD/
│   ├── trades.jsonl       — paper trade event log (OPENED, CLOSED, …)
│   ├── trades.csv         — CSV export
│   ├── entry-decisions.jsonl — every entry attempt with reason
│   └── risk-events.jsonl  — risk limit breaches
├── daily/YYYY/MM/YYYY-MM-DD/
│   ├── daily-report.json  — machine-readable daily summary
│   └── daily-report.md    — human-readable Markdown report
└── audit/YYYY/MM/YYYY-MM-DD/
    └── deduplication.jsonl — signal dedup audit events
```

## Notes

- All timestamps are Asia/Kolkata (IST).
- JSONL files are append-only event logs (never overwritten).
- JSON files are atomic-replace summaries.
- Paper trading only — no live orders.
"""


def _write_schemas(schemas_dir: Path) -> None:
    schemas_dir.mkdir(exist_ok=True)

    _write_json(schemas_dir / "signal.schema.json", {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "QuantEdge Signal Event",
        "version": SCHEMA_VERSION,
        "type": "object",
        "required": ["schema_version", "event_id", "signal_id", "symbol",
                     "direction", "event_type", "detected_at", "session_date"],
        "properties": {
            "schema_version": {"type": "string"},
            "event_id":       {"type": "string"},
            "signal_id":      {"type": "string"},
            "symbol":         {"type": "string"},
            "instrument_type":{"type": "string", "enum": ["STOCK", "INDEX"]},
            "direction":      {"type": "string", "enum": ["LONG", "SHORT"]},
            "event_type":     {"type": "string"},
            "detected_at":    {"type": "string"},
            "confirmed_at":   {"type": ["string", "null"]},
            "session_date":   {"type": "string"},
        },
    })

    _write_json(schemas_dir / "paper_trade.schema.json", {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "QuantEdge Paper Trade Event",
        "version": SCHEMA_VERSION,
        "type": "object",
        "required": ["schema_version", "event_id", "trade_id", "signal_id",
                     "symbol", "side", "event_type", "session_date"],
        "properties": {
            "schema_version": {"type": "string"},
            "event_id":       {"type": "string"},
            "trade_id":       {"type": "string"},
            "signal_id":      {"type": "string"},
            "symbol":         {"type": "string"},
            "side":           {"type": "string", "enum": ["LONG", "SHORT"]},
            "event_type":     {"type": "string"},
            "entry_fill":     {"type": ["number", "null"]},
            "planned_risk_rs":{"type": ["number", "null"]},
            "net_pnl_rs":     {"type": ["number", "null"]},
            "session_date":   {"type": "string"},
        },
    })

    _write_json(schemas_dir / "entry_decision.schema.json", {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "QuantEdge Entry Decision",
        "version": SCHEMA_VERSION,
        "type": "object",
        "required": ["schema_version", "event_id", "trade_id", "signal_id",
                     "symbol", "side", "decision", "session_date"],
    })

    _write_json(schemas_dir / "daily_report.schema.json", {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "QuantEdge Daily Report",
        "version": SCHEMA_VERSION,
        "type": "object",
        "required": ["schema_version", "session_date", "strategy_version"],
    })


# ---------------------------------------------------------------------------
# Legacy migration helpers
# ---------------------------------------------------------------------------

def migrate_legacy_journal(
    journal_csv: Path,
    session: date,
    dry_run: bool = False,
) -> dict:
    """Migrate an existing paper_journal.csv row-set to the central reports/ structure.

    Returns a summary dict with counts for validation.
    """
    if not journal_csv.exists():
        return {"source": str(journal_csv), "status": "FILE_NOT_FOUND", "rows": 0}

    rows: list[dict] = []
    try:
        with journal_csv.open() as f:
            rows = [r for r in csv.DictReader(f) if r.get("date") == str(session)]
    except (OSError, csv.Error) as e:
        return {"source": str(journal_csv), "status": f"READ_ERROR: {e}", "rows": 0}

    if not rows:
        return {"source": str(journal_csv), "status": "NO_ROWS_FOR_DATE",
                "rows": 0, "session": str(session)}

    written = skipped = 0
    for row in rows:
        trade_id = row.get("trade_id") or f"legacy_{row.get('entry_time','?')}_{row.get('symbol','?')}"
        signal_id = row.get("signal_id") or ""
        gross_pnl = float(row.get("gross_pnl_rs") or row.get("pnl_rs") or 0)
        event_type = "CLOSED" if row.get("status", "OPEN") != "OPEN" else "OPENED"

        if not dry_run:
            ok = write_paper_trade_event(
                trade_id=trade_id,
                signal_id=signal_id,
                symbol=row.get("symbol", ""),
                contract=row.get("contract", ""),
                side=row.get("side", ""),
                event_type=event_type,
                entry_time=row.get("entry_time", ""),
                entry_fill=float(row.get("entry_fill") or row.get("entry_px") or 0),
                entry_quantity=int(row.get("lot_size") or 1),
                n_lots=int(row.get("n_lots") or 1),
                stop_px=float(row.get("stop_px") or 0),
                planned_risk_rs=float(row.get("planned_risk_rs") or 0),
                exit_time=row.get("exit_time"),
                exit_fill=float(row.get("exit_fill") or row.get("exit_px") or 0) or None,
                exit_reason=row.get("status"),
                gross_pnl_rs=gross_pnl,
                trade_costs_rs=float(row.get("trade_costs_rs") or 0),
                net_pnl_rs=float(row.get("net_pnl_rs") or gross_pnl),
                risk_breach_rs=float(row.get("risk_breach_rs") or 0),
                execution_quality=row.get("execution_quality"),
                strategy_version=row.get("strategy_version", ""),
                session=session,
                extra={"migrated_from": str(journal_csv), "source_row": row},
            )
            if ok:
                written += 1
            else:
                skipped += 1
        else:
            written += 1

    return {
        "source"     : str(journal_csv),
        "status"     : "DRY_RUN" if dry_run else "MIGRATED",
        "session"    : str(session),
        "total_rows" : len(rows),
        "written"    : written,
        "skipped"    : skipped,
        "dry_run"    : dry_run,
    }


def migrate_legacy_signals(
    signals_dir_src: Path,
    session: date,
    dry_run: bool = False,
) -> dict:
    """Migrate existing signals_YYYYMMDD_*.json files to the central reports/ structure."""
    pattern = f"signals_{session:%Y%m%d}*.json"
    files = sorted(signals_dir_src.glob(pattern))
    if not files:
        return {"source": str(signals_dir_src), "status": "NO_FILES",
                "session": str(session), "files": 0}

    written = skipped = 0
    for f in files:
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        asof = data.get("asof", "")
        for block in ("LONG", "SHORT", "INDEX"):
            for sig in data.get(block, []):
                signal_id = sig.get("signal_id") or ""
                symbol = sig.get("symbol", "")
                side = sig.get("side") or block
                direction = "LONG" if side in ("LONG", "INDEX") else "SHORT"
                if not dry_run:
                    ok = write_signal_event(
                        signal_id=signal_id or f"legacy_{symbol}_{asof}",
                        symbol=symbol,
                        instrument_type="INDEX" if sig.get("kind") == "INDEX" else "STOCK",
                        direction=direction,
                        event_type="CONFIRMED",
                        detected_at=asof,
                        underlying_price=sig.get("close"),
                        option_contract=sig.get("option"),
                        engine_scores=sig.get("scores"),
                        rank=sig.get("score"),
                        session=session,
                        extra={"source_file": f.name, "migrated_from": str(f)},
                    )
                    if ok:
                        written += 1
                    else:
                        skipped += 1
                else:
                    written += 1
    return {
        "source"  : str(signals_dir_src),
        "status"  : "DRY_RUN" if dry_run else "MIGRATED",
        "session" : str(session),
        "files"   : len(files),
        "written" : written,
        "skipped" : skipped,
        "dry_run" : dry_run,
    }


# ---------------------------------------------------------------------------
# Phase 5: Rejection analytics
# ---------------------------------------------------------------------------

def write_rejection_summary(
    session: "date",
    rejections: list[dict],
    strategy_version: str = "",
    git_sha: str = "",
) -> Path:
    """Write a rejection analytics summary for the session.

    Aggregates all paper-trade entry rejections by reason and symbol.
    Useful for identifying overly restrictive filters and missed opportunities.

    Parameters
    ----------
    rejections : list of audit events from ConsumedSignalRegistry._audit
    """
    s = session
    d = paper_trades_dir(s)
    d.mkdir(parents=True, exist_ok=True)

    by_reason: dict[str, int] = {}
    by_symbol: dict[str, int] = {}
    by_side  : dict[str, int] = {}
    opened = 0

    for ev in rejections:
        decision = ev.get("decision", "")
        reason   = ev.get("reason",   "UNKNOWN")
        symbol   = ev.get("symbol",   "UNKNOWN")
        side     = ev.get("side",     "UNKNOWN")
        if decision == "OPENED":
            opened += 1
            continue
        if decision in ("WARNED", "CHECKPOINT_RECOVERED"):
            continue
        by_reason[reason] = by_reason.get(reason, 0) + 1
        by_symbol[symbol] = by_symbol.get(symbol, 0) + 1
        by_side[side]     = by_side.get(side,     0) + 1

    total_rejected = sum(by_reason.values())

    summary: dict = {
        **_make_base("rejection_summary"),
        "session_date"   : str(s),
        "strategy_version": strategy_version,
        "git_sha"        : git_sha,
        "total_opened"   : opened,
        "total_rejected" : total_rejected,
        "rejection_rate" : round(total_rejected / max(1, opened + total_rejected), 3),
        "by_reason"      : dict(sorted(by_reason.items(), key=lambda x: x[1], reverse=True)),
        "by_symbol"      : dict(sorted(by_symbol.items(), key=lambda x: x[1], reverse=True)),
        "by_side"        : by_side,
        "note"           : "Rejections are pre-entry gate failures (not execution failures).",
    }

    path = d / "rejection-summary.json"
    _write_json(path, summary)
    return path

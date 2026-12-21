"""Local, read-only dashboard server for QuantEdge.

Serves the React frontend build and provides a comprehensive REST API
for the trading dashboard. Makes no Dhan API calls and holds no credentials.

Usage:
    python -m quantedge.dashboard            # http://127.0.0.1:8080
    python -m quantedge.dashboard --port 9090
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import pandas as pd
import re
import sys
import threading
import time
from datetime import datetime, date as _date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
LOG_FILE = ROOT / "logs" / "quantedge.log"
HTML_FILE = Path(__file__).resolve().parent / "dashboard.html"
REPORTS_ROOT = ROOT / "reports"
BACKTEST_ROOT = ROOT / "backtesting"
# React build output — served when it exists
REACT_BUILD_DIR = ROOT / "dashboard" / "dist"
IST = ZoneInfo("Asia/Kolkata")
_FILE_RE = re.compile(r"signals_(\d{8})_(\d{4}|\d{6})\.json$")

# ---------------------------------------------------------------------------
# build_state() cache — avoids re-scanning 1000s of files on every HTTP request
# Invalidated when paper_trades.json or live_state.json changes (mtime), or after
# _STATE_TTL_S seconds have elapsed since the last build.
# ---------------------------------------------------------------------------
_BUILD_STATE_CACHE: dict = {}   # "state" -> (result, monotonic_ts, (pt_mtime, ls_mtime))
_BUILD_STATE_LOCK = threading.Lock()
_STATE_TTL_S: float = 2.0      # Always rebuild after 2 s even if files haven't changed

# ---------------------------------------------------------------------------
# most_active_options() cache — option chains take ~7-14 s to fetch.
# A background thread refreshes the data; the GET endpoint always returns instantly.
# ---------------------------------------------------------------------------
_MOST_ACTIVE_CACHE: dict = {}     # keys: "data" (payload dict), "ts" (monotonic float), "refreshing", "error"
_MOST_ACTIVE_LOCK  = threading.Lock()
_MOST_ACTIVE_TTL_S: float = 180.0  # seconds between background refreshes


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def journal_stats(rows: list[dict]) -> dict:
    """Uses net R (after exit spread + charges) and rupees at the fixed risk budget when the journal has them."""
    filled = [r for r in rows if r.get("outcome") not in ("NO FILL", "NO DATA", "SKIP", None, "")]
    if not filled:
        return {"picks": len(rows), "filled": 0}
    r = [float(x["net_r"]) if x.get("net_r") not in (None, "") else float(x["pnl_r"]) for x in filled]
    rupees = [float(x["pnl_budget"]) if x.get("pnl_budget") not in (None, "") else float(x["pnl_rupees"])
              for x in filled]
    wins, losses = [v for v in r if v > 0], [v for v in r if v < 0]
    return {"picks": len(rows), "filled": len(filled), "win_rate": len(wins) / len(filled),
            "avg_r": sum(r) / len(r), "total_r": sum(r),
            "profit_factor": (sum(wins) / -sum(losses)) if losses else None, "net_rupees": sum(rupees)}


def build_state(out_dir: Path = OUT_DIR, log_file: Path = LOG_FILE, now: datetime | None = None) -> dict:
    now = now or datetime.now(IST)

    # ── Cache check (mtime + TTL) ─────────────────────────────────────────────
    def _cache_key() -> tuple:
        """Key based on modification times of the two files that change most often."""
        try:
            pt = (out_dir / "paper_trades.json").stat().st_mtime if (out_dir / "paper_trades.json").exists() else 0.0
            ls = (out_dir / "live_state.json").stat().st_mtime  if (out_dir / "live_state.json").exists()  else 0.0
            return (pt, ls)
        except OSError:
            return (0.0, 0.0)

    ck = _cache_key()
    with _BUILD_STATE_LOCK:
        cached = _BUILD_STATE_CACHE.get(str(out_dir))
        if cached is not None:
            result, ts, prev_ck = cached
            if time.monotonic() - ts < _STATE_TTL_S and ck == prev_ck:
                return result

    # ── Efficient signal file discovery (day-by-day, never scans full history) ─
    # Try today first, then work backwards up to 7 calendar days so we always
    # surface the most recent session even after a weekend or holiday.
    # Fallback: if still no files found (e.g. replaying old signal dirs in tests),
    # do a full glob to catch any date.
    latest_file: Path | None = None
    day_compact: str | None = None
    for days_ago in range(7):
        d = (now - timedelta(days=days_ago)).strftime("%Y%m%d")
        day_files = sorted(
            (p for p in out_dir.glob(f"signals_{d}*.json") if _FILE_RE.search(p.name)),
            key=lambda p: p.name,
        )
        if day_files:
            latest_file = day_files[-1]
            day_compact = d
            break

    # Fallback: full glob across all dates (handles replays and test dirs with old dates)
    if latest_file is None:
        all_files = sorted(
            (p for p in out_dir.glob("signals_*.json") if _FILE_RE.search(p.name)),
            key=lambda p: p.name,
        )
        if all_files:
            latest_file = all_files[-1]
            day_compact = _FILE_RE.search(latest_file.name).group(1)

    # Files for the same session day (used to build intra-day history).
    files: list[Path] = []
    if day_compact:
        files = sorted(
            (p for p in out_dir.glob(f"signals_{day_compact}*.json") if _FILE_RE.search(p.name)),
            key=lambda p: p.name,
        )

    state: dict = {"now": now.strftime("%Y-%m-%d %H:%M:%S"), "has_data": bool(latest_file), "history": [],
                   "LONG": [], "SHORT": [], "INDEX": [], "index_watch": [], "mood": None, "dropped": {},
                   "recent": [], "engine": None}
    if latest_file:
        latest = _read_json(latest_file) or {}
        day = day_compact  # type: ignore[assignment]
        asof = latest.get("asof", "")
        state.update({"asof": asof, "day": f"{day[:4]}-{day[4:6]}-{day[6:]}", "mood": latest.get("mood"),
                      "LONG": latest.get("LONG", []), "SHORT": latest.get("SHORT", []),
                      "dropped": latest.get("no_option_reason", {}), "options_enabled": latest.get("options_enabled", True),
                      "usable": latest.get("usable"), "scanned": latest.get("scanned")})
        # the live engine rewrites live_state.json every poll; prefer it while it is the newest source
        live = out_dir / "live_state.json"
        if live.exists() and live.stat().st_mtime >= latest_file.stat().st_mtime:
            lj = _read_json(live)
            if lj and lj.get("asof", "")[:10] == state["day"]:
                latest, asof = lj, lj.get("asof", "")
                # Forward every useful field from live_state.json so the dashboard
                # health panel, coverage pill, and feed status have real data.
                state.update({
                    "asof"               : asof,
                    "mood"               : lj.get("mood"),
                    "LONG"               : lj.get("LONG", []),
                    "SHORT"              : lj.get("SHORT", []),
                    "dropped"            : lj.get("no_option_reason", {}),
                    # Legacy coverage fields (kept for backward compat)
                    "usable"             : lj.get("usable"),
                    "scanned"            : lj.get("scanned"),
                    # Phase E: detailed coverage metrics
                    "universe_size"      : lj.get("universe_size"),
                    "last_poll_received" : lj.get("last_poll_received"),
                    "last_poll_usable"   : lj.get("last_poll_usable"),
                    "ctx_loaded"         : lj.get("ctx_loaded"),
                    # Phase E/C: feed health and latency
                    "feed_health"        : lj.get("feed_health"),
                    "feed_age_s"         : lj.get("feed_age_s"),
                    "feed_mode"          : lj.get("feed_mode"),
                    # Scan performance stats
                    "stats"              : lj.get("stats"),
                    "candle_queue"       : lj.get("candle_queue"),
                })
        state["INDEX"] = latest.get("INDEX", [])
        state["index_watch"] = latest.get("index_watch", [])
        state["engine"] = latest.get("engine", "candle")
        state["recent"] = latest.get("recent", [])
        age = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                age = (now.replace(tzinfo=None) - datetime.strptime(asof, fmt)).total_seconds() / 60
                break
            except ValueError:
                pass
        state["age_min"] = age
        prev_key = None
        for p in files:  # already filtered to the same session day
            j = _read_json(p) or {}
            m = j.get("mood") or {}
            hhmm = _FILE_RE.search(p.name).group(2)
            row = {"time": hhmm[:2] + ":" + hhmm[2:4] + (":" + hhmm[4:] if len(hhmm) == 6 else ""),
                   "mood": m.get("label"), "mood_score": m.get("score"),
                   "LONG": [x["symbol"] for x in j.get("LONG", [])],
                   "SHORT": [x["symbol"] for x in j.get("SHORT", [])],
                   "INDEX": [x["symbol"] + " " + x.get("side", "") for x in j.get("INDEX", [])]}
            key = (row["mood"], tuple(row["LONG"]), tuple(row["SHORT"]), tuple(row["INDEX"]))
            if key != prev_key:                       # live heartbeat files repeat; keep only changes
                state["history"].append(row)
            prev_key = key
    rows: list[dict] = []
    jp = out_dir / "journal.csv"
    if jp.exists():
        try:
            with jp.open() as f:
                rows = list(csv.DictReader(f))
        except OSError:
            rows = []
    today = state.get("day")
    state["journal"] = {"today": [r for r in rows if r["date"] == today], "stats": journal_stats(rows),
                        "stats_today": journal_stats([r for r in rows if r["date"] == today])}

    # ── paper trader state ────────────────────────────────────────────────────────
    # Read paper_trades.json once; _read_json returns None on missing/corrupt file.
    paper_path = out_dir / "paper_trades.json"
    state["paper"] = _read_json(paper_path)
    # paper journal stats — today filter: use state["day"] if set, else today's date
    pj_path = out_dir / "paper_journal.csv"
    state["paper_journal"] = []
    if pj_path.exists():
        try:
            with pj_path.open() as f:
                pj_rows = list(csv.DictReader(f))
            today_key = state.get("day") or now.strftime("%Y-%m-%d")
            state["paper_journal"] = [r for r in pj_rows if r.get("date") == today_key]
        except OSError:
            pass
    # ─────────────────────────────────────────────────────────────────────────────

    # ── Log tail (seek-based — never loads the full log file into memory) ────────
    state["log_tail"] = _tail_log(log_file, 40)

    # ── Store in cache ────────────────────────────────────────────────────────
    with _BUILD_STATE_LOCK:
        _BUILD_STATE_CACHE[str(out_dir)] = (state, time.monotonic(), ck)

    return state


# ---------------------------------------------------------------------------
# API helper functions
# ---------------------------------------------------------------------------

def _market_status() -> str:
    now = datetime.now(IST)
    t = now.hour * 60 + now.minute
    if now.weekday() >= 5:
        return "CLOSED_WEEKEND"
    if t < 9 * 60:
        return "PRE_MARKET"
    if t < 9 * 60 + 15:
        return "PRE_OPEN"
    if t <= 15 * 60 + 30:
        return "OPEN"
    return "CLOSED"


def _mime(ext: str) -> str:
    return {
        ".html": "text/html; charset=utf-8", ".js": "application/javascript",
        ".css": "text/css", ".json": "application/json", ".ico": "image/x-icon",
        ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2",
    }.get(ext, "application/octet-stream")


def _tail_log(log_file: Path, n: int = 40) -> list[str]:
    """Return the last *n* lines from *log_file* without loading it into memory.

    Reads at most 32 KB from the end of the file — far cheaper than the
    previous ``read_text().splitlines()[-n:]`` which loaded the whole file
    (1.9 GB on this system) for every dashboard request.

    Lines that contain credential references (access_token, bearer strings,
    client secrets) are replaced with a generic redaction marker so that
    private credentials can never leak into the dashboard response.
    """
    _CRED_RE = re.compile(
        r'(access.?token|bearer\s*[=:\s]|authorization\s*[=:]|dhan_access_token'
        r'|client.?secret|api.?key\s*[=:]|password\s*[=:]|token\s*[=:\s]")',
        re.IGNORECASE,
    )

    def _redact(line: str) -> str:
        if _CRED_RE.search(line):
            return "[log line redacted — credential reference]"
        return line

    try:
        file_size = log_file.stat().st_size
        if file_size == 0:
            return []
        chunk = min(file_size, 32 * 1024)  # 32 KB is plenty for 40 log lines
        with log_file.open("rb") as f:
            f.seek(-chunk, 2)              # seek to `chunk` bytes before EOF
            data = f.read()
        raw_lines = data.decode("utf-8", errors="replace").splitlines()[-n:]
        return [_redact(line) for line in raw_lines]
    except OSError:
        return []


def _read_paper_journal(out_dir: Path, session_str: str | None) -> list[dict]:
    path = out_dir / "paper_journal.csv"
    if not path.exists():
        return []
    # Numeric fields the UI calls .toFixed() on — coerce from CSV strings to float
    _NUMERIC = {
        "entry_px", "exit_px", "entry_fill", "exit_fill", "entry_ask_recorded",
        "lot_size", "cost_rs", "profit_target_px", "stop_px", "max_risk_rs",
        "gross_pnl_rs", "pnl_rs", "trade_costs_rs", "net_pnl_rs",
        "risk_breach_rs", "planned_risk_rs", "planned_net_risk_rs",
        "estimated_entry_costs_rs", "risk_budget_rs", "signal_stop_px",
        "risk_cap_stop_px", "n_lots", "trail_count", "locked_pnl_rs",
        "rank", "rvol", "spread_pct", "running_pnl_rs", "running_capital",
        "is_index_trade",
    }
    _BOOL = {"is_index_trade", "trail_activated"}
    try:
        with path.open() as f:
            rows = list(csv.DictReader(f))
        if session_str:
            rows = [r for r in rows if r.get("date") == session_str]
        # Coerce numeric/bool fields so the React UI can call .toFixed() safely
        coerced: list[dict] = []
        for row in rows:
            out_row: dict = {}
            for k, v in row.items():
                if k in _NUMERIC and v not in (None, ""):
                    try:
                        out_row[k] = float(v)
                    except (ValueError, TypeError):
                        out_row[k] = v
                elif k == "trail_activated":
                    out_row[k] = v in ("1", "True", "true")
                else:
                    out_row[k] = v
            coerced.append(out_row)
        return coerced
    except (OSError, csv.Error):
        return []

# Phase 16: removed duplicate `import re as _re` (re already imported at module top)

def _read_signal_history(out_dir: Path, session_str: str) -> dict:
    # M-8: validate session_str before using in glob to prevent glob-injection attacks
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", session_str or ""):
        return {"session_date": session_str, "file_count": 0, "history": [],
                "error": "invalid date format — expected YYYY-MM-DD"}
    day_compact = session_str.replace("-", "")
    files = sorted(
        (p for p in out_dir.glob(f"signals_{day_compact}*.json") if _FILE_RE.search(p.name)),
        key=lambda p: p.name,
    )
    history = []
    for f in files:
        j = _read_json(f) or {}
        hhmm = _FILE_RE.search(f.name).group(2)
        t = f"{hhmm[:2]}:{hhmm[2:4]}"
        history.append({"time": t, "asof": j.get("asof"), "mood": j.get("mood"),
                        "LONG": j.get("LONG", []), "SHORT": j.get("SHORT", []),
                        "INDEX": j.get("INDEX", [])})
    return {"session_date": session_str, "file_count": len(files), "history": history}


def _read_jsonl_report(
    reports_root: Path, category: str, session_str: str | None, filename: str
) -> dict:
    if not session_str:
        session_str = datetime.now(IST).strftime("%Y-%m-%d")
    try:
        d = _date.fromisoformat(session_str)
    except (ValueError, TypeError):
        return {"error": f"Invalid date: {session_str}", "events": []}
    path = (reports_root / category
            / f"{d.year:04d}" / f"{d.month:02d}" / str(d) / filename)
    events: list[dict] = []
    if path.exists():
        try:
            with path.open() as f:
                for line in f:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    return {"session_date": session_str, "source": str(path),
            "count": len(events), "events": events}


def _list_daily_reports() -> dict:
    if not REPORTS_ROOT.exists():
        return {"reports": []}
    reports = []
    daily_dir = REPORTS_ROOT / "daily"
    if daily_dir.exists():
        for p in sorted(daily_dir.rglob("daily-report.json"), reverse=True):
            try:
                data = json.loads(p.read_text())
                reports.append({
                    "session_date": data.get("session_date"),
                    "total_trades": data.get("total_trades"),
                    "daily_net_pnl_rs": data.get("daily_net_pnl_rs"),
                    "win_rate": data.get("win_rate"),
                    "path": str(p.relative_to(REPORTS_ROOT)),
                })
            except (OSError, ValueError):
                pass
    return {"total": len(reports), "reports": reports[:90]}


def _read_daily_report(session_str: str) -> dict | None:
    try:
        d = _date.fromisoformat(session_str)
    except (ValueError, TypeError):
        return None
    path = (REPORTS_ROOT / "daily"
            / f"{d.year:04d}" / f"{d.month:02d}" / str(d) / "daily-report.json")
    return _read_json(path)


def _find_backtest_run(run_id: str) -> dict | None:
    if not BACKTEST_ROOT.exists():
        return None
    for manifest_path in BACKTEST_ROOT.rglob("manifest.json"):
        try:
            m = json.loads(manifest_path.read_text())
            if m.get("run_id") == run_id:
                run_dir = manifest_path.parent
                result: dict = {"manifest": m}
                for name in ("metrics.json", "configuration.json",
                             "walk-forward.json", "data-quality.json"):
                    p = run_dir / name
                    if p.exists():
                        result[name.replace(".json", "").replace("-", "_")] = _read_json(p)
                return result
        except (OSError, ValueError):
            pass
    return None


def _to_csv(rows: list[dict]) -> str:
    if not rows:
        return ""
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()), extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def _buy_score(row: dict) -> int:
    """Score an option row (from most_active_options DataFrame) for buy potential.

    Criteria (total 100 pts):
      spread_sc  (0-30): tight bid-ask spread → cheap to enter/exit
      oi_sc      (0-25): OI building → conviction by market participants
      delta_sc   (0-20): |delta − 0.5| small → near-ATM, best leverage balance
      iv_sc      (0-15): moderate IV 8-22% → not overpaying for premium
      vol_sc     (0-10): high volume → liquid enough to exit quickly
    """
    # 1. Spread quality
    sp = row.get("spread_pct")
    if sp is None:
        spread_sc = 10  # no bid/ask data: neutral
    elif sp <= 0.5:
        spread_sc = 30
    elif sp <= 1.0:
        spread_sc = 24
    elif sp <= 1.5:
        spread_sc = 18
    elif sp <= 2.5:
        spread_sc = 10
    else:
        spread_sc = 0

    # 2. OI buildup
    oi_pct = float(row.get("oi_change_pct") or 0)
    if oi_pct > 50:
        oi_sc = 25
    elif oi_pct > 20:
        oi_sc = 18
    elif oi_pct > 5:
        oi_sc = 12
    elif oi_pct > 0:
        oi_sc = 8
    else:
        oi_sc = 0

    # 3. Delta near ATM (absolute delta; both CE and PE delta magnitudes work here)
    d = abs(float(row.get("delta") or 0))
    gap = abs(d - 0.5)
    if gap < 0.10:
        delta_sc = 20
    elif gap < 0.20:
        delta_sc = 15
    elif gap < 0.30:
        delta_sc = 8
    else:
        delta_sc = 0

    # 4. IV — 8-22% is the sweet spot for buying NSE index options
    iv = float(row.get("iv") or 0)
    if 8 <= iv <= 22:
        iv_sc = 15
    elif 22 < iv <= 30:
        iv_sc = 8
    elif 30 < iv <= 40:
        iv_sc = 4
    else:
        iv_sc = 0

    # 5. Volume (raw option lots — NSE options trade in very large numbers)
    vol = float(row.get("volume") or 0)
    if vol >= 500_000:
        vol_sc = 10
    elif vol >= 50_000:
        vol_sc = 7
    elif vol >= 10_000:
        vol_sc = 3
    else:
        vol_sc = 0

    return spread_sc + oi_sc + delta_sc + iv_sc + vol_sc


def _refresh_most_active_bg() -> None:
    """Background thread: fetch NIFTY + BANKNIFTY option chains, score rows, update cache."""
    client_id    = os.getenv("DHAN_CLIENT_ID", "")
    access_token = os.getenv("DHAN_ACCESS_TOKEN", "")
    if not client_id or not access_token:
        with _MOST_ACTIVE_LOCK:
            _MOST_ACTIVE_CACHE["refreshing"] = False
            _MOST_ACTIVE_CACHE["error"] = "credentials not configured"
        return
    try:
        from .dhan_client import DhanClient  # lazy import — keep module level import-free
        client = DhanClient(client_id, access_token)
        # ── Indices: always fetch (expiry_list selects nearest weekly) ─────
        index_underlyings: list[dict] = [
            {"id": "13",  "seg": "IDX_I", "name": "NIFTY"},
            {"id": "25",  "seg": "IDX_I", "name": "BANKNIFTY"},
            {"id": "27",  "seg": "IDX_I", "name": "FINNIFTY"},
        ]
        # ── F&O stocks: rank ALL ~218 universe stocks by futures volume,
        # then take the top 35. This ensures newer stocks like SWIGGY, ZOMATO,
        # PAYTM etc. appear whenever they are being actively traded — no
        # hardcoded symbol list needed.
        stock_underlyings: list[dict] = []
        try:
            from .universe import stock_entries, load_master
            from datetime import date as _date
            _all_stocks = stock_entries(load_master(_date.today()), _date.today())
            # One batch quote call ranks all futures by today's volume (< 1 s)
            _fut_ids = [int(_s.fut_security_id) for _s in _all_stocks if _s.fut_security_id]
            _fut_vol: dict[str, float] = {}
            try:
                _fno_data = (client.quote({"NSE_FNO": _fut_ids}).get("NSE_FNO") or {})
                for _s in _all_stocks:
                    _fut_vol[_s.symbol] = float(
                        (_fno_data.get(str(_s.fut_security_id)) or {}).get("volume") or 0
                    )
            except Exception:
                pass  # zero-volume ordering → alphabetical fallback
            _top_stocks = sorted(
                _all_stocks, key=lambda _s: _fut_vol.get(_s.symbol, 0), reverse=True
            )[:35]
            stock_underlyings = [
                {
                    "id":     _s.eq_security_id,
                    "seg":    _s.under_seg,              # "NSE_EQ"
                    "name":   _s.symbol,
                    "expiry": _s.fut_expiry.isoformat(),  # pre-computed — skips expiry_list()
                }
                for _s in _top_stocks
            ]
        except Exception:
            pass  # fall back to indices-only if universe load fails
        underlyings = index_underlyings + stock_underlyings
        df = client.most_active_options(underlyings, top_n=150, sort_by="oi")
        rows: list[dict] = []
        if not df.empty:
            rows = df.to_dict(orient="records")
            for row in rows:
                row["buy_score"] = _buy_score(row)
                # Serialise float NaN safely for JSON
                for k, v in list(row.items()):
                    try:
                        if v != v:  # NaN check
                            row[k] = None
                    except TypeError:
                        pass
            rows.sort(key=lambda r: (r["buy_score"], r.get("oi") or 0), reverse=True)
            rows = rows[:10]
            # ── TITAN Order Flow Momentum signals for each option ─────────
            from .titan import titan_signal as _titan_signal  # lazy import
            now_ist    = datetime.now(IST)
            sess_start = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
            # Only fetch intraday data during active market session (Mon-Fri 09:15-15:30 IST)
            _mmin        = now_ist.hour * 60 + now_ist.minute
            market_open  = now_ist.weekday() < 5 and (9 * 60 + 15) <= _mmin <= (15 * 60 + 30)
            for row in rows:
                sec_id = row.get("security_id")
                undly  = row.get("underlying", "")
                # NIFTY / BANKNIFTY / FINNIFTY / MIDCPNIFTY are index options
                instr  = "OPTIDX" if undly in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY") else "OPTSTK"
                tr: dict = {
                    "signal": "MARKET_CLOSED" if not market_open else "NO_DATA",
                    "bull_score": 0, "bear_score": 0,
                    "buy_signal": False, "strong_buy": False, "early_buy": False,
                    "details": {},
                }
                if market_open and sec_id and int(sec_id) > 0:
                    try:
                        df_opt = client.intraday(
                            security_id=str(sec_id),
                            segment="NSE_FNO",
                            instrument=instr,
                            interval_min=5,
                            start=sess_start,
                            end=now_ist,
                            oi=False,
                        )
                        if not df_opt.empty and len(df_opt) >= 15:
                            tr = _titan_signal(df_opt)
                    except Exception as _exc:
                        tr["signal"] = f"ERR:{str(_exc)[:35]}"
                row["titan_signal"]     = tr["signal"]
                row["titan_bull_score"] = tr["bull_score"]
                row["titan_bear_score"] = tr["bear_score"]
                row["titan_strong_buy"] = tr.get("strong_buy", False)
                row["titan_early_buy"]  = tr.get("early_buy", False)
                # Drop any NaN from details before JSON serialisation
                row["titan_details"]    = {
                    k: v for k, v in tr.get("details", {}).items()
                    if not (isinstance(v, float) and v != v)
                }
            # Re-sort: strongest TITAN signal first, then by buy_score
            _sig_rank = {
                "STRONG_BUY": 5, "BUY": 4, "EARLY_BUY": 3,
                "NEUTRAL": 2, "SELL": 1,
            }
            rows.sort(
                key=lambda r: (_sig_rank.get(r["titan_signal"], 0), r["buy_score"]),
                reverse=True,
            )
        result: dict = {
            "rows":    rows,
            "asof":    datetime.now(IST).strftime("%H:%M:%S"),
            "loading": False,
        }
        with _MOST_ACTIVE_LOCK:
            _MOST_ACTIVE_CACHE["data"]       = result
            _MOST_ACTIVE_CACHE["ts"]         = time.monotonic()
            _MOST_ACTIVE_CACHE["refreshing"] = False
            _MOST_ACTIVE_CACHE.pop("error", None)
    except Exception as exc:
        with _MOST_ACTIVE_LOCK:
            _MOST_ACTIVE_CACHE["refreshing"] = False
            _MOST_ACTIVE_CACHE["error"]      = str(exc)


_FALLBACK_HTML = b"""<!doctype html>
<html><head><meta charset=utf-8><title>QuantEdge Dashboard</title>
<style>body{background:#0e1116;color:#e6edf3;font-family:sans-serif;padding:40px}
h1{color:#58a6ff}code{color:#2ea043}a{color:#58a6ff}</style></head>
<body><h1>QuantEdge Dashboard</h1>
<p>API: <a href="/api/v1/overview">/api/v1/overview</a></p>
<p>React build not found. Run <code>cd dashboard &amp;&amp; npm run build</code>.</p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    out_dir: Path = OUT_DIR
    log_file: Path = LOG_FILE

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass   # client closed the connection before we finished — not an error

    def _send_json(self, code: int, data: Any) -> None:
        body = json.dumps(data, default=str).encode()
        self._send(code, body, "application/json")

    def _send_error(self, code: int, message: str) -> None:
        self._send_json(code, {"error": message, "code": code})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        # ── Legacy endpoints (backward compat) ───────────────────────────────
        if path in ("/", "/index.html"):
            self._serve_frontend()
            return
        if path == "/api/state":
            self._send_json(200, build_state(self.out_dir, self.log_file))
            return

        # ── SSE event stream ──────────────────────────────────────────────────
        if path == "/api/events":
            self._handle_sse(params)
            return

        # ── New v1 API ────────────────────────────────────────────────────────
        if path.startswith("/api/v1/"):
            self._handle_v1(path[8:], params)
            return

        # ── Static assets (React build or fallback HTML) ─────────────────────
        if path.startswith("/assets/") and REACT_BUILD_DIR.exists():
            asset = REACT_BUILD_DIR / path.lstrip("/")
            if asset.exists() and asset.is_file():
                ctype = _mime(asset.suffix)
                self._send(200, asset.read_bytes(), ctype)
                return

        self._send_error(404, f"Not found: {path}")

    def _serve_frontend(self) -> None:
        """Serve React build if available, else fall back to legacy dashboard.html."""
        react_index = REACT_BUILD_DIR / "index.html"
        if react_index.exists():
            self._send(200, react_index.read_bytes(), "text/html; charset=utf-8")
        elif HTML_FILE.exists():
            self._send(200, HTML_FILE.read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(200, _FALLBACK_HTML, "text/html; charset=utf-8")

    def _handle_sse(self, params: dict) -> None:
        """Server-Sent Events endpoint: streams incremental state updates.

        Clients subscribe once and receive a stream of JSON events:
            event: overview
            data: {...}

            event: paper
            data: {...}

            event: ping
            data: {"ts": "..."}

        The stream sends one full snapshot on connect, then diffs every 5 seconds
        based on file modification times. Clients use EventSource(); if the browser
        does not support SSE or the connection drops, the React hook falls back to
        REST polling automatically.
        """
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            out = self.out_dir
            last_state_mtime: float = 0.0
            last_paper_mtime: float = 0.0
            last_live_mtime:  float = 0.0   # M-7: local variable, not instance attr
            tick = 0

            def _send_event(event: str, data: dict) -> None:
                payload = json.dumps(data, default=str)
                msg = f"event: {event}\ndata: {payload}\n\n"
                self.wfile.write(msg.encode())
                self.wfile.flush()

            while True:
                tick += 1
                # Ping every 15 seconds to keep the connection alive
                if tick % 3 == 0:
                    _send_event("ping", {"ts": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")})

                # Send overview only when live_state.json or signals files change
                state_file = out / "live_state.json"
                new_mtime = state_file.stat().st_mtime if state_file.exists() else 0.0
                if new_mtime != last_state_mtime or tick == 1:
                    last_state_mtime = new_mtime
                    state = build_state(out, self.log_file)
                    _send_event("overview", {
                        "asof"        : state.get("asof"),
                        "session_date": state.get("day"),
                        "market_status": _market_status(),
                        "feed_mode"   : state.get("feed_mode", "unknown"),
                        "feed_age_s"  : state.get("feed_age_s"),
                        "mood"        : state.get("mood"),
                        "LONG"        : state.get("LONG", []),
                        "SHORT"       : state.get("SHORT", []),
                        "INDEX"       : state.get("INDEX", []),
                        "usable"      : state.get("usable"),
                        "universe_size": state.get("universe_size"),
                        "stats"       : state.get("stats"),
                    })

                # Send paper state only when paper_trades.json changes
                paper_file = out / "paper_trades.json"
                p_mtime = paper_file.stat().st_mtime if paper_file.exists() else 0.0
                if p_mtime != last_paper_mtime or tick == 1:
                    last_paper_mtime = p_mtime
                    paper = _read_json(paper_file) or {}
                    _send_event("paper", {
                        "asof"              : paper.get("asof"),
                        "daily_net_pnl_rs"  : paper.get("daily_net_pnl_rs"),
                        "total_equity_rs"   : paper.get("total_equity_rs"),
                        "available_capital" : paper.get("available_capital"),
                        "daily_limit_active": paper.get("daily_limit_active", False),
                        "open_positions"    : paper.get("open_positions", []),
                        "total_trades"      : paper.get("total_trades", 0),
                        "wins"              : paper.get("wins", 0),
                        "losses"            : paper.get("losses", 0),
                        "signal_dedup"      : paper.get("signal_dedup"),
                        "reconciliation_status": paper.get("reconciliation_status"),
                    })

                # ── Live trading state SSE event ──────────────────────────────
                live_state_file = out / "live_trading_state.json"
                lv_mtime = live_state_file.stat().st_mtime if live_state_file.exists() else 0.0
                if lv_mtime != last_live_mtime or tick == 1:   # M-7: use local variable
                    last_live_mtime = lv_mtime
                    lv = _read_json(live_state_file) or {}
                    if lv:
                        risk = lv.get("risk_summary") or {}
                        _send_event("live", {
                            "status"                 : lv.get("status", "DISABLED"),
                            "emergency_stop"         : lv.get("emergency_stop", False),
                            "reconciliation_blocked" : lv.get("reconciliation_blocked", False),
                            "open_positions_count"   : lv.get("open_positions_count", 0),
                            "daily_realized_pnl_rs"  : risk.get("daily_realized_pnl_rs"),
                            "daily_unrealized_pnl_rs": risk.get("daily_unrealized_pnl_rs"),
                            "daily_total_pnl_rs"     : risk.get("daily_total_pnl_rs"),
                            "daily_limit_active"     : risk.get("daily_limit_active", False),
                            "funds"                  : lv.get("funds", {}),
                        })
                # ─────────────────────────────────────────────────────────────

                time.sleep(5)

        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client disconnected — this is normal, just stop the stream
            pass

    def _handle_v1(self, endpoint: str, params: dict) -> None:
        """Route /api/v1/<endpoint> requests."""
        out = self.out_dir

        # ── Overview ──────────────────────────────────────────────────────────
        if endpoint == "overview":
            state = build_state(out, self.log_file)
            paper = state.get("paper") or {}
            # Phase 14: derive engine readiness from available state
            feed_age = state.get("feed_age_s")
            asof = state.get("asof")
            is_today_data = _is_today(asof)
            daily_limit_active = paper.get("daily_limit_active", False)
            if not is_today_data:
                readiness = "DATA_WARMING"
            elif daily_limit_active:
                readiness = "DAILY_LIMIT_ACTIVE"
            elif feed_age is not None and feed_age > 60:
                readiness = "FEED_STALE"
            elif paper.get("available_capital") is not None:
                readiness = "PAPER_READY"
            else:
                readiness = "WARMING"
            self._send_json(200, {
                "asof"           : asof,
                "session_date"   : state.get("day"),
                "market_status"  : _market_status(),
                "feed_mode"      : state.get("feed_mode", "unknown"),
                "feed_age_s"     : feed_age,
                "mood"           : state.get("mood"),
                # Phase 14: engine readiness fields
                "readiness_state": readiness,
                "engine_ready"   : readiness in ("PAPER_READY",),
                "paper"          : {k: paper.get(k) for k in (
                    "starting_capital", "total_equity_rs", "available_capital",
                    "deployed_capital", "daily_net_pnl_rs", "net_realised_pnl_rs",
                    "unrealised_pnl_rs", "total_trades", "wins", "losses",
                    "win_rate_pct", "profit_factor", "daily_loss_limit_rs",
                    "daily_limit_active", "strategy_version", "git_sha",
                )},
                "open_positions" : paper.get("open_positions", []),
                "signal_dedup"   : paper.get("signal_dedup"),
                "universe_size"  : state.get("universe_size") if is_today_data else None,
                "ctx_loaded"     : state.get("ctx_loaded") if is_today_data else None,
                "usable"         : state.get("usable") if is_today_data else None,
                "scanned"        : state.get("scanned") if is_today_data else None,
            })

        # ── Market status ─────────────────────────────────────────────────────
        elif endpoint == "market/status":
            self._send_json(200, {
                "asof"         : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                "market_status": _market_status(),
                "ist_time"     : datetime.now(IST).strftime("%H:%M:%S"),
                "session_date" : datetime.now(IST).strftime("%Y-%m-%d"),
            })

        # ── Feed health ───────────────────────────────────────────────────────
        elif endpoint == "feed/health":
            state = build_state(out, self.log_file)
            self._send_json(200, {
                "asof"            : state.get("asof"),
                "feed_mode"       : state.get("feed_mode", "unknown"),
                "feed_age_s"      : state.get("feed_age_s"),
                "feed_health"     : state.get("feed_health"),
                # Only expose coverage counters when data is from today's session.
                # Stale data from previous sessions shows misleadingly small numbers
                # (e.g., 3/? when a test ran with --symbols on a prior day).
                "universe_size"   : state.get("universe_size") if _is_today(state.get("asof")) else None,
                "last_poll_received": state.get("last_poll_received") if _is_today(state.get("asof")) else None,
                "last_poll_usable": state.get("last_poll_usable") if _is_today(state.get("asof")) else None,
                "ctx_loaded"      : state.get("ctx_loaded") if _is_today(state.get("asof")) else None,
                "usable"          : state.get("usable") if _is_today(state.get("asof")) else None,
                "scanned"         : state.get("scanned") if _is_today(state.get("asof")) else None,
                "stats"           : state.get("stats"),
                "candle_queue"    : state.get("candle_queue"),
                "dropped"         : state.get("dropped", {}),
            })

        # ── Live signals ─────────────────────────────────────────────────────
        elif endpoint == "signals/live":
            state = build_state(out, self.log_file)
            direction = params.get("direction", [None])[0]
            symbol = (params.get("symbol", [None])[0] or "").upper()
            long_sigs  = state.get("LONG", [])
            short_sigs = state.get("SHORT", [])
            index_sigs = state.get("INDEX", [])
            if direction == "LONG":
                sigs = long_sigs
            elif direction == "SHORT":
                sigs = short_sigs
            elif direction == "INDEX":
                sigs = index_sigs
            else:
                sigs = long_sigs + short_sigs + index_sigs
            if symbol:
                sigs = [s for s in sigs if s.get("symbol", "").upper() == symbol]
            self._send_json(200, {
                "asof"    : state.get("asof"),
                "LONG"    : long_sigs,
                "SHORT"   : short_sigs,
                "INDEX"   : index_sigs,
                "signals" : sigs,
                "total"   : len(sigs),
                "mood"    : state.get("mood"),
                "recent"  : state.get("recent", []),
            })

        # ── Signal history ────────────────────────────────────────────────────
        elif endpoint == "signals/history":
            session_str = params.get("date", [None])[0]
            if not session_str:
                session_str = datetime.now(IST).strftime("%Y-%m-%d")
            self._send_json(200, _read_signal_history(out, session_str))

        # ── Paper trading summary ─────────────────────────────────────────────
        elif endpoint == "paper/summary":
            self._send_json(200, _read_json(out / "paper_trades.json") or {})

        # ── Open positions ────────────────────────────────────────────────────
        elif endpoint == "paper/positions/open":
            paper = _read_json(out / "paper_trades.json") or {}
            self._send_json(200, {
                "asof"           : paper.get("asof"),
                "open_positions" : paper.get("open_positions", []),
                "daily_net_pnl_rs": paper.get("daily_net_pnl_rs"),
                "deployed_capital": paper.get("deployed_capital"),
            })

        # ── Closed positions ──────────────────────────────────────────────────
        elif endpoint == "paper/positions/closed":
            page = int((params.get("page", ["1"])[0]) or 1)
            per_page = int((params.get("per_page", ["50"])[0]) or 50)
            closed = _read_paper_journal(out, params.get("date", [None])[0])
            total = len(closed)
            start = (page - 1) * per_page
            self._send_json(200, {
                "total"    : total,
                "page"     : page,
                "per_page" : per_page,
                "trades"   : closed[start: start + per_page],
            })

        # ── Trade detail ──────────────────────────────────────────────────────
        elif endpoint.startswith("paper/trades/"):
            trade_id = endpoint.split("/")[-1]
            closed = _read_paper_journal(out, None)
            trade = next((t for t in closed if t.get("trade_id") == trade_id), None)
            if trade:
                self._send_json(200, trade)
            else:
                self._send_error(404, f"Trade {trade_id} not found")

        # ── Entry decisions ───────────────────────────────────────────────────
        elif endpoint == "paper/entry-decisions":
            session_str = params.get("date", [None])[0]
            self._send_json(200, _read_jsonl_report(
                REPORTS_ROOT, "paper-trades", session_str, "entry-decisions.jsonl"))

        # ── Risk events ───────────────────────────────────────────────────────
        elif endpoint == "risk/events":
            session_str = params.get("date", [None])[0]
            self._send_json(200, _read_jsonl_report(
                REPORTS_ROOT, "paper-trades", session_str, "risk-events.jsonl"))

        # ── Risk status ───────────────────────────────────────────────────────
        elif endpoint == "risk/status":
            paper = _read_json(out / "paper_trades.json") or {}
            settings = paper.get("settings", {})
            # Compute aggregate open risk from open positions
            open_pos = paper.get("open_positions", [])
            aggregate_open_risk = sum(
                abs(float(p.get("planned_risk_rs") or 0))
                for p in open_pos
            )
            max_aggregate = float(settings.get("max_aggregate_risk_rs") or 3000)
            remaining_aggregate = max(0.0, max_aggregate - aggregate_open_risk)
            # Phase 14: compute number of risk slots still available
            max_risk_per_trade = float(settings.get("max_loss_per_trade_rs") or 1000)
            risk_slots_remaining = int(remaining_aggregate // max_risk_per_trade) if max_risk_per_trade > 0 else 0
            self._send_json(200, {
                "asof"                   : paper.get("asof"),
                "daily_net_pnl_rs"       : paper.get("daily_net_pnl_rs"),
                "daily_loss_limit_rs"    : settings.get("max_daily_loss_rs"),
                "daily_limit_active"     : paper.get("daily_limit_active", False),
                "remaining_daily_budget" : max(0.0, (settings.get("max_daily_loss_rs") or 5000)
                                               + (paper.get("daily_net_pnl_rs") or 0)),
                "open_positions"         : len(open_pos),
                "max_positions"          : settings.get("max_positions"),
                "max_risk_per_trade_rs"  : max_risk_per_trade,
                "index_budget_rs"        : settings.get("index_position_budget_rs"),
                "deployed_capital"       : paper.get("deployed_capital"),
                "available_capital"      : paper.get("available_capital"),
                # Phase 14: aggregate risk budget fields
                "aggregate_open_risk_rs" : aggregate_open_risk,
                "max_aggregate_risk_rs"  : max_aggregate,
                "remaining_aggregate_rs" : remaining_aggregate,
                "risk_slots_remaining"   : risk_slots_remaining,
                "signal_dedup"           : paper.get("signal_dedup"),
                "reconciliation_status"  : paper.get("reconciliation_status"),
                "settings"               : settings,
            })

        # ── Dedup audit ───────────────────────────────────────────────────────
        elif endpoint == "audit/deduplication":
            session_str = params.get("date", [None])[0]
            self._send_json(200, _read_jsonl_report(
                REPORTS_ROOT, "audit", session_str, "deduplication.jsonl"))

        # ── Daily reports list ────────────────────────────────────────────────
        elif endpoint == "reports/list":
            self._send_json(200, _list_daily_reports())

        # ── Daily report ──────────────────────────────────────────────────────
        elif endpoint == "reports/daily":
            session_str = params.get("date", [None])[0]
            if not session_str:
                session_str = datetime.now(IST).strftime("%Y-%m-%d")
            report = _read_daily_report(session_str)
            if report is None:
                # Generate on-the-fly from paper_trades.json
                paper = _read_json(out / "paper_trades.json") or {}
                self._send_json(200, {"generated": True, "paper_summary": paper,
                                      "session_date": session_str, "note": "No saved daily report"})
            else:
                self._send_json(200, report)

        # ── Report export ─────────────────────────────────────────────────────
        elif endpoint == "reports/export":
            fmt = params.get("format", ["json"])[0]
            session_str = params.get("date", [None])[0]
            closed = _read_paper_journal(out, session_str)
            if fmt == "csv":
                body = _to_csv(closed).encode()
                self._send(200, body, "text/csv; charset=utf-8")
            else:
                self._send_json(200, closed)

        # ── Backtest catalog ──────────────────────────────────────────────────
        elif endpoint == "backtest/catalog":
            catalog = _read_json(BACKTEST_ROOT / "catalog.json") or {"runs": []}
            self._send_json(200, catalog)

        # ── Research comparison view (multi-strategy) ─────────────────────────
        elif endpoint == "research" or endpoint.startswith("research/"):
            self._handle_research(params, out)

        # ── Backtest run detail ───────────────────────────────────────────────
        elif endpoint.startswith("backtest/runs/"):
            run_id = endpoint.split("/", 2)[-1]
            run = _find_backtest_run(run_id)
            if run:
                self._send_json(200, run)
            else:
                self._send_error(404, f"Backtest run {run_id} not found")

        # ── System configuration ──────────────────────────────────────────────
        elif endpoint == "config":
            paper = _read_json(out / "paper_trades.json") or {}
            self._send_json(200, {
                "strategy_version": paper.get("strategy_version"),
                "git_sha"         : paper.get("git_sha"),
                "settings"        : paper.get("settings", {}),
                "mode"            : "PAPER_ONLY",
                "live_orders"     : False,
                "note"            : "Live order placement is not supported.",
            })

        # ── System diagnostics ────────────────────────────────────────────────
        elif endpoint == "diagnostics":
            paper = _read_json(out / "paper_trades.json") or {}
            self._send_json(200, {
                "asof"                 : paper.get("asof"),
                "reconciliation_status": paper.get("reconciliation_status", {}),
                "signal_dedup"         : paper.get("signal_dedup", {}),
                "mode"                 : "PAPER_ONLY",
                "live_orders"          : False,
                "reports_root"         : str(REPORTS_ROOT),
                "backtest_root"        : str(BACKTEST_ROOT),
                "out_dir"              : str(out),
                "reports_exist"        : REPORTS_ROOT.exists(),
                "backtest_exists"      : BACKTEST_ROOT.exists(),
                "log_tail"             : _tail_log(self.log_file, 20),
            })

        # ── Index watch ───────────────────────────────────────────────────────
        elif endpoint == "market/indices":
            state = build_state(out, self.log_file)
            self._send_json(200, {
                "asof"        : state.get("asof"),
                "index_watch" : state.get("index_watch", []),
                "mood"        : state.get("mood"),
            })

        # ── Stats ─────────────────────────────────────────────────────────────
        elif endpoint == "stats":
            state = build_state(out, self.log_file)
            self._send_json(200, {
                "asof"           : state.get("asof"),
                "stats"          : state.get("stats", {}),
                "candle_queue"   : state.get("candle_queue"),
                "journal"        : state.get("journal", {}),
                "history_length" : len(state.get("history", [])),
            })

        # ── Most active options (live option chain call, background-cached) ──────
        elif endpoint == "options/most-active":
            self._handle_most_active_options()

        # ── TITAN 5m scanner results ──────────────────────────────────────────
        elif endpoint == "titan" or endpoint.startswith("titan/"):
            self._handle_titan(endpoint, params, out)

        # ── Live trading API ──────────────────────────────────────────────────
        elif endpoint.startswith("live-trading/"):
            self._handle_live_trading(endpoint[len("live-trading/"):], params, out)

        # ── Unknown endpoint ──────────────────────────────────────────────────
        else:
            self._send_error(404, f"Unknown API endpoint: /api/v1/{endpoint}")

    def _handle_research(self, params: dict, out: Path) -> None:
        """GET /api/v1/research — read-only research run results.

        Returns a JSON object describing the current state of multi-strategy
        research runs.  Responses are always read-only; no paper or live
        writes are triggered.

        Status values
        -------------
        empty    : no run directory exists yet
        complete : run finished with a manifest.json
        partial  : run directory exists but manifest.json is missing
        failed   : run directory contains a failure marker

        The response always includes the ``RESEARCH_ONLY`` flag per master
        prompt §5 to prevent misuse as a trading signal.
        """
        import json as _json

        backtest_root = BACKTEST_ROOT
        run_id_filter = (params.get("run_id") or [None])[0]
        rule_filter   = (params.get("rule")   or [None])[0]

        # Collect available runs
        runs: list[dict] = []
        if backtest_root.exists():
            for run_dir in sorted(backtest_root.iterdir()):
                if not run_dir.is_dir():
                    continue
                manifest_path = run_dir / "manifest.json"
                if manifest_path.exists():
                    try:
                        manifest = _json.loads(manifest_path.read_text())
                        if run_id_filter and manifest.get("run_id") != run_id_filter:
                            continue
                        # Apply rule filter to multi-strategy runs
                        if rule_filter:
                            comp_path = run_dir / "comparison.json"
                            if comp_path.exists():
                                comp = _json.loads(comp_path.read_text())
                                rows = [r for r in comp if r.get("rule") == rule_filter]
                                manifest["comparison_filtered"] = rows
                        manifest["status"] = "complete"
                        runs.append(manifest)
                    except Exception as exc:
                        runs.append({
                            "run_id":  run_dir.name,
                            "status":  "partial",
                            "error":   str(exc),
                        })
                elif (run_dir / "failed").exists():
                    runs.append({"run_id": run_dir.name, "status": "failed"})
                else:
                    runs.append({"run_id": run_dir.name, "status": "partial"})

        self._send_json(200, {
            "RESEARCH_ONLY":  True,
            "note":           (
                "RESEARCH_ONLY: These results are for analysis and audit only. "
                "They must not be used as automated trading signals. "
                "All trading decisions require manual review per master prompt §5."
            ),
            "runs":           runs,
            "run_count":      len(runs),
            "backtest_root":  str(backtest_root),
        })

    def _handle_titan(self, endpoint: str, params: dict, out: Path) -> None:
        """GET /api/v1/titan — TITAN 5m scanner state (read-only, no market data calls).

        Returns the latest TITAN engine state from the atomic state file.
        Page requests never trigger market data or trading operations.
        """
        # Load from atomic state file written by the titan engine
        titan_state_file = out / "titan_state.json"
        if not titan_state_file.exists():
            self._send_json(200, {
                "mode": "off",
                "setups": [],
                "summary": {
                    "total_labels": 0,
                    "breaks": 0,
                    "stage_counts": {},
                    "execution_scope": "PAPER_ONLY",
                    "note": "TITAN engine not running (--titan-mode off or not started)",
                },
                "as_of": None,
            })
            return

        try:
            import json as _json
            with open(titan_state_file) as f:
                data = _json.load(f)
        except Exception as exc:
            self._send_error(500, f"TITAN state file error: {exc}")
            return

        # Apply filters
        # parse_qs returns values as lists; extract first element for all scalar params.
        def _first(key: str, default: str = "") -> str:
            val = params.get(key, default)
            if isinstance(val, list):
                return val[0] if val else default
            return val if val is not None else default

        session_filter = _first("session")
        symbol_filter = _first("symbol").upper()
        side_filter = _first("side").upper()
        stage_min_str = _first("stage_min", "")
        stage_min = -1
        if stage_min_str:
            try:
                stage_min = int(stage_min_str)
            except (ValueError, TypeError):
                self._send_error(400, f"Invalid stage_min: {stage_min_str!r}")
                return

        setups = data.get("setups", [])

        # Filter
        if session_filter:
            setups = [s for s in setups if s.get("session_date", "") == session_filter]
        if symbol_filter:
            setups = [s for s in setups if s.get("symbol", "").upper() == symbol_filter]
        if side_filter in ("BUY", "SELL"):
            setups = [s for s in setups if s.get("side", "") == side_filter]
        if stage_min > -1:
            setups = [s for s in setups if s.get("stage", -1) >= stage_min]

        # Apply as-of filter (hide follow-ups after cutoff) if requested.
        # An invalid asof value returns HTTP 400.
        asof = _first("asof")
        if asof:
            from quantedge.dhan_client import IST as _IST
            try:
                cutoff_ms = int(pd.Timestamp(asof, tz=_IST).timestamp() * 1000)
            except Exception:
                self._send_error(400, f"Invalid asof: {asof!r}")
                return
            filtered = []
            for s in setups:
                # Only show setups whose label bar opened before the cutoff
                if s.get("label_bar_open_ms", 0) < cutoff_ms:
                    s = dict(s)
                    t1 = s.get("t1")
                    t2 = s.get("t2")
                    t1_masked = t1 and t1.get("bar_open_ms", 0) >= cutoff_ms
                    t2_masked = t2 and t2.get("bar_open_ms", 0) >= cutoff_ms
                    if t1_masked:
                        s["t1"] = None
                    if t2_masked:
                        s["t2"] = None
                    # Recalculate the visible stage from non-masked follow-up data.
                    # Without this, a stage-6 that required the masked T+2 bar
                    # would still show stage=6 — leaking future information.
                    t2_gone = t2_masked or not t2   # masked OR was never present
                    if t1_masked and t2_gone:
                        # Neither follow-up is visible.  Max visible stage is 1
                        # (raw break only) or 0/−1 if no break before cutoff.
                        fb_ms = s.get("first_break_ms") or 0
                        if not fb_ms and s.get("first_break_time"):
                            try:
                                fb_ms = int(pd.Timestamp(s["first_break_time"], tz=_IST).timestamp() * 1000)
                            except Exception:
                                fb_ms = 0
                        s["stage"] = 1 if fb_ms and fb_ms < cutoff_ms else -1
                        s["pass"] = None   # confirming bar is hidden
                    elif t2_gone and s.get("t1") is not None:
                        # Only T1 is visible
                        t1_stage = (s.get("t1") or {}).get("stage", -1)
                        s["stage"] = min(s.get("stage", -1), t1_stage)
                        # Clear "pass" if the confirming bar was t2 (now hidden)
                        if t2_masked:
                            s["pass"] = None
                    # else: both follow-ups are visible, keep existing stage
                    filtered.append(s)
            setups = filtered

        # Recompute stage_counts from the final (possibly filtered) setup list
        # so the summary never leaks stages that were masked by the asof filter.
        stage_counts: dict = {}
        for s in setups:
            stage_counts[str(s.get("stage", -1))] = stage_counts.get(str(s.get("stage", -1)), 0) + 1
        summary = dict(data.get("summary", {}))
        summary["stage_counts"] = stage_counts

        self._send_json(200, {
            "mode": data.get("mode", "unknown"),
            "setups": setups,
            "summary": summary,
            "as_of": data.get("as_of"),
            "execution_scope": "PAPER_ONLY",
        })
        pass

    def _handle_most_active_options(self) -> None:
        """GET /api/v1/options/most-active — always returns immediately from cache.

        On first call (or after TTL) a background thread refreshes the data by
        fetching NIFTY + BANKNIFTY option chains via DhanClient.most_active_options()
        and scoring each row with _buy_score().  The HTTP handler never blocks.
        """
        with _MOST_ACTIVE_LOCK:
            cached_data   = _MOST_ACTIVE_CACHE.get("data")
            cached_ts     = _MOST_ACTIVE_CACHE.get("ts", 0.0)
            is_refreshing = _MOST_ACTIVE_CACHE.get("refreshing", False)
            cached_error  = _MOST_ACTIVE_CACHE.get("error")
            is_stale      = time.monotonic() - cached_ts > _MOST_ACTIVE_TTL_S

        # Kick off a background refresh when stale and no refresh already running
        if is_stale and not is_refreshing:
            with _MOST_ACTIVE_LOCK:
                _MOST_ACTIVE_CACHE["refreshing"] = True
            t = threading.Thread(
                target=_refresh_most_active_bg, daemon=True, name="most-active-refresh"
            )
            t.start()

        if cached_data is not None:
            self._send_json(200, cached_data)
        elif cached_error:
            self._send_json(200, {"rows": [], "loading": False, "error": cached_error, "asof": None})
        else:
            # First call — no data yet, still loading
            self._send_json(200, {"rows": [], "loading": True, "asof": None})

    # ── Live trading API (read-only state file based) ────────────────────────

    def _handle_live_trading(self, endpoint: str, params: dict, out: Path | None = None) -> None:
        """Read-only live trading API endpoints.

        All data is read from live_trading_state.json (written by LiveTrader).
        Control actions (enable, disable, emergency-stop) are handled via do_POST.
        """
        if out is None:
            out = self.out_dir
        live_path = out / "live_trading_state.json"
        # Reports are written by LiveTrader to out/live-trading-reports/ (default reports_base_dir="")
        # This must match _get_reports_dir() in live_trader.py which returns out_dir/"live-trading-reports"
        reports_live = out / "live-trading-reports"

        def _read_live_state() -> dict:
            return _read_json(live_path) or {}

        if endpoint in ("status", ""):
            state = _read_live_state()
            self._send_json(200, {
                "asof"                   : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                "status"                 : state.get("status", "DISABLED"),
                "emergency_stop_active"  : state.get("emergency_stop", False),
                "reconciliation_blocked" : state.get("reconciliation_blocked", False),
                "session_date"           : state.get("session_date"),
                "open_positions_count"   : state.get("open_positions_count", 0),
                "closed_positions_count" : state.get("closed_positions_count", 0),
                "daily_realized_pnl_rs"  : state.get("risk_summary", {}).get("daily_realized_pnl_rs"),
                "daily_unrealized_pnl_rs": state.get("risk_summary", {}).get("daily_unrealized_pnl_rs"),
                "broker_connection"      : state.get("status") not in ("DISABLED", None),
                "market_status"          : _market_status(),
            })

        elif endpoint == "account":
            state = _read_live_state()
            funds = state.get("funds", {})
            self._send_json(200, {
                "asof"                : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                "available_balance"   : funds.get("available_balance"),
                "utilized"            : funds.get("utilized"),
                "refreshed_at"        : funds.get("refreshed_at"),
                "live_trading_status" : state.get("status", "DISABLED"),
                "market_status"       : _market_status(),
                "data_source"         : "live_trading_state.json",
                "note"                : (
                    "Account balance is fetched from Dhan by the live trading engine. "
                    "Data is unavailable when live trading is disabled."
                    if state.get("status") == "DISABLED" else ""
                ),
            })

        elif endpoint == "funds":
            state = _read_live_state()
            funds = state.get("funds", {})
            risk = state.get("risk_summary", {})
            self._send_json(200, {
                "available_balance"      : funds.get("available_balance"),
                "utilized"               : funds.get("utilized"),
                "refreshed_at"           : funds.get("refreshed_at"),
                "max_live_capital_rs"    : state.get("config", {}).get("max_live_capital_rs"),
                "live_capital_deployed"  : state.get("live_capital_deployed_rs", 0),
                "daily_realized_pnl_rs"  : risk.get("daily_realized_pnl_rs"),
                "daily_unrealized_pnl_rs": risk.get("daily_unrealized_pnl_rs"),
                "daily_total_pnl_rs"     : risk.get("daily_total_pnl_rs"),
            })

        elif endpoint == "summary":
            state = _read_live_state()
            # Always return a fully-structured response so the React component
            # never receives {} — which would make summary.status === undefined
            # and cause String(summary.open_positions_count) = "undefined".
            # When no state file exists, return LiveConfig defaults.
            from .live_config import LiveConfig as _LC
            _default_cfg = _LC().to_dict()
            _cfg = state.get("config") or _default_cfg
            _risk = state.get("risk_summary") or {
                "daily_realized_pnl_rs"  : 0.0,
                "daily_unrealized_pnl_rs": 0.0,
                "daily_total_pnl_rs"     : 0.0,
                "daily_limit_active"     : False,
                "daily_trades"           : 0,
                "daily_orders"           : 0,
                "max_trades_per_day"     : _default_cfg.get("max_trades_per_day", 10),
                "max_orders_per_day"     : _default_cfg.get("max_orders_per_day", 30),
                "max_concurrent"         : _default_cfg.get("max_concurrent_positions", 3),
                "max_risk_per_trade_rs"  : _default_cfg.get("max_risk_per_trade_rs", 1000.0),
                "max_aggregate_risk_rs"  : _default_cfg.get("max_aggregate_risk_rs", 5000.0),
                "max_live_capital_rs"    : _default_cfg.get("max_live_capital_rs", 30000.0),
                "max_premium_per_trade_rs": _default_cfg.get("max_premium_per_trade_rs", 20000.0),
                "daily_loss_limit_rs"    : -_default_cfg.get("max_daily_loss_rs", 5000.0),
            }
            self._send_json(200, {
                "status"                   : state.get("status", "DISABLED"),
                "emergency_stop"           : state.get("emergency_stop", False),
                "reconciliation_blocked"   : state.get("reconciliation_blocked", False),
                "session_date"             : state.get("session_date"),
                "open_positions_count"     : state.get("open_positions_count", 0),
                "closed_positions_count"   : state.get("closed_positions_count", 0),
                "failed_trades_count"      : state.get("failed_trades_count", 0),
                "daily_realized_pnl_rs"    : _risk.get("daily_realized_pnl_rs", 0.0),
                "daily_unrealized_pnl_rs"  : _risk.get("daily_unrealized_pnl_rs", 0.0),
                "daily_total_pnl_rs"       : _risk.get("daily_total_pnl_rs", 0.0),
                "live_capital_deployed_rs" : state.get("live_capital_deployed_rs", 0.0),
                "total_open_risk_rs"       : state.get("total_open_risk_rs", 0.0),
                "broker_connection"        : state.get("status") not in ("DISABLED", None),
                "funds"                    : state.get("funds", {
                    "available_balance": None,
                    "utilized": None,
                    "refreshed_at": None,
                }),
                "risk_summary"             : _risk,
                "config"                   : _cfg,
                "config_version"           : state.get("config_version", "1.0"),
            })

        elif endpoint == "open-positions":
            state = _read_live_state()
            trades = state.get("live_trades", {})
            open_trades = [
                v for v in trades.values()
                if v.get("execution_status") in ("OPEN", "PARTIALLY_EXITED", "EXIT_PENDING")
            ]
            # Date filter
            date_str = params.get("date", [None])[0]
            if date_str:
                open_trades = [t for t in open_trades if t.get("session_date") == date_str]
            self._send_json(200, {"open_positions": open_trades, "count": len(open_trades)})

        elif endpoint == "closed-positions":
            state = _read_live_state()
            trades = state.get("live_trades", {})
            closed_trades = [
                v for v in trades.values()
                if v.get("execution_status") in ("CLOSED", "FAILED")
            ]
            # Date filter
            date_str = params.get("date", [None])[0]
            if date_str:
                closed_trades = [t for t in closed_trades if t.get("session_date") == date_str]
            self._send_json(200, {"closed_positions": closed_trades, "count": len(closed_trades)})

        elif endpoint == "orders":
            # Read from JSONL order logs
            session_str = params.get("date", [datetime.now(IST).strftime("%Y-%m-%d")])[0]
            events = _read_jsonl_report(reports_live, "", session_str, "orders.jsonl")
            self._send_json(200, events)

        elif endpoint == "trades":
            session_str = params.get("date", [datetime.now(IST).strftime("%Y-%m-%d")])[0]
            events = _read_jsonl_report(reports_live, "", session_str, "trades.jsonl")
            self._send_json(200, events)

        elif endpoint == "history":
            # Multi-day closed positions
            state = _read_live_state()
            trades = state.get("live_trades", {})
            all_trades = list(trades.values())
            self._send_json(200, {"trades": all_trades, "count": len(all_trades)})

        elif endpoint == "reconciliation":
            session_str = params.get("date", [datetime.now(IST).strftime("%Y-%m-%d")])[0]
            events = _read_jsonl_report(reports_live, "", session_str, "reconciliation.jsonl")
            # Also include latest result from state
            state = _read_live_state()
            self._send_json(200, {**events, "reconciliation_blocked": state.get("reconciliation_blocked")})

        elif endpoint == "config":
            state = _read_live_state()
            cfg_path = out / "live_config.json"
            # Load from disk if saved, else use state.config, else LiveConfig defaults
            from .live_config import LiveConfig as _LC
            cfg = {}
            if cfg_path.exists():
                try:
                    cfg = json.loads(cfg_path.read_text())
                except (OSError, ValueError):
                    pass
            if not cfg:
                cfg = state.get("config") or _LC().to_dict()
            self._send_json(200, {
                "config"        : cfg,
                "config_version": state.get("config_version", "1.0"),
            })

        elif endpoint == "risk":
            state = _read_live_state()
            from .live_config import LiveConfig as _LC
            _dc = _LC().to_dict()
            risk = state.get("risk_summary") or {}
            cfg  = state.get("config") or _dc
            self._send_json(200, {
                "risk_summary" : {
                    "daily_realized_pnl_rs"  : risk.get("daily_realized_pnl_rs", 0.0),
                    "daily_unrealized_pnl_rs": risk.get("daily_unrealized_pnl_rs", 0.0),
                    "daily_total_pnl_rs"     : risk.get("daily_total_pnl_rs", 0.0),
                    "daily_loss_limit_rs"    : -cfg.get("max_daily_loss_rs", _dc["max_daily_loss_rs"]),
                    "daily_limit_active"     : risk.get("daily_limit_active", False),
                    "daily_trades"           : risk.get("daily_trades", 0),
                    "max_trades_per_day"     : cfg.get("max_trades_per_day", _dc["max_trades_per_day"]),
                    "max_concurrent"         : cfg.get("max_concurrent_positions", _dc["max_concurrent_positions"]),
                    "max_risk_per_trade_rs"  : cfg.get("max_risk_per_trade_rs", _dc["max_risk_per_trade_rs"]),
                    "max_aggregate_risk_rs"  : cfg.get("max_aggregate_risk_rs", _dc["max_aggregate_risk_rs"]),
                    "max_live_capital_rs"    : cfg.get("max_live_capital_rs", _dc["max_live_capital_rs"]),
                    "max_premium_per_trade_rs": cfg.get("max_premium_per_trade_rs", _dc["max_premium_per_trade_rs"]),
                },
                "reconciliation_blocked" : state.get("reconciliation_blocked", False),
                "emergency_stop_active"  : state.get("emergency_stop", False),
                "total_open_risk_rs"     : state.get("total_open_risk_rs", 0),
            })

        elif endpoint == "engine-status":
            # Detect whether the live engine (run_live) is active this session
            import time as _time
            engine_active = False
            engine_note   = "Engine not started this session"
            live_state    = _read_live_state()
            today         = datetime.now(IST).strftime("%Y-%m-%d")

            if live_state.get("session_date") == today:
                engine_active = True
                engine_note   = "Engine is running this session"

            # Also check signal engine heartbeat
            signal_state = out / "live_state.json"
            last_heartbeat_s = None
            if signal_state.exists():
                last_heartbeat_s = round(_time.time() - signal_state.stat().st_mtime, 1)
                if last_heartbeat_s < 30:
                    engine_active = True
                    engine_note   = f"Engine active ({last_heartbeat_s}s ago)"

            self._send_json(200, {
                "engine_active"       : engine_active,
                "engine_note"         : engine_note,
                "last_heartbeat_s"    : last_heartbeat_s,
                "session_date"        : live_state.get("session_date"),
                "live_trading_status" : live_state.get("status", "DISABLED"),
                "market_status"       : _market_status(),
                "asof"                : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            })

        elif endpoint == "analytics":
            # Section 15 performance analytics — computed from live_trading_state.json
            state = _read_live_state()
            trades = state.get("live_trades", {})
            closed  = [t for t in trades.values() if t.get("execution_status") == "CLOSED"]
            failed  = [t for t in trades.values() if t.get("execution_status") == "FAILED"]
            total   = len(trades)
            attempted = [t for t in trades.values() if t.get("entry_requested_qty", 0) > 0]
            partial   = [
                t for t in trades.values()
                if t.get("entry_filled_qty", 0) > 0
                and t.get("entry_filled_qty", 0) < t.get("entry_requested_qty", 1)
            ]
            rejected  = [t for t in failed if not t.get("entry_order_id")]
            net_pnls  = [t.get("live_net_pnl", 0) for t in closed]
            wins      = [p for p in net_pnls if p > 0]
            losses    = [p for p in net_pnls if p <= 0]
            fill_ratio = (
                sum(t.get("entry_filled_qty",0) / max(t.get("entry_requested_qty",1),1)
                    for t in attempted) / len(attempted)
                if attempted else None
            )
            # Drawdown calculation
            running = peak = max_dd = 0.0
            for pnl in net_pnls:
                running += pnl
                peak = max(peak, running)
                max_dd = max(max_dd, peak - running)
            # Total charges and gross P&L
            total_charges = sum(t.get("total_charges_rs", 0) for t in closed)
            total_gross   = sum(t.get("live_gross_pnl", 0) for t in closed)
            risk_summary  = state.get("risk_summary", {})
            self._send_json(200, {
                "total_trades"           : total,
                "closed_trades"          : len(closed),
                "open_trades"            : len([t for t in trades.values() if t.get("execution_status") == "OPEN"]),
                "failed_trades"          : len(failed),
                "rejected_before_order"  : len(rejected),
                "partial_fill_trades"    : len(partial),
                "fill_ratio"             : round(fill_ratio, 4) if fill_ratio is not None else None,
                "partial_fill_rate"      : round(len(partial) / total, 4) if total else None,
                "rejection_rate"         : round(len(rejected) / total, 4) if total else None,
                "missed_trade_rate"      : round(len(rejected) / total, 4) if total else None,
                "win_rate"               : round(len(wins) / len(net_pnls), 4) if net_pnls else None,
                "profit_factor"          : round(sum(wins) / abs(sum(losses)), 3)
                                           if losses and sum(losses) != 0 else None,
                "total_live_gross_pnl"   : round(total_gross, 2),
                "total_charges_rs"       : round(total_charges, 2),
                "total_live_net_pnl"     : round(sum(net_pnls), 2),
                "avg_win_rs"             : round(sum(wins)   / len(wins),   2) if wins   else None,
                "avg_loss_rs"            : round(sum(losses) / len(losses), 2) if losses else None,
                "net_expectancy_rs"      : round(sum(net_pnls) / len(net_pnls), 2) if net_pnls else None,
                "max_drawdown_rs"        : round(max_dd, 2),
                "daily_realized_pnl_rs"  : risk_summary.get("daily_realized_pnl_rs", 0.0),
                "daily_unrealized_pnl_rs": risk_summary.get("daily_unrealized_pnl_rs", 0.0),
                "charges_confirmed"      : False,
            })

        elif endpoint == "comparison":
            # Paper vs live performance comparison with full Section 15 analytics
            state = _read_live_state()
            trades = state.get("live_trades", {})
            comparison = []
            for t in trades.values():
                if t.get("execution_status") in ("CLOSED",):
                    comparison.append({
                        "live_trade_id"       : t.get("live_trade_id"),
                        "paper_trade_id"      : t.get("paper_trade_id"),
                        "trading_symbol"      : t.get("trading_symbol"),
                        "paper_entry_price"   : t.get("paper_entry_price"),
                        "live_entry_price"    : t.get("entry_avg_fill_price"),
                        "entry_slippage"      : (
                            round(t.get("entry_avg_fill_price", 0) - t.get("paper_entry_price", 0), 2)
                            if t.get("entry_avg_fill_price") and t.get("paper_entry_price") else None
                        ),
                        "paper_exit_price"    : t.get("paper_exit_price"),
                        "live_exit_price"     : t.get("exit_avg_fill_price"),
                        "exit_slippage"       : (
                            round(t.get("paper_exit_price", 0) - t.get("exit_avg_fill_price", 0), 2)
                            if t.get("exit_avg_fill_price") and t.get("paper_exit_price") else None
                        ),
                        "paper_exit_reason"   : t.get("paper_exit_reason"),
                        "live_gross_pnl"      : t.get("live_gross_pnl"),
                        "total_charges_rs"    : t.get("total_charges_rs"),
                        "live_net_pnl"        : t.get("live_net_pnl"),
                        "charges_confirmed"   : False,
                    })

            # Compute aggregate analytics from comparison rows
            net_pnls = [r["live_net_pnl"] for r in comparison if r.get("live_net_pnl") is not None]
            entry_slips = [r["entry_slippage"] for r in comparison if r.get("entry_slippage") is not None]
            exit_slips  = [r["exit_slippage"]  for r in comparison if r.get("exit_slippage")  is not None]
            wins   = [p for p in net_pnls if p > 0]
            losses = [p for p in net_pnls if p <= 0]
            analytics = {
                "total_closed"         : len(comparison),
                "total_live_net_pnl"   : round(sum(net_pnls), 2) if net_pnls else None,
                "win_rate"             : round(len(wins) / len(net_pnls), 4) if net_pnls else None,
                "profit_factor"        : round(sum(wins) / abs(sum(losses)), 3) if losses and sum(losses) != 0 else None,
                "avg_entry_slippage_rs": round(sum(entry_slips) / len(entry_slips), 2) if entry_slips else None,
                "avg_exit_slippage_rs" : round(sum(exit_slips) / len(exit_slips), 2) if exit_slips else None,
                "net_expectancy_rs"    : round(sum(net_pnls) / len(net_pnls), 2) if net_pnls else None,
                "avg_win_rs"           : round(sum(wins) / len(wins), 2) if wins else None,
                "avg_loss_rs"          : round(sum(losses) / len(losses), 2) if losses else None,
            }
            self._send_json(200, {
                "comparison": comparison,
                "count"     : len(comparison),
                "analytics" : analytics,
            })

        else:
            self._send_error(404, f"Unknown live-trading endpoint: {endpoint}")

    def do_POST(self) -> None:  # noqa: N802
        """Handle POST requests for live trading control actions.

        These are write actions that modify live trading state.
        Only live-trading control actions are supported via POST.
        All other API is read-only via GET.
        """
        parsed = urlparse(self.path)
        path = parsed.path

        if not path.startswith("/api/v1/live-trading/"):
            self._send_error(405, "Method not allowed")
            return

        endpoint = path[len("/api/v1/live-trading/"):]

        # Read request body
        content_length = int(self.headers.get("Content-Length", 0))
        body: dict = {}
        if content_length > 0:
            try:
                body = json.loads(self.rfile.read(content_length))
            except (ValueError, TypeError):
                body = {}

        out = self.out_dir

        # ── Live trading control actions ──────────────────────────────────────
        # NOTE: These write to a command queue file that the live engine processes.
        # The dashboard server does NOT directly instantiate LiveTrader — that runs
        # in the main engine process. Commands are file-based IPC.

        cmd_path = out / "live_trading_commands.jsonl"
        live_state_path = out / "live_trading_state.json"

        def _queue_command(cmd: str, payload: dict = None) -> None:
            """Append a command to the command queue file (engine IPC)."""
            import uuid as _uuid
            entry = {
                "cmd"        : cmd,
                "payload"    : payload or {},
                "queued_at"  : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                "request_id" : str(_uuid.uuid4()),
            }
            cmd_path.parent.mkdir(parents=True, exist_ok=True)
            with cmd_path.open("a") as f:
                f.write(json.dumps(entry, default=str) + "\n")

        def _write_state_patch(patch: dict) -> None:
            """Atomically update live_trading_state.json with new fields.

            This makes toggle actions immediately visible in the dashboard
            even before the engine processes the command queue.
            The engine always takes authoritative control when it runs.
            """
            try:
                from .live_config import LiveConfig as _LC2
                _dc2 = _LC2().to_dict()
                existing: dict = {}
                if live_state_path.exists():
                    try:
                        existing = json.loads(live_state_path.read_text())
                    except (OSError, ValueError):
                        pass
                # Build a minimal valid state if file didn't exist
                if not existing.get("config"):
                    existing.setdefault("config", _dc2)
                if not existing.get("risk_summary"):
                    existing.setdefault("risk_summary", {
                        "daily_realized_pnl_rs": 0.0,
                        "daily_unrealized_pnl_rs": 0.0,
                        "daily_total_pnl_rs": 0.0,
                        "daily_limit_active": False,
                        "daily_trades": 0,
                        "max_live_capital_rs": _dc2.get("max_live_capital_rs"),
                        "max_premium_per_trade_rs": _dc2.get("max_premium_per_trade_rs"),
                        "max_risk_per_trade_rs": _dc2.get("max_risk_per_trade_rs"),
                        "daily_loss_limit_rs": -_dc2.get("max_daily_loss_rs", 5000),
                        "max_concurrent": _dc2.get("max_concurrent_positions", 3),
                        "max_aggregate_risk_rs": _dc2.get("max_aggregate_risk_rs", 5000),
                        "max_trades_per_day": _dc2.get("max_trades_per_day", 10),
                    })
                existing.setdefault("live_trades", {})
                existing.setdefault("funds", {"available_balance": None, "utilized": None, "refreshed_at": None})
                existing.setdefault("emergency_stop", False)
                existing.setdefault("reconciliation_blocked", False)
                existing.setdefault("open_positions_count", 0)
                existing.setdefault("closed_positions_count", 0)
                existing.setdefault("live_capital_deployed_rs", 0)
                existing.setdefault("total_open_risk_rs", 0)
                # Apply the patch
                existing.update(patch)
                tmp = live_state_path.with_suffix(".tmp")
                live_state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(existing, default=str))
                tmp.replace(live_state_path)
            except OSError:
                pass  # state patch failure must never block the response

        def _is_engine_running() -> bool:
            """Detect whether the live engine (run_live) is active.

            Heuristic: live_state.json is refreshed every ~5s while the engine runs.
            If it's older than 60s AND market is open, engine is not running.
            If market is closed, we can't use timestamp heuristic — always return True
            (conservative: assume engine will start before market opens).
            """
            # Also check if the live trader state has a recent session date
            if live_state_path.exists():
                try:
                    st = json.loads(live_state_path.read_text())
                    # If the session_date is today, engine ran this session
                    today = datetime.now(IST).strftime("%Y-%m-%d")
                    if st.get("session_date") == today:
                        return True
                except (OSError, ValueError):
                    pass
            # Check live_state.json (the signal engine heartbeat, not live trader)
            signal_state = out / "live_state.json"
            if signal_state.exists():
                import time as _time
                age_s = _time.time() - signal_state.stat().st_mtime
                if age_s < 30:   # file refreshed within 30s → engine is running
                    return True
            return False

        if endpoint == "enable":
            # Require explicit confirmation in body
            if not body.get("confirmed"):
                self._send_json(400, {
                    "error": "Confirmation required",
                    "message": (
                        "To enable live trading, POST with "
                        '{"confirmed": true, "acknowledged_real_money": true}'
                    ),
                })
                return
            if not body.get("acknowledged_real_money"):
                self._send_json(400, {
                    "error": "Real-money acknowledgment required",
                    "message": "Must acknowledge that real money will be used.",
                })
                return
            # Immediately write STARTING to state file so the toggle
            # responds at once — the engine will finish enable (auth, funds,
            # reconciliation) and update to ENABLED or DISABLED.
            # Also try to fetch real Dhan data right now if credentials available.
            import os as _os
            _cid = _os.getenv("DHAN_CLIENT_ID", "")
            _tok = _os.getenv("DHAN_ACCESS_TOKEN", "")
            funds_data = {"available_balance": None, "utilized": None, "refreshed_at": None}
            broker_ok  = False
            broker_msg = "Credentials not set in environment"
            if _cid and _tok:
                try:
                    from .dhan_trading_client import DhanTradingClient as _DTC2
                    _tc2 = _DTC2(_cid, _tok, order_rate_s=0.5, funds_rate_s=0.5)
                    _ok, _msg = _tc2.verify_connection()
                    if _ok:
                        _f = _tc2.get_fund_limits()
                        funds_data = {
                            "available_balance" : _f.available_balance,
                            "utilized"          : _f.utilized,
                            "withdrawable"      : _f.withdrawable,
                            "collateral"        : _f.collateral,
                            "refreshed_at"      : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                        }
                        broker_ok  = True
                        broker_msg = "Broker connected"
                    else:
                        broker_msg = f"Broker auth failed: {_msg}"
                except Exception as _e2:
                    broker_msg = f"Broker fetch error: {str(_e2)[:60]}"
            else:
                broker_msg = "Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in .env to fetch live data"

            _write_state_patch({"status": "STARTING" if not broker_ok else "ENABLED",
                                "funds": funds_data})
            _queue_command("ENABLE", {"confirmed": True})
            engine_up = _is_engine_running()
            self._send_json(200, {
                "status"           : "ENABLED" if broker_ok else "STARTING",
                "queued"           : True,
                "command"          : "ENABLE",
                "engine_active"    : engine_up,
                "broker_connected" : broker_ok,
                "broker_message"   : broker_msg,
                "funds"            : funds_data,
                "message"          : (
                    None if broker_ok else
                    broker_msg if not broker_ok and not engine_up else
                    "Command queued. Start the live engine to complete enabling: "
                    "python3 -m quantedge --auto"
                ),
            })

        elif endpoint == "disable":
            # DISABLE is always safe — write immediately without engine.
            _write_state_patch({"status": "DISABLED", "emergency_stop": False})
            _queue_command("DISABLE", {"reason": body.get("reason", "USER_REQUEST")})
            # Count open positions from state
            try:
                st = json.loads(live_state_path.read_text()) if live_state_path.exists() else {}
                trades = st.get("live_trades", {})
                open_count = sum(
                    1 for t in trades.values()
                    if t.get("execution_status") in ("OPEN","PARTIALLY_EXITED","EXIT_PENDING")
                )
            except (OSError, ValueError):
                open_count = 0
            self._send_json(200, {
                "status"           : "DISABLED",
                "queued"           : True,
                "command"          : "DISABLE",
                "open_positions"   : open_count,
                "message"          : (
                    f"Live trading disabled. {open_count} open position(s) remain "
                    "monitored — exit orders will be submitted when paper trades exit."
                    if open_count > 0 else
                    "Live trading disabled. No open positions."
                ),
            })

        elif endpoint == "emergency-stop":
            if not body.get("confirmed"):
                self._send_json(400, {
                    "error": "Confirmation required",
                    "message": (
                        'POST {"confirmed": true} to activate emergency stop. '
                        "This will block all new entries immediately."
                    ),
                })
                return
            square_off = bool(body.get("square_off", False))
            if square_off and not body.get("square_off_confirmed"):
                self._send_json(400, {
                    "error": "Square-off confirmation required",
                    "message": (
                        'POST {"confirmed": true, "square_off": true, '
                        '"square_off_confirmed": true} to attempt emergency square-off. '
                        "This does NOT guarantee positions are closed. "
                        "Verify at your Dhan dashboard."
                    ),
                })
                return
            _queue_command("EMERGENCY_STOP", {
                "confirmed"   : True,
                "square_off"  : square_off,
            })
            # Write emergency stop state immediately — this is always safe
            _write_state_patch({"status": "EMERGENCY_STOP", "emergency_stop": True})
            self._send_json(200, {
                "queued"  : True,
                "command" : "EMERGENCY_STOP",
                "warning" : (
                    "EMERGENCY STOP activated. "
                    "New entries blocked immediately. "
                    "Verify positions at Dhan dashboard. "
                    "This system does NOT guarantee order execution or position closure."
                ),
                "square_off_requested": square_off,
            })

        elif endpoint == "square-off":
            if not body.get("confirmed"):
                self._send_json(400, {
                    "error": "Confirmation required",
                    "message": (
                        'POST {"confirmed": true} to submit exit orders for all open positions. '
                        "Actual closure depends on market conditions and order execution."
                    ),
                })
                return
            _queue_command("SQUARE_OFF", {"confirmed": True})
            self._send_json(200, {
                "queued"  : True,
                "command" : "SQUARE_OFF",
                "message" : "Square-off orders will be submitted for all open positions.",
            })

        elif endpoint == "reconcile":
            _queue_command("RECONCILE", {})
            self._send_json(200, {
                "queued"  : True,
                "command" : "RECONCILE",
                "message" : "Reconciliation has been queued.",
            })

        elif endpoint == "refresh-account":
            # Try to fetch real Dhan funds immediately (dashboard can do this directly)
            import os as _os3
            _cid3 = _os3.getenv("DHAN_CLIENT_ID", "")
            _tok3 = _os3.getenv("DHAN_ACCESS_TOKEN", "")
            fetched = False
            funds_resp = {}
            if _cid3 and _tok3:
                try:
                    from .dhan_trading_client import DhanTradingClient as _DTC3
                    _tc3 = _DTC3(_cid3, _tok3, order_rate_s=0.5, funds_rate_s=0.5)
                    _f3  = _tc3.get_fund_limits()
                    funds_resp = {
                        "available_balance" : _f3.available_balance,
                        "utilized"          : _f3.utilized,
                        "withdrawable"      : _f3.withdrawable,
                        "collateral"        : _f3.collateral,
                        "sod_limit"         : _f3.sod_limit,
                        "refreshed_at"      : datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    _write_state_patch({"funds": funds_resp})
                    fetched = True
                except Exception as _e3:
                    funds_resp = {"error": str(_e3)[:100]}
            else:
                funds_resp = {"error": "DHAN_CLIENT_ID or DHAN_ACCESS_TOKEN not set in environment"}

            # Also queue for engine to pick up
            _queue_command("REFRESH_ACCOUNT", {})
            self._send_json(200, {
                "fetched"  : fetched,
                "funds"    : funds_resp,
                "queued"   : True,
                "message"  : "Account balance fetched from Dhan." if fetched else funds_resp.get("error"),
            })

        elif endpoint == "config":
            # Update live trading configuration
            if not body:
                self._send_json(400, {"error": "No config provided"})
                return
            # Validate basic structure
            from .live_config import LiveConfig
            try:
                cfg = LiveConfig.from_dict(body)
                errors = cfg.validate()
                if errors:
                    self._send_json(400, {"error": "Config validation failed", "details": errors})
                    return
                cfg_path = out / "live_config.json"
                cfg.save(cfg_path)
                self._send_json(200, {
                    "saved"    : True,
                    "config"   : cfg.to_dict(),
                    "warnings" : cfg.warnings(),
                })
            except Exception as e:
                self._send_json(400, {"error": f"Config error: {e}"})

        else:
            self._send_error(404, f"Unknown live-trading POST endpoint: {endpoint}")


def make_server(host: str = "127.0.0.1", port: int = 8080,
                out_dir: "Path | None" = None) -> ThreadingHTTPServer:
    """Create the dashboard HTTP server.

    Parameters
    ----------
    host, port : listening address
    out_dir    : directory containing paper_trades.json, signals_*.json, etc.
                 Defaults to ROOT/out (production).  Pass a temp-dir in tests.
    """
    if out_dir is not None:
        class _TestHandler(Handler):
            pass
        _TestHandler.out_dir = Path(out_dir)
        return ThreadingHTTPServer((host, port), _TestHandler)
    return ThreadingHTTPServer((host, port), Handler)


def _is_today(asof: str | None) -> bool:
    """Return True when the asof timestamp is from today (IST).

    Used to suppress stale coverage counters (usable, universe_size, etc.)
    that persist in the state file from previous sessions.
    """
    if not asof:
        return False
    today = datetime.now(IST).strftime("%Y-%m-%d")
    return str(asof)[:10] == today


def _load_dotenv() -> None:
    """Load key=value pairs from .env into os.environ (best-effort).

    The dashboard is often started directly (python3 -m quantedge.dashboard)
    without going through scanner.py which normally loads the .env file.
    Without this, DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN are not available
    for live trading credential checks.
    """
    env_path = ROOT / ".env"
    try:
        for raw in env_path.read_text().splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                # setdefault: never overrides an already-set env var
                os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(prog="quantedge.dashboard")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("QUANTEDGE_DASHBOARD_PORT", 8080)))
    ap.add_argument("--host", type=str,
                    default=os.environ.get("QUANTEDGE_DASHBOARD_HOST", "127.0.0.1"))
    ap.add_argument("--out", type=Path, default=OUT_DIR, help="scanner output folder (default ./out)")
    ap.add_argument("--log", type=Path, default=LOG_FILE)
    a = ap.parse_args()
    _load_dotenv()   # load .env so DHAN_* credentials are available for live trading
    Handler.out_dir, Handler.log_file = a.out, a.log
    try:
        srv = make_server(host=a.host, port=a.port)
    except OSError as e:
        print(f"Cannot bind {a.host}:{a.port}: {e}", file=sys.stderr)
        return 1
    print(f"QuantEdge dashboard: http://{a.host}:{a.port}  (read-only, localhost only). Ctrl+C to stop.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

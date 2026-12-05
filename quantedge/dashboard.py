"""Local, read-only dashboard. Reads the scanner's out/ files and logs; makes no Dhan calls and holds no credentials.

    python -m quantedge.dashboard            # http://127.0.0.1:8080
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
LOG_FILE = ROOT / "logs" / "quantedge.log"
HTML_FILE = Path(__file__).resolve().parent / "dashboard.html"
IST = ZoneInfo("Asia/Kolkata")
_FILE_RE = re.compile(r"signals_(\d{8})_(\d{4}|\d{6})\.json$")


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
    files = sorted((p for p in out_dir.glob("signals_*.json") if _FILE_RE.search(p.name)), key=lambda p: p.name)
    state: dict = {"now": now.strftime("%Y-%m-%d %H:%M:%S"), "has_data": bool(files), "history": [],
                   "LONG": [], "SHORT": [], "INDEX": [], "index_watch": [], "mood": None, "dropped": {},
                   "recent": [], "engine": None}
    if files:
        latest = _read_json(files[-1]) or {}
        day = _FILE_RE.search(files[-1].name).group(1)
        asof = latest.get("asof", "")
        state.update({"asof": asof, "day": f"{day[:4]}-{day[4:6]}-{day[6:]}", "mood": latest.get("mood"),
                      "LONG": latest.get("LONG", []), "SHORT": latest.get("SHORT", []),
                      "dropped": latest.get("no_option_reason", {}), "options_enabled": latest.get("options_enabled", True),
                      "usable": latest.get("usable"), "scanned": latest.get("scanned")})
        # the live engine rewrites live_state.json every poll; prefer it while it is the newest source
        live = out_dir / "live_state.json"
        if live.exists() and live.stat().st_mtime >= files[-1].stat().st_mtime:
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
        for p in [p for p in files if _FILE_RE.search(p.name).group(1) == day]:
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

    try:
        state["log_tail"] = log_file.read_text(errors="replace").splitlines()[-40:]
    except OSError:
        state["log_tail"] = []

    return state


class Handler(BaseHTTPRequestHandler):
    out_dir: Path = OUT_DIR
    log_file: Path = LOG_FILE

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:                                   # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML_FILE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._send(200, json.dumps(build_state(self.out_dir, self.log_file), default=str).encode(),
                       "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *args) -> None:                       # keep the terminal quiet
        pass


def make_server(host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), Handler)


def main() -> int:
    ap = argparse.ArgumentParser(prog="quantedge.dashboard")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--out", type=Path, default=OUT_DIR, help="scanner output folder (default ./out)")
    ap.add_argument("--log", type=Path, default=LOG_FILE)
    a = ap.parse_args()
    Handler.out_dir, Handler.log_file = a.out, a.log
    try:
        srv = make_server(port=a.port)
    except OSError as e:
        print(f"Cannot bind 127.0.0.1:{a.port}: {e}", file=sys.stderr)
        return 1
    print(f"QuantEdge dashboard: http://127.0.0.1:{a.port}  (read-only, localhost only). Ctrl+C to stop.", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

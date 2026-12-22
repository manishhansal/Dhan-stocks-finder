"""TITAN 5m scanner — TITAN-only entry point (replaces legacy candle+live scanner).

Normal startup:
    python -m quantedge --auto --titan-mode paper

Offline replay (no credentials):
    python -m quantedge --titan-replay $KIT/replay --asof "2026-12-18 10:15"

One-year backtest:
    python -m quantedge --titan-backtest --from 2025-12-19 --to 2026-12-18
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests

from .config import Config
from .dhan_client import IST, DhanAuthError, DhanClient, DhanError
from .states import ScannerPhase, AuthRetryState, EmptyScanState
from .universe import FnoStock, build_universe

OUT_DIR = Path(os.environ.get("QUANTEDGE_OUT_DIR", "") or Path(__file__).resolve().parent.parent / "out")

# ── Sentinel constants ────────────────────────────────────────────────────────
_AUTH_NOTIFY_PERIOD: int = 10
_HOLIDAY_SCAN_THRESHOLD: int = 3


def _empty_scan_state(empty_scans: int) -> EmptyScanState:
    return (EmptyScanState.HOLIDAY_SUSPECTED
            if empty_scans >= _HOLIDAY_SCAN_THRESHOLD
            else EmptyScanState.SCANNING_NORMALLY)


# ── Notification helper ───────────────────────────────────────────────────────

def notify(msg: str) -> None:
    """macOS desktop notification; silently ignored on other platforms."""
    if sys.platform != "darwin":
        return
    import subprocess
    safe = msg.replace("\\", "").replace('"', "'")[:230]
    try:
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe}" with title "TITAN 5m"'],
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


# ── Environment helpers ───────────────────────────────────────────────────────

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_dotenv(path: Path, override: bool = False) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip("'\"")
            if override:
                os.environ[k.strip()] = v
            else:
                os.environ.setdefault(k.strip(), v)


# ── Session preparation ───────────────────────────────────────────────────────

def prepare_session(client: DhanClient, cfg: Config, symbols: str | None) -> list[FnoStock] | None:
    """Build the TITAN universe and prove Dhan equity-candle access.

    Returns the filtered FnoStock list, or None on session-over or fatal error.
    Retries on transient errors with backoff; re-reads .env on auth failures so a
    fresh token pasted before 09:20 is picked up without restarting.
    """
    from .frames import fetch_equity_frame
    auth_failures = 0
    while True:
        now = pd.Timestamp.now(tz=IST)
        if now.weekday() >= 5 or now.time() > cfg.last_entry:
            print("Session over before preparation succeeded. Exiting.", flush=True)
            return None
        try:
            uni = build_universe(now.date(), cfg.roll_days)
            if symbols:
                want = {s.strip().upper() for s in symbols.split(",")}
                uni = [u for u in uni if u.symbol in want]
            # Probe: verify equity-candle access on a reference stock
            ref = next((u for u in uni if u.symbol == "RELIANCE"), uni[0] if uni else None)
            if ref is None:
                print("Universe is empty; check Dhan master data.", file=sys.stderr)
                return None
            df = fetch_equity_frame(client, ref.eq_security_id, cfg, now)
            if df.empty:
                msg = f"Prep: Dhan returned no equity candles for {ref.symbol}. Signals may be delayed."
                print(msg, flush=True)
                notify(msg)
            else:
                # Only NSE stocks without index entries — filter to those with valid eq_security_id
                titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]
                msg = (
                    f"Ready: {len(titan_uni)} NSE equity F&O stocks. "
                    f"Dhan token and equity-candle feed OK. "
                    f"First bar closes at 09:20."
                )
                print(f"{now:%H:%M} {msg}", flush=True)
                notify(msg)
                return titan_uni
        except DhanAuthError as e:
            auth_failures += 1
            state = (
                AuthRetryState.FIRST_FAILURE     if auth_failures == 1 else
                AuthRetryState.PERIODIC_REMINDER if auth_failures % _AUTH_NOTIFY_PERIOD == 0 else
                AuthRetryState.SILENT_RETRY
            )
            msg = "Dhan token invalid or expired. Update DHAN_ACCESS_TOKEN in .env."
            print(f"{now:%H:%M} {msg} [{e}]", flush=True)
            if state in (AuthRetryState.FIRST_FAILURE, AuthRetryState.PERIODIC_REMINDER):
                notify(msg)
            time.sleep(60)
            _load_dotenv(ENV_PATH, override=True)
            client.set_credentials(
                os.getenv("DHAN_CLIENT_ID", ""),
                os.getenv("DHAN_ACCESS_TOKEN", ""),
            )
        except (DhanError, requests.RequestException, OSError) as e:
            print(f"{now:%H:%M} Prep problem: {e}. Retrying in 30 s.", flush=True)
            time.sleep(30)


# ── Probe ─────────────────────────────────────────────────────────────────────

def probe(client: DhanClient, cfg: Config, symbol: str) -> int:
    """Fetch equity candles + option chain for one symbol and print the shapes."""
    from .frames import fetch_equity_frame
    from .optionchain import pick_expiry

    now = pd.Timestamp.now(tz=IST)
    uni = {u.symbol: u for u in build_universe(now.date(), cfg.roll_days)}
    if symbol not in uni:
        print(f"{symbol} is not in the F&O universe", file=sys.stderr)
        return 1
    st = uni[symbol]
    df = fetch_equity_frame(client, st.eq_security_id, cfg, now)
    print(st)
    print(f"equity candles: {len(df)} rows")
    print(df.tail(5).to_string() if len(df) else "no candles returned")
    exps = client.expiry_list(st.eq_security_id, st.under_seg)
    exp = pick_expiry(exps, now.date(), cfg.opt_min_dte)
    print("expiries:", exps[:4], "-> using", exp)
    if exp:
        import json
        data = client.option_chain(st.eq_security_id, st.under_seg, exp)
        k = next(iter(data.get("oc", {})), None)
        print("chain keys:", list(data.keys()), "| sample strike:", k,
              json.dumps((data.get("oc") or {}).get(k), default=str)[:600])
    return 0


# ── seconds_until_first_scan ──────────────────────────────────────────────────

def seconds_until_first_scan(now: pd.Timestamp, cfg: Config) -> float | None:
    """None → skip today. 0 → scan now. >0 → seconds to wait."""
    if now.weekday() >= 5:
        return None
    first = now.replace(
        hour=cfg.first_scan_time().hour,
        minute=cfg.first_scan_time().minute,
        second=cfg.first_scan_time().second,
        microsecond=0,
    )
    if now.time() > cfg.last_entry:
        return None
    return max(0.0, (first - now).total_seconds())


# ── TITAN backtest entry point ────────────────────────────────────────────────

def _run_titan_backtest(client, cfg: Config,
                        from_date: date, to_date: date, out_dir: Path,
                        run_label: str = "A", stock_only: bool = False) -> int:
    """Run the TITAN signal-replay backtest for the requested date range."""
    try:
        from .titan_backtest import run_backtest
        return run_backtest(client=client, cfg=cfg,
                            from_date=from_date, to_date=to_date,
                            out_dir=out_dir, run_label=run_label,
                            stock_only=stock_only)
    except ImportError:
        print("titan_backtest module not found. Build it first.", file=sys.stderr)
        return 1
    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print(f"Backtest failed: {e}", file=sys.stderr)
        return 1


# ── Cached data client for offline mode ──────────────────────────────────────


def _make_cached_client(cache_dir: "Path | None"):
    """Return a data client backed by a local stock_bars.jsonl cache.

    The cache file must contain one JSON object per line:
        {"symbol": "X", "isin": "X", "tick": 0.05, "lot": 100,
         "bars": [[open_epoch_ms, open, high, low, close, volume], ...]}

    Validates: timestamp unit (epoch-ms, 2024-2028 window), IST open-hours
    consistency, and instrument identifier presence.  Fails with a readable
    ValueError on structural errors; prints a warning and returns an empty
    client on a missing cache file.
    """
    class _EmptyClient:
        def intraday(self, *_a, **_kw):
            return pd.DataFrame()
        def get_offline_symbols(self):
            return []

    if cache_dir is None:
        print(
            "[Offline] No cache directory supplied. "
            "Pass --kit pointing to a directory containing replay/stock_bars.jsonl.",
            flush=True,
        )
        return _EmptyClient()

    cache_file = Path(cache_dir) / "stock_bars.jsonl"
    if not cache_file.exists():
        print(
            f"[Offline] Cache file not found: {cache_file}. "
            "Continuing with zero coverage. "
            "Supply a valid TITAN_Only_Kiro_Kit or equivalent cache.",
            flush=True,
        )
        return _EmptyClient()

    import json as _json

    # Epoch-ms bounds for 2024-01-01 through 2028-01-01
    _MS_LOW  = 1_704_067_200_000
    _MS_HIGH = 1_830_384_000_000
    _OPEN_MIN  = 9 * 60 + 15   # 09:15 IST
    _CLOSE_MIN = 15 * 60 + 30  # 15:30 IST

    index: dict[str, dict] = {}
    sym_to_isin: dict[str, str] = {}

    try:
        raw_lines = cache_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValueError(f"[Offline] Cannot read cache {cache_file}: {exc}") from exc

    for line_no, raw in enumerate(raw_lines, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = _json.loads(raw)
        except _json.JSONDecodeError as exc:
            raise ValueError(f"[Offline] JSON error at {cache_file}:{line_no}: {exc}") from exc

        sym  = str(rec.get("symbol") or "").strip().upper()
        isin = str(rec.get("isin")   or rec.get("symbol") or "").strip().upper()
        bars = rec.get("bars") or []

        if not sym:
            raise ValueError(f"[Offline] Record {line_no}: missing 'symbol'.")
        if not bars:
            raise ValueError(f"[Offline] Record {line_no} ({sym}): 'bars' is empty.")

        first_bar = bars[0]
        if not isinstance(first_bar, (list, tuple)) or len(first_bar) < 6:
            raise ValueError(
                f"[Offline] Record {line_no} ({sym}): bar must be "
                "[open_epoch_ms, open, high, low, close, volume]. Got: {first_bar!r}"
            )
        t_ms = int(first_bar[0])
        if not (_MS_LOW <= t_ms <= _MS_HIGH):
            raise ValueError(
                f"[Offline] Record {line_no} ({sym}): timestamp {t_ms}ms is outside "
                "2024-2028. Check that bars use epoch-milliseconds (UTC)."
            )
        bar_ts = pd.Timestamp(t_ms, unit="ms", tz="UTC").tz_convert("Asia/Kolkata")
        bar_min = bar_ts.hour * 60 + bar_ts.minute
        if not (_OPEN_MIN <= bar_min <= _CLOSE_MIN):
            raise ValueError(
                f"[Offline] Record {line_no} ({sym}): first bar time "
                f"{bar_ts.strftime('%H:%M')} IST is outside NSE session (09:15–15:30). "
                "Verify provider timezone."
            )

        index[isin] = rec
        sym_to_isin[sym] = isin

    if not index:
        print(f"[Offline] Cache {cache_file} contains no valid records.", flush=True)
        return _EmptyClient()

    n = len(index)
    print(f"[Offline] Cache loaded: {n} symbols from {cache_file}.", flush=True)

    class _CachedClient:
        def intraday(self, security_id, exchange="NSE_EQ", instr_type="EQUITY",
                     interval=5, from_dt=None, to_dt=None, oi=False):
            if exchange not in ("NSE_EQ", "NSE", ""):
                return pd.DataFrame()
            key = str(security_id).strip().upper()
            rec = index.get(key) or index.get(sym_to_isin.get(key, ""))
            if rec is None:
                return pd.DataFrame()
            bars = rec.get("bars") or []
            rows = []
            for b in bars:
                try:
                    ts = pd.Timestamp(int(b[0]), unit="ms", tz="UTC").tz_convert("Asia/Kolkata")
                    rows.append((ts, float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])))
                except (IndexError, TypeError, ValueError):
                    continue
            if not rows:
                return pd.DataFrame()
            idx_arr, o, h, lo, c, v = zip(*rows)
            df = pd.DataFrame(
                {"open": o, "high": h, "low": lo, "close": c, "volume": v},
                index=pd.DatetimeIndex(idx_arr),
            )
            if from_dt is not None:
                from_ts = pd.Timestamp(from_dt)
                if from_ts.tzinfo is None:
                    from_ts = from_ts.tz_localize("Asia/Kolkata")
                else:
                    from_ts = from_ts.tz_convert("Asia/Kolkata")
                df = df[df.index >= from_ts]
            if to_dt is not None:
                to_ts = pd.Timestamp(to_dt)
                if to_ts.tzinfo is None:
                    to_ts = to_ts.tz_localize("Asia/Kolkata")
                else:
                    to_ts = to_ts.tz_convert("Asia/Kolkata")
                df = df[df.index <= to_ts]
            return df

        def get_offline_symbols(self):
            """Return offline universe as SimpleNamespace objects (like FnoStock).

            Used by run_multi_strategy_backtest when offline=True to avoid any
            network call to build_universe() or get_fo_universe_on_date().
            """
            from types import SimpleNamespace as _NS
            result = []
            for isin, rec in index.items():
                sym = str(rec.get("symbol") or isin).strip().upper()
                result.append(_NS(
                    symbol=sym,
                    eq_security_id=isin,
                    tick_size=float(rec.get("tick", 0.05)),
                    is_index=False,
                    lot_size=int(rec.get("lot", 1)),
                ))
            return result

    return _CachedClient()


# ── CLI entry point ───────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="quantedge",
        description="TITAN 5m intraday F&O scanner (NSE cash-equity, Dhan API)",
    )
    ap.add_argument("--interval", type=int, default=5, choices=[1, 5, 15, 25, 60])
    ap.add_argument("--asof", help="replay a past moment IST 'YYYY-MM-DD HH:MM'")
    ap.add_argument("--watch", action="store_true", help="re-scan after every bar close")
    ap.add_argument("--force", action="store_true", help="run outside market hours")
    ap.add_argument("--explain", action="store_true", help="verbose setup diagnostics")
    ap.add_argument("--symbols", help="comma-separated symbol list for testing")
    ap.add_argument("--refresh-master", action="store_true")
    ap.add_argument("--save", action="store_true", help="write titan_state.json to ./out")
    ap.add_argument("--auto", action="store_true",
                    help="unattended: wait for market, scan every 5-min bar, exit at session end")
    ap.add_argument("--notify", action="store_true", help="macOS notification on new setups")
    ap.add_argument("--probe", metavar="SYMBOL",
                    help="fetch one stock's equity candles + chain and print raw shape")
    ap.add_argument(
        "--titan-mode", choices=["off", "review", "paper"], default="off",
        help=(
            "TITAN mode: off (default) | review (signals, no paper entries) | "
            "paper (CE/PE paper entries — must be explicitly requested). "
            "A no-argument launch never starts automatic paper entries."
        ),
    )
    ap.add_argument(
        "--titan-replay", metavar="REPLAY_DIR",
        help=(
            "offline replay from a kit directory containing stock_bars.jsonl. "
            "No credentials needed. "
            "Example: python -m quantedge --titan-replay $KIT/replay --asof '2026-12-18 10:15'"
        ),
    )
    ap.add_argument(
        "--titan-backtest", action="store_true",
        help="Run one-year TITAN signal-replay backtest (requires Dhan credentials)",
    )
    ap.add_argument("--stock-only", action="store_true",
                    help="Restrict backtest to NSE cash-equity only (no option model or premium P&L)")
    ap.add_argument("--offline", action="store_true",
                    help="Offline backtest: skip live Dhan API (use cached data where available)")
    ap.add_argument("--from", dest="from_date", default=None,
                    help="backtest start date YYYY-MM-DD (default: 1 year ago)")
    ap.add_argument("--to", dest="to_date", default=None,
                    help="backtest end date YYYY-MM-DD (default: latest completed session)")
    ap.add_argument("--run-label", dest="run_label", default="A",
                    help="backtest run label (default: A)")
    ap.add_argument(
        "--strategy",
        dest="strategy",
        default=None,
        help=(
            "Comma-separated strategy IDs to evaluate: "
            "T0,T1,T2,T12,T1_30_PROTECTED,ORB,BAND,T_ORB "
            "(default: T0 only via standard backtest)"
        ),
    )
    ap.add_argument(
        "--research-plan",
        dest="research_plan",
        default=None,
        metavar="PLAN_JSON",
        help="Path to a frozen research-plan JSON (created by --walk-forward)",
    )
    ap.add_argument(
        "--walk-forward",
        action="store_true",
        help="Run rolling-window walk-forward validation after the backtest",
    )
    ap.add_argument(
        "--shadow-only",
        action="store_true",
        help="Run in read-only shadow mode (no paper entries, no ledger writes)",
    )
    ap.add_argument("--compliance-check", action="store_true",
                    help="Run SEBI/Dhan pre-flight compliance checks and print a report")
    ap.add_argument("--rehearsal", action="store_true",
                    help="Offline paper rehearsal against kit replay data (no live feed needed)")
    ap.add_argument("--kit", dest="kit_dir",
                    default=os.environ.get("KIT", ""),
                    help="Path to TITAN_Only_Kiro_Kit (used by --rehearsal)")

    a = ap.parse_args(argv)

    # ── TITAN offline replay — no credentials needed ──────────────────────────
    if a.titan_replay:
        asof_str = a.asof or pd.Timestamp.now(tz="Asia/Kolkata").strftime("%Y-%m-%d %H:%M")
        from .titan_replay import run_stock_replay
        try:
            run_stock_replay(
                replay_dir=a.titan_replay,
                asof=asof_str,
                verbose=a.explain,
                out_dir=OUT_DIR if a.save else None,
            )
        except FileNotFoundError as e:
            print(f"Replay error: {e}", file=sys.stderr)
            return 2
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stderr)
            print(f"Replay failed: {e}", file=sys.stderr)
            return 1
        return 0

    # ── Offline backtest — research run with no live API calls ────────────────
    # Dispatch before dotenv/credential loading so the entire research path
    # works without broker credentials (master prompt §1 requirement).
    if getattr(a, "titan_backtest", False) and getattr(a, "offline", False):
        today = pd.Timestamp.now(tz=IST).date()
        to_date   = date.fromisoformat(a.to_date)   if a.to_date   else today - timedelta(days=1)
        from_date = date.fromisoformat(a.from_date) if a.from_date else (to_date - timedelta(days=366))
        stock_only   = getattr(a, "stock_only", False)
        strategy_arg = getattr(a, "strategy", None)

        cfg = Config(interval_min=a.interval)

        # Determine cache directory: kit provides stock_bars.jsonl
        kit_dir = getattr(a, "kit_dir", "") or os.environ.get("KIT", "")
        cache_dir = Path(kit_dir) / "replay" if kit_dir else None

        bt_client = _make_cached_client(cache_dir)

        OUT_DIR.mkdir(parents=True, exist_ok=True)

        if strategy_arg:
            strategies = [s.strip() for s in strategy_arg.split(",") if s.strip()]
            from .research_strategies import run_multi_strategy_backtest, KNOWN_STRATEGIES
            invalid = [s for s in strategies if s not in KNOWN_STRATEGIES]
            if invalid:
                print(f"Unknown strategies: {invalid}. Valid: {KNOWN_STRATEGIES}",
                      file=sys.stderr)
                return 1
            # An explicitly supplied --research-plan path must already exist.
            offline_plan_path = getattr(a, "research_plan", None)
            if offline_plan_path and not Path(offline_plan_path).exists():
                print(
                    f"[Research] Research plan not found: {offline_plan_path}\n"
                    "Create a frozen plan with --walk-forward on a first run, "
                    "then supply that plan file with --research-plan.",
                    file=sys.stderr,
                )
                return 1
            run_dir_ref: list = []
            rc = run_multi_strategy_backtest(
                bt_client, cfg, from_date, to_date, OUT_DIR,
                strategies=strategies,
                run_label=getattr(a, "run_label", "comparison"),
                offline=True,
                out_dir_ref=run_dir_ref,
            )
            # Walk-forward in offline mode — uses the precise run directory
            # (not a filename glob) so stale CSVs from previous runs are ignored.
            walk_fwd_offline = getattr(a, "walk_forward", False)
            if rc == 0 and walk_fwd_offline and offline_plan_path and run_dir_ref:
                from .walk_forward import load_or_create_plan, WalkForwardEngine
                plan = load_or_create_plan(Path(offline_plan_path))
                wf_csv = run_dir_ref[0] / "candidate_paths.csv"
                if wf_csv.exists():
                    wf_paths = pd.read_csv(wf_csv)
                    engine = WalkForwardEngine(plan=plan, paths_df=wf_paths)
                    engine.run(from_date, to_date)
                    engine.to_csv(run_dir_ref[0])
                    summary = engine.summary()
                    print("\n--- Walk-Forward Summary (offline) ---")
                    for row in summary.get("rules", []):
                        print(f"  {row['rule']:20s}  "
                              f"windows={row['n_windows']}  "
                              f"positive={row['n_positive_windows']}  "
                              f"mean_net={row['mean_net_bps']:+.2f}bps  "
                              f"{row['verdict']}")
                else:
                    print("[Walk-forward] No candidate_paths.csv found after backtest.",
                          file=sys.stderr)
            return rc
        return _run_titan_backtest(
            bt_client, cfg, from_date, to_date, OUT_DIR,
            run_label=getattr(a, "run_label", "A"),
            stock_only=stock_only,
        )

    # ── All remaining paths need credentials ─────────────────────────────────
    _load_dotenv(ENV_PATH)
    cid, tok = os.getenv("DHAN_CLIENT_ID"), os.getenv("DHAN_ACCESS_TOKEN")
    if not cid or not tok:
        print("Set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN in your environment.", file=sys.stderr)
        return 2
    cfg = Config(interval_min=a.interval)
    client = DhanClient(cid, tok, cfg.api_interval_s, cfg.chain_interval_s)

    # ── Probe ─────────────────────────────────────────────────────────────────
    if a.probe:
        try:
            return probe(client, cfg, a.probe.upper())
        except DhanError as e:
            print(f"probe failed: {e}", file=sys.stderr)
            return 1

    # ── Compliance pre-flight check ───────────────────────────────────────────
    if a.compliance_check:
        from .titan_compliance import run_compliance_checks, print_compliance_report
        result = run_compliance_checks(client, cfg, OUT_DIR)
        print_compliance_report(result)
        return 0 if result.ready else 1

    # ── Offline paper rehearsal ───────────────────────────────────────────────
    if a.rehearsal:
        kit_dir = a.kit_dir or os.environ.get("KIT", "")
        if not kit_dir:
            print("--kit or KIT env var required for --rehearsal", file=sys.stderr)
            return 2
        from .titan_rehearsal import run_rehearsal
        import tempfile
        out = OUT_DIR / "rehearsal" if a.save else Path(tempfile.mkdtemp(prefix="titan_rehearsal_"))
        summary = run_rehearsal(kit_dir=kit_dir, out_dir=out, verbose=True)
        return 0

    # ── One-year backtest ─────────────────────────────────────────────────────
    if a.titan_backtest:
        today = pd.Timestamp.now(tz=IST).date()
        to_date = date.fromisoformat(a.to_date) if a.to_date else today - timedelta(days=1)
        from_date = date.fromisoformat(a.from_date) if a.from_date else (to_date - timedelta(days=366))
        stock_only = getattr(a, "stock_only", False)
        offline = getattr(a, "offline", False)
        strategy_arg = getattr(a, "strategy", None)
        walk_fwd = getattr(a, "walk_forward", False)
        research_plan_path = getattr(a, "research_plan", None)
        OUT_DIR.mkdir(parents=True, exist_ok=True)

        # In offline mode use a no-op client that returns empty frames.
        # The backtest will report zero coverage and exit non-zero — correct
        # behavior when no cached data is available.
        bt_client = client
        if offline:
            class _OfflineClient:
                def intraday(self, *a, **kw):
                    import pandas as pd
                    return pd.DataFrame()
            bt_client = _OfflineClient()
            print(
                "[TITAN Backtest] Offline mode: no live API calls. "
                "Supply a data cache for real results.",
                flush=True,
            )

        # Multi-strategy run
        if strategy_arg and "," in strategy_arg or (
            strategy_arg and strategy_arg not in ("A", "B", "T0")
        ):
            strategies = [s.strip() for s in strategy_arg.split(",") if s.strip()]
            from .research_strategies import (
                run_multi_strategy_backtest, KNOWN_STRATEGIES,
            )
            invalid = [s for s in strategies if s not in KNOWN_STRATEGIES]
            if invalid:
                print(f"Unknown strategies: {invalid}. Valid: {KNOWN_STRATEGIES}",
                      file=sys.stderr)
                return 1
            # Also create/load research plan
            plan_path = Path(research_plan_path) if research_plan_path else OUT_DIR / "research-plan.json"
            # An explicitly supplied --research-plan path must already exist.
            # We never auto-create a frozen plan from a path the user provided
            # explicitly — that would silently ignore a missing pre-registered plan.
            if research_plan_path and not plan_path.exists():
                print(
                    f"[Research] Research plan not found: {plan_path}\n"
                    "Create a frozen plan with --walk-forward on a first run, "
                    "then supply that plan file with --research-plan.",
                    file=sys.stderr,
                )
                return 1
            from .walk_forward import load_or_create_plan
            plan = load_or_create_plan(plan_path, notes="Created by CLI on first run")
            print(f"[Research] Plan version: {plan.version}  ({plan_path})", flush=True)
            run_dir_ref_online: list = []
            rc = run_multi_strategy_backtest(
                bt_client, cfg, from_date, to_date, OUT_DIR,
                strategies=strategies,
                run_label=getattr(a, "run_label", "comparison"),
                offline=offline,
                out_dir_ref=run_dir_ref_online,
            )
            if rc == 0 and walk_fwd and run_dir_ref_online:
                # Use the precise run directory — never glob for the last CSV.
                wf_dir = run_dir_ref_online[0]
                wf_csv = wf_dir / "candidate_paths.csv"
                if wf_csv.exists():
                    paths_df = pd.read_csv(wf_csv)
                    from .walk_forward import WalkForwardEngine
                    engine = WalkForwardEngine(plan=plan, paths_df=paths_df)
                    results = engine.run(from_date, to_date)
                    engine.to_csv(wf_dir)
                    summary = engine.summary()
                    print("\n--- Walk-Forward Summary ---")
                    for row in summary.get("rules", []):
                        print(f"  {row['rule']:20s}  "
                              f"windows={row['n_windows']}  "
                              f"positive={row['n_positive_windows']}  "
                              f"mean_net={row['mean_net_bps']:+.2f}bps  "
                              f"{row['verdict']}")
            return rc

        # Single-strategy T0 (default) or run_label A/B
        return _run_titan_backtest(
            bt_client, cfg, from_date, to_date, OUT_DIR,
            run_label=getattr(a, "run_label", "A"),
            stock_only=stock_only,
        )

    # ── TITAN auto service loop ───────────────────────────────────────────────
    if a.auto or a.titan_mode in ("review", "paper"):
        # Paper mode requires explicit --titan-mode paper; never auto-enabled.
        # Shadow-only flag forces review (read-only) regardless of titan-mode.
        if getattr(a, "shadow_only", False) or a.titan_mode in ("review", "off", ""):
            shadow_mode = "review"
        elif a.titan_mode == "paper":
            shadow_mode = "paper"
            print(
                "[TITAN] Paper mode active — paper entries will be recorded. "
                "Pass --shadow-only or --titan-mode review for read-only.",
                flush=True,
            )
        else:
            shadow_mode = "review"

        # When --shadow-only is requested with an explicit --research-plan, the
        # plan file must already exist.  A missing plan is a configuration error —
        # never start the service and risk orphaned signal logs.
        research_plan_path = getattr(a, "research_plan", None)
        if getattr(a, "shadow_only", False) and research_plan_path:
            _plan_path = Path(research_plan_path)
            if not _plan_path.exists():
                print(
                    f"[Shadow] Research plan not found: {_plan_path}\n"
                    "Shadow mode requires a valid frozen research plan. "
                    "Run --walk-forward first to create one.",
                    file=sys.stderr,
                )
                return 1

        phase = ScannerPhase.WAITING_FOR_PREPARE
        universe: list[FnoStock] | None = None

        while True:
            now = pd.Timestamp.now(tz=IST)

            # Session-end check
            wait = seconds_until_first_scan(now, cfg)
            if wait is None:
                if phase == ScannerPhase.SCANNING:
                    print(
                        f"{now:%Y-%m-%d %H:%M} IST: trading session ended. "
                        f"Paper journal: {OUT_DIR}/titan_paper_journal.jsonl",
                        flush=True,
                    )
                else:
                    print(f"{now:%Y-%m-%d %H:%M} IST: not a trading day or session is over. Exiting.")
                return 0

            # One-time session preparation
            if phase == ScannerPhase.WAITING_FOR_PREPARE:
                universe = prepare_session(client, cfg, a.symbols)
                if universe is None:
                    return 1
                phase = ScannerPhase.READY
                continue

            # TITAN service loop — runs for the full session
            if phase == ScannerPhase.READY:
                phase = ScannerPhase.SCANNING
                from .titan_service import run_titan_service
                rc = run_titan_service(
                    client=client,
                    universe=universe,
                    cfg=cfg,
                    out_dir=OUT_DIR,
                    mode=shadow_mode,
                    notify=notify if a.notify else None,
                )
                if rc:
                    return rc
                # Service ended cleanly; loop back to check session status
                phase = ScannerPhase.READY   # allow restart if session resumes
                continue

            # SCANNING phase: service finished but session may still be active.
            # Reset to READY so a fresh service call can be made next loop.
            if phase == ScannerPhase.SCANNING:
                phase = ScannerPhase.READY
                continue

    # ── Single-shot TITAN scan (no --auto, no --titan-mode) ──────────────────
    now = pd.Timestamp.now(tz=IST) if not a.asof else pd.Timestamp(a.asof, tz=IST)
    t = now.time()
    live_hours = now.weekday() < 5 and cfg.session_open <= t <= cfg.last_entry
    if not a.force and not a.asof and not live_hours:
        print(
            f"{now:%Y-%m-%d %H:%M} IST is outside trading hours. "
            "Use --asof to replay or --force to override.",
        )
        return 0

    uni = build_universe(now.date(), cfg.roll_days, a.refresh_master)
    if a.symbols:
        want = {s.strip().upper() for s in a.symbols.split(",")}
        uni = [u for u in uni if u.symbol in want]
    titan_uni = [u for u in uni if not u.is_index and u.eq_security_id]

    from .titan_replay import run_live_titan_scan
    try:
        result = run_live_titan_scan(
            client=client,
            universe=titan_uni,
            cfg=cfg,
            out_dir=OUT_DIR if a.save else Path("/tmp"),
            mode=a.titan_mode if a.titan_mode != "off" else "review",
            cutoff=now,
        )
        print(
            f"TITAN {now:%H:%M}  symbols={result.get('n_symbols', 0)}"
            f"  labels={result.get('total_labels', 0)}"
            f"  breaks={result.get('breaks', 0)}"
            f"  stages={result.get('stage_counts', {})}",
        )
    except DhanAuthError as e:
        print(f"Auth failed: {e}", file=sys.stderr)
        return 1

    if not a.watch or a.asof:
        return 0

    # watch mode: sleep until next 5m bar then loop
    while True:
        time.sleep(300 + 8)   # 5 min + 8 s lag
        now = pd.Timestamp.now(tz=IST)
        try:
            result = run_live_titan_scan(
                client=client,
                universe=titan_uni,
                cfg=cfg,
                out_dir=OUT_DIR if a.save else Path("/tmp"),
                mode=a.titan_mode if a.titan_mode != "off" else "review",
                cutoff=now,
            )
            print(
                f"TITAN {now:%H:%M}  labels={result.get('total_labels', 0)}"
                f"  breaks={result.get('breaks', 0)}",
            )
        except DhanAuthError as e:
            print(f"Auth failed: {e}", file=sys.stderr)
            return 1
        except Exception as e:
            print(f"Scan error: {e}", file=sys.stderr)

    return 0

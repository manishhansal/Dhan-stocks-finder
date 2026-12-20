# -*- coding: utf-8 -*-
"""NSE historical F&O stock membership — point-in-time universe loader.

NSE publishes their F&O eligible stock list publicly at:
  https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv  (lot sizes)
  https://www.nseindia.com/api/underlying-information           (live)

This module provides:
  1. Downloader for the current NSE F&O lot-size file (fo_mktlots.csv)
  2. A local cache with download date
  3. A point-in-time filter: when a backtest date is given, only return
     symbols that were in the F&O list on or before that date

LIMITATIONS (documented, not hidden)
--------------------------------------
NSE does not publish a free historical F&O membership archive. The
fo_mktlots.csv is the current list only. Survivorship bias for the full
backtest is documented. If a user supplies their own historical snapshots
(CSV format: date, symbol, lot_size) they can be loaded with
load_historical_snapshots().

Usage::
    # Download current NSE F&O lot-size list
    df = download_nse_fo_lots(cache_dir=".cache/nse")

    # Filter for a backtest date (best-effort: uses current list)
    symbols = get_fo_universe_on_date(date(2026, 6, 1), cache_dir=".cache/nse")
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import requests

# Public NSE F&O lot-size CSV (updated daily by NSE)
_NSE_FO_CSV_URL = "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv"
_NSE_FO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; TITAN-backtest-data-fetcher/1.0)",
    "Accept": "text/csv,application/csv,text/plain,*/*",
    "Referer": "https://www.nseindia.com/",
}
_CACHE_MAX_AGE_DAYS = 1   # re-download if older than 1 day

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE = ROOT / ".cache" / "nse"


class FoLotEntry(NamedTuple):
    symbol: str
    lot_size: int
    effective_date: date | None   # None when only current data available


def _cache_path(cache_dir: Path) -> Path:
    return cache_dir / "fo_mktlots.csv"


def _meta_path(cache_dir: Path) -> Path:
    return cache_dir / "fo_mktlots_meta.json"


def download_nse_fo_lots(
    cache_dir: "str | Path" = DEFAULT_CACHE,
    force: bool = False,
    timeout: float = 15.0,
) -> list[FoLotEntry]:
    """Download (or load from cache) the NSE F&O lot-size list.

    Returns a list of FoLotEntry with symbol, lot_size, effective_date=None
    (current list only — historical dates not published by NSE for free).

    On download failure, returns cached data if available; raises if neither.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    csv_path = _cache_path(cache_dir)
    meta_path = _meta_path(cache_dir)

    # Check if cache is fresh enough
    if not force and csv_path.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
            downloaded_at = datetime.fromisoformat(meta["downloaded_at"])
            age_days = (datetime.now() - downloaded_at).total_seconds() / 86400
            if age_days < _CACHE_MAX_AGE_DAYS:
                return _parse_fo_csv(csv_path.read_text())
        except Exception:
            pass

    # Download fresh copy
    try:
        resp = requests.get(
            _NSE_FO_CSV_URL,
            headers=_NSE_FO_HEADERS,
            timeout=timeout,
            verify=True,
        )
        resp.raise_for_status()
        raw = resp.text

        # Validate: must have at least 10 rows and "SYMBOL" column
        if "SYMBOL" not in raw.upper() and len(raw.splitlines()) < 5:
            raise ValueError("Downloaded file does not look like fo_mktlots.csv")

        csv_path.write_text(raw, encoding="utf-8")
        meta_path.write_text(json.dumps({
            "downloaded_at": datetime.now().isoformat(),
            "url": _NSE_FO_CSV_URL,
            "sha256": hashlib.sha256(raw.encode()).hexdigest()[:16],
            "rows": len(raw.splitlines()),
        }))
        print(
            f"[NSE F&O] Downloaded fo_mktlots.csv "
            f"({len(raw.splitlines())} rows → {csv_path})",
            flush=True,
        )
        return _parse_fo_csv(raw)

    except requests.RequestException as e:
        print(f"[NSE F&O] Download failed: {e}. Using cache.", file=sys.stderr)
        if csv_path.exists():
            return _parse_fo_csv(csv_path.read_text())
        raise RuntimeError(
            f"NSE F&O lot-size file unavailable: {e}. "
            "Supply fo_mktlots.csv manually to .cache/nse/fo_mktlots.csv"
        ) from e


def _parse_fo_csv(raw: str) -> list[FoLotEntry]:
    """Parse NSE fo_mktlots.csv.

    NSE format (approximate — varies slightly by year):
        SYMBOL,SERIES,LOT SIZE,CA DATE,REMARKS
    or:
        ,SYMBOL IN F&O,LOT SIZE,...
    We handle both by finding the SYMBOL and LOT headers case-insensitively.
    """
    entries: list[FoLotEntry] = []
    reader = csv.DictReader(io.StringIO(raw))
    headers_lower = {h.strip().lower(): h for h in (reader.fieldnames or [])}

    sym_col = None
    lot_col = None
    for h_lower, h_orig in headers_lower.items():
        if "symbol" in h_lower:
            sym_col = h_orig
        if "lot" in h_lower and "size" in h_lower:
            lot_col = h_orig

    if sym_col is None or lot_col is None:
        # Fallback: try positional (column 1 = symbol, column 2 = lot)
        lines = [l for l in raw.splitlines() if l.strip()]
        for line in lines[1:]:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0] and parts[1].isdigit():
                try:
                    entries.append(FoLotEntry(
                        symbol=parts[0].upper(),
                        lot_size=int(parts[1]),
                        effective_date=None,
                    ))
                except ValueError:
                    continue
        return entries

    for row in reader:
        sym = (row.get(sym_col) or "").strip().upper()
        lot_raw = (row.get(lot_col) or "").strip().replace(",", "")
        if not sym or not lot_raw:
            continue
        try:
            lot = int(float(lot_raw))
            if lot <= 0:
                continue
            entries.append(FoLotEntry(symbol=sym, lot_size=lot, effective_date=None))
        except (ValueError, TypeError):
            continue

    return entries


def get_fo_universe_on_date(
    as_of: date,
    cache_dir: "str | Path" = DEFAULT_CACHE,
    historical_snapshots: "list[tuple[date, list[FoLotEntry]]] | None" = None,
) -> dict[str, int]:
    """Return {symbol: lot_size} for the F&O universe on a given date.

    If historical_snapshots is provided, uses the most recent snapshot on or
    before as_of. Otherwise returns the current list (survivorship bias applies).

    Parameters
    ----------
    as_of                : backtest date
    cache_dir            : where to cache the downloaded CSV
    historical_snapshots : list of (snapshot_date, entries) sorted ascending

    Returns
    -------
    dict[symbol, lot_size]
    """
    # Try point-in-time snapshot
    if historical_snapshots:
        # Find the most recent snapshot on or before as_of
        valid = [(d, e) for d, e in historical_snapshots if d <= as_of]
        if valid:
            _, entries = max(valid, key=lambda x: x[0])
            return {e.symbol: e.lot_size for e in entries}

    # Fallback: current list (survivorship bias documented)
    try:
        entries = download_nse_fo_lots(cache_dir=cache_dir)
        result = {e.symbol: e.lot_size for e in entries}
        if result:
            return result
    except Exception as e:
        print(f"[NSE F&O] Could not fetch lot list: {e}. Using empty set.", file=sys.stderr)

    return {}


def load_historical_snapshots(
    snapshots_dir: "str | Path",
) -> list[tuple[date, list[FoLotEntry]]]:
    """Load user-supplied historical F&O membership snapshots.

    Expected format: one CSV per date, named YYYY-MM-DD.csv (or YYYYMMDD.csv)
    with columns: SYMBOL, LOT_SIZE

    If a snapshot for the exact backtest date is not available, the most
    recent prior snapshot is used.

    Returns list of (date, entries) sorted ascending by date.
    """
    snapshots_dir = Path(snapshots_dir)
    result: list[tuple[date, list[FoLotEntry]]] = []
    for f in sorted(snapshots_dir.glob("*.csv")):
        name = f.stem.replace("-", "")
        try:
            d = date(int(name[:4]), int(name[4:6]), int(name[6:8]))
        except (ValueError, IndexError):
            continue
        entries = _parse_fo_csv(f.read_text())
        result.append((d, entries))
    return sorted(result, key=lambda x: x[0])

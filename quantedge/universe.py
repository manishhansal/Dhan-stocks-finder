"""F&O universe from Dhan's public instrument master: every stock future, plus supported index derivatives.

Index Data Architecture
-----------------------
Three categories of instrument are maintained separately:

A. INDEX SPOT  — price, range, momentum, structure (IDX_I security).
   Not all spot indices have traded volume, OI, or order-book depth.

B. INDEX FUTURES — traded volume, RVOL, OI, futures VWAP, bid/ask depth.
   Used as the volume/OI source when available and sufficiently liquid.

C. INDEX OPTIONS — CE/PE premiums, IV, option chain, greeks, strike liquidity.
   Selected from the nearest eligible expiry per validated policy.

FnoStock.data_mode tracks which data sources are live for each index:
  FUTURES  — full futures data: price, volume, OI all from the futures contract.
  SPOT_FUTURES — price from spot IDX_I; volume/OI from own futures contract.
  SPOT_PROXY   — price from spot IDX_I; volume/OI from a named proxy instrument.
                 Retained for backward compatibility with existing SENSEX config.
                 WARNING: proxy volume is not genuine participation in this index.
  SPOT_ONLY    — price from spot IDX_I only; volume/OI unavailable.
                 Degraded-data mode; volume/OI gates are bypassed.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from pathlib import Path

import pandas as pd
import requests

MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"


class IndexStatus(StrEnum):
    """Runtime status of a configured index instrument.

    Every configured index must have an explicit status — no index silently
    disappears from the scanner.  The dashboard displays the status so a
    trader always knows why a given index is or is not generating signals.

    Transitions (set by LiveEngine._refresh_index_status):
        AVAILABLE            — instrument mapped, historical data present, warming up
        WARMING_UP           — candle context building (insufficient history yet)
        DATA_UNAVAILABLE     — API returned no data for this index
        INSTRUMENT_MAPPING_FAILED — security ID not found in instrument master
        OPTION_CONTRACT_UNAVAILABLE — no eligible option expiry found
        READY                — full warm-up complete; eligible for signal generation
        DEGRADED             — partial data (e.g. spot only, no futures volume)
        DISABLED             — explicitly disabled via configuration
    """
    AVAILABLE                  = "AVAILABLE"
    WARMING_UP                 = "WARMING_UP"
    DATA_UNAVAILABLE           = "DATA_UNAVAILABLE"
    INSTRUMENT_MAPPING_FAILED  = "INSTRUMENT_MAPPING_FAILED"
    OPTION_CONTRACT_UNAVAILABLE = "OPTION_CONTRACT_UNAVAILABLE"
    READY                      = "READY"
    DEGRADED                   = "DEGRADED"
    DISABLED                   = "DISABLED"


class IndexDataMode(StrEnum):
    """Data sourcing mode for a configured index.

    Set at startup and updated dynamically as data availability changes.
    Determines which analytical gates apply during signal evaluation.
    """
    FUTURES       = "FUTURES"       # all data from own futures contract
    SPOT_FUTURES  = "SPOT_FUTURES"  # price from spot IDX_I; vol/OI from own futures
    SPOT_PROXY    = "SPOT_PROXY"    # price from spot IDX_I; vol/OI from named proxy (deprecated)
    SPOT_ONLY     = "SPOT_ONLY"     # price from spot IDX_I; vol/OI unavailable


# INDEX_SPECS: (symbol, exchange, IDX_I_security_id, spot_priced, proxy_symbol)
#
# spot_priced=False: use own futures contract for all OHLCV+OI (liquid indices).
# spot_priced=True : use spot IDX_I for price; volume/OI from proxy_symbol or own futures.
#
# SENSEX: BSE SENSEX futures can be thin; preferred approach is spot price + BSE futures for vol/OI.
#   proxy_symbol="NIFTY" is kept for backward compatibility — the system will first try SENSEX's
#   own BSE futures, then fall back to the NIFTY proxy if configured and available.
#
# FINNIFTY / MIDCPNIFTY: NSE weekly options with dedicated liquid futures — no proxy needed.
#
# IDX_I security IDs are Dhan platform identifiers for the spot index feed, not the futures
# UNDERLYING_SECURITY_ID from the instrument master. These are distinct on Dhan.
INDEX_SPECS = (
    # symbol,       exch,  idx_id,  spot_priced, proxy_symbol
    ("NIFTY",       "NSE", "13",    False,       None),
    ("BANKNIFTY",   "NSE", "25",    False,       None),
    ("SENSEX",      "BSE", "51",    True,        "NIFTY"),   # proxy kept for backward compat
    ("FINNIFTY",    "NSE", "27",    False,       None),
    ("MIDCPNIFTY",  "NSE", "442",   False,       None),
)


@dataclass(frozen=True)
class FnoStock:
    symbol: str
    fut_security_id: str
    fut_expiry: date
    lot_size: int                       # option lot size (equals the future lot for stocks)
    eq_security_id: str                 # option-chain underlying id (NSE_EQ id for stocks, IDX_I id for indices)
    kind: str = "STOCK"                 # STOCK or INDEX
    fut_segment: str = "NSE_FNO"
    fut_instrument: str = "FUTSTK"
    under_seg: str = "NSE_EQ"           # option-chain underlying segment
    opt_segment: str = "NSE_FNO"        # where the option contracts trade
    opt_instrument: str = "OPTSTK"
    spot_id: str | None = None          # IDX_I id when price comes from the index spot (SENSEX)
    proxy_symbol: str | None = None     # symbol whose future supplies volume and OI (SENSEX -> NIFTY)
    # Data mode: FUTURES, SPOT_FUTURES, SPOT_PROXY, SPOT_ONLY
    # Determined at startup from INDEX_SPECS and actual data availability.
    # Using default_factory=lambda to allow mutation on load (dataclass is frozen for identity but
    # data_mode is set once at construction; use a separate mutable wrapper in production if needed).
    data_mode: str = IndexDataMode.FUTURES

    @property
    def is_index(self) -> bool:
        return self.kind == "INDEX"

    @property
    def is_spot_priced(self) -> bool:
        """True when price comes from the spot IDX_I feed (not from own futures)."""
        return self.spot_id is not None

    @property
    def has_independent_volume(self) -> bool:
        """True when volume/OI data is available without relying on a proxy instrument."""
        return self.data_mode in (IndexDataMode.FUTURES, IndexDataMode.SPOT_FUTURES)


def load_master(today: date, refresh: bool = False) -> pd.DataFrame:
    CACHE_DIR.mkdir(exist_ok=True)
    path = CACHE_DIR / f"scrip_master_{today.isoformat()}.csv"
    if refresh or not path.exists():
        r = requests.get(MASTER_URL, timeout=60)
        r.raise_for_status()
        path.write_bytes(r.content)
        for old in CACHE_DIR.glob("scrip_master_*.csv"):
            if old != path:
                old.unlink()
    usecols = ["EXCH_ID", "SEGMENT", "SECURITY_ID", "INSTRUMENT", "UNDERLYING_SECURITY_ID",
               "UNDERLYING_SYMBOL", "SYMBOL_NAME", "LOT_SIZE", "SM_EXPIRY_DATE"]
    return pd.read_csv(io.BytesIO(path.read_bytes()), usecols=usecols, dtype=str)


def _with_expiry(df: pd.DataFrame, today: date) -> pd.DataFrame:
    df = df.copy()
    df["expiry"] = pd.to_datetime(df.SM_EXPIRY_DATE, errors="coerce").dt.date
    df = df.dropna(subset=["expiry"])
    return df[df.expiry >= today].sort_values("expiry")


def _pick_future(rows: pd.DataFrame, today: date, roll_days: int):
    rows = list(rows.itertuples())
    if not rows:
        return None
    pick = rows[0]
    if (pick.expiry - today).days < roll_days and len(rows) > 1:
        pick = rows[1]  # avoid rollover-distorted OI and a thin expiring contract
    return pick


def stock_entries(m: pd.DataFrame, today: date, roll_days: int = 2) -> list[FnoStock]:
    """One entry per F&O stock: the nearest stock future that is not about to expire."""
    f = m[(m.EXCH_ID == "NSE") & (m.SEGMENT == "D") & (m.INSTRUMENT == "FUTSTK")]
    f = f[~f.SYMBOL_NAME.str.contains("TEST", case=False, na=False)
          & ~f.UNDERLYING_SYMBOL.str.contains("TEST", case=False, na=False)]
    f = _with_expiry(f.dropna(subset=["UNDERLYING_SECURITY_ID"]), today)
    out: list[FnoStock] = []
    for sym, g in f.groupby("UNDERLYING_SYMBOL", sort=True):
        pick = _pick_future(g, today, roll_days)
        out.append(FnoStock(symbol=sym, fut_security_id=str(pick.SECURITY_ID), fut_expiry=pick.expiry,
                            lot_size=int(float(pick.LOT_SIZE)),
                            eq_security_id=str(int(float(pick.UNDERLYING_SECURITY_ID)))))
    return out


def index_entries(m: pd.DataFrame, today: date, roll_days: int = 2, min_dte: int = 2) -> list[FnoStock]:
    """Build FnoStock entries for every index listed in INDEX_SPECS that has valid master data.

    Indices are returned in INDEX_SPECS order so proxy instruments load before their users.
    Indices missing futures or option rows are silently skipped (logged to stderr by callers).

    Data mode assignment:
      FUTURES       — spot_priced=False and own futures found
      SPOT_FUTURES  — spot_priced=True and proxy_symbol=None (uses own futures for vol/OI)
      SPOT_PROXY    — spot_priced=True and proxy_symbol set (deprecated; uses named proxy)
      SPOT_ONLY     — spot_priced=True but no futures available (degraded)
    """
    out: list[FnoStock] = []
    for sym, exch, idx_id, from_spot, proxy in INDEX_SPECS:
        fut = _with_expiry(m[(m.EXCH_ID == exch) & (m.INSTRUMENT == "FUTIDX") & (m.UNDERLYING_SYMBOL == sym)], today)
        opt = _with_expiry(m[(m.EXCH_ID == exch) & (m.INSTRUMENT == "OPTIDX") & (m.UNDERLYING_SYMBOL == sym)], today)
        pick = _pick_future(fut, today, roll_days)
        if pick is None or opt.empty:
            continue
        # lot size of the option series that will be traded (nearest expiry at least min_dte away)
        tradable = opt[[(e - today).days >= min_dte for e in opt.expiry]]
        lot_rows = tradable if not tradable.empty else opt
        lot = int(float(lot_rows[lot_rows.expiry == lot_rows.expiry.iloc[0]].LOT_SIZE.mode().iloc[0]))
        seg = "BSE_FNO" if exch == "BSE" else "NSE_FNO"

        # Determine data mode
        if not from_spot:
            data_mode = IndexDataMode.FUTURES
        elif proxy:
            data_mode = IndexDataMode.SPOT_PROXY   # uses named proxy for vol/OI
        else:
            # spot_priced=True, no proxy: will try own futures for vol/OI at runtime
            # Mark as SPOT_FUTURES (may degrade to SPOT_ONLY if BSE futures are thin)
            data_mode = IndexDataMode.SPOT_FUTURES

        out.append(FnoStock(symbol=sym, fut_security_id=str(pick.SECURITY_ID), fut_expiry=pick.expiry, lot_size=lot,
                            eq_security_id=idx_id, kind="INDEX", fut_segment=seg, fut_instrument="FUTIDX",
                            under_seg="IDX_I", opt_segment=seg, opt_instrument="OPTIDX",
                            spot_id=idx_id if from_spot else None, proxy_symbol=proxy,
                            data_mode=data_mode))
    return out


def build_universe(today: date, roll_days: int = 2, refresh: bool = False, include_indices: bool = True,
                   min_dte: int = 2) -> list[FnoStock]:
    """Indices first (NIFTY must load before SENSEX, which borrows its volume/OI), then all F&O stocks."""
    m = load_master(today, refresh)
    idx = index_entries(m, today, roll_days, min_dte) if include_indices else []
    return idx + stock_entries(m, today, roll_days)

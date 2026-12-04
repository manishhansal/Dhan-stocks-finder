"""F&O universe from Dhan's public instrument master: every stock future, plus NIFTY, BANKNIFTY and SENSEX."""
from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd
import requests

MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"

# Index entries. NIFTY and BANKNIFTY futures are liquid, so they are scanned like stocks.
# The SENSEX future on BSE is too thin (5m candles often have zero volume and its price goes stale), so
# SENSEX is priced from the SENSEX index itself and its volume/OI confirmation comes from the NIFTY future.
INDEX_SPECS = (
    # symbol,     exch,  index id, price from spot, volume/OI proxy
    ("NIFTY", "NSE", "13", False, None),
    ("BANKNIFTY", "NSE", "25", False, None),
    ("SENSEX", "BSE", "51", True, "NIFTY"),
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

    @property
    def is_index(self) -> bool:
        return self.kind == "INDEX"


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
    """NIFTY, BANKNIFTY, SENSEX. Proxy sources come first in INDEX_SPECS, so they load before their users."""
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
        out.append(FnoStock(symbol=sym, fut_security_id=str(pick.SECURITY_ID), fut_expiry=pick.expiry, lot_size=lot,
                            eq_security_id=idx_id, kind="INDEX", fut_segment=seg, fut_instrument="FUTIDX",
                            under_seg="IDX_I", opt_segment=seg, opt_instrument="OPTIDX",
                            spot_id=idx_id if from_spot else None, proxy_symbol=proxy))
    return out


def build_universe(today: date, roll_days: int = 2, refresh: bool = False, include_indices: bool = True,
                   min_dte: int = 2) -> list[FnoStock]:
    """Indices first (NIFTY must load before SENSEX, which borrows its volume/OI), then all F&O stocks."""
    m = load_master(today, refresh)
    idx = index_entries(m, today, roll_days, min_dte) if include_indices else []
    return idx + stock_entries(m, today, roll_days)

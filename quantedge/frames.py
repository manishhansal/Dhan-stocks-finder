"""Fetching the 5m candle frame for any instrument in the universe (stock future, index future, or spot index
with a proxy for volume/OI), shared by the candle scan and the live engine."""
from __future__ import annotations

from datetime import timedelta

import pandas as pd

from .config import Config
from .dhan_client import DhanClient
from .universe import FnoStock


def fetch_frame(client: DhanClient, st: FnoStock, cfg: Config, now: pd.Timestamp,
                frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """5m candles with an `oi` column. For a spot-priced index (SENSEX) the OHLC comes from the index and the
    volume / OI from the proxy's already-fetched future frame; returns an empty frame if the proxy is missing."""
    start = (now - timedelta(days=cfg.lookback_days)).replace(hour=9, minute=15, second=0, microsecond=0)
    s, e = start.to_pydatetime().replace(tzinfo=None), now.to_pydatetime().replace(tzinfo=None)
    if st.spot_id is None:
        return client.intraday(st.fut_security_id, st.fut_segment, st.fut_instrument, cfg.interval_min, s, e, oi=True)
    spot = client.intraday(st.spot_id, "IDX_I", "INDEX", cfg.interval_min, s, e, oi=False)
    proxy = frames.get(st.proxy_symbol or "")
    return merge_proxy(spot, proxy)


def fetch_frame_m15(client: DhanClient, st: FnoStock, cfg: Config, now: pd.Timestamp,
                    frames_m15: dict[str, pd.DataFrame]) -> pd.DataFrame | None:
    """15-minute candles for trend-alignment context.

    Uses cfg.m15_lookback_days days of history (default 3 days is enough for warm-up).
    For spot-priced indices (SENSEX), uses the same proxy as the 5m frame but at 15m interval.
    Returns None on API error so the caller can skip the 15m gate gracefully.
    """
    start = (now - timedelta(days=cfg.m15_lookback_days)).replace(
        hour=9, minute=15, second=0, microsecond=0
    )
    s, e = start.to_pydatetime().replace(tzinfo=None), now.to_pydatetime().replace(tzinfo=None)
    try:
        if st.spot_id is None:
            return client.intraday(st.fut_security_id, st.fut_segment, st.fut_instrument, 15, s, e, oi=False)
        spot = client.intraday(st.spot_id, "IDX_I", "INDEX", 15, s, e, oi=False)
        proxy_m15 = frames_m15.get(st.proxy_symbol or "")
        if proxy_m15 is None:
            # Build a minimal proxy-compatible frame: only close matters for EMA trend
            return spot[["open", "high", "low", "close"]].assign(volume=0, oi=0) if not spot.empty else None
        return merge_proxy(spot, proxy_m15)
    except Exception:
        return None


def merge_proxy(spot: pd.DataFrame, proxy: pd.DataFrame | None) -> pd.DataFrame:
    """Index OHLC + proxy future volume/OI on matching bar times. Bars without a proxy bar are dropped."""
    if spot is None or spot.empty or proxy is None or proxy.empty:
        return pd.DataFrame()
    out = spot[["open", "high", "low", "close"]].join(proxy[["volume", "oi"]], how="inner")
    return out.astype(float)

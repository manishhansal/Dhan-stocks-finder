"""Fetching the 5m candle frame for any instrument in the universe (stock future, index future, or spot index
with a proxy for volume/OI), shared by the candle scan and the live engine.

Data-mode notes
---------------
FUTURES / SPOT_FUTURES
    volume and OI come from a real futures contract — all analytical gates apply.

SPOT_PROXY (SENSEX → NIFTY proxy, deprecated)
    volume and OI come from a named proxy instrument. The proxy's volume is genuine
    participation in that proxy, NOT in the spot-priced index.

SPOT_ONLY
    merge_proxy() is called with proxy=None. The returned frame has volume=0 and oi=0.
    Callers (signals.py, live.py) must skip volume/OI-dependent gates when volume=0.
    Price-based analysis (trend, structure, momentum) continues normally.
"""
from __future__ import annotations

from datetime import timedelta

import pandas as pd

from .config import Config
from .dhan_client import DhanClient
from .universe import FnoStock, IndexDataMode


def fetch_frame(client: DhanClient, st: FnoStock, cfg: Config, now: pd.Timestamp,
                frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """5m candles with an `oi` column.

    For a spot-priced index (SENSEX/BANKEX):
      1. Fetch spot OHLC from IDX_I.
      2. Try to merge with the proxy's already-loaded frame (SPOT_PROXY mode).
      3. If proxy is None (SPOT_FUTURES), merge with own futures frame if already loaded.
      4. If no volume/OI source is available, return spot OHLC with volume=0, oi=0 (SPOT_ONLY).

    Returns an empty frame only when the spot price itself is unavailable.
    Volume=0, oi=0 is a valid return for degraded-data indices.
    """
    start = (now - timedelta(days=cfg.lookback_days)).replace(hour=9, minute=15, second=0, microsecond=0)
    s, e = start.to_pydatetime().replace(tzinfo=None), now.to_pydatetime().replace(tzinfo=None)
    if st.spot_id is None:
        # Futures-priced index or stock: use own futures contract directly
        return client.intraday(st.fut_security_id, st.fut_segment, st.fut_instrument, cfg.interval_min, s, e, oi=True)

    # Spot-priced index: price from IDX_I, volume/OI from proxy or own futures
    spot = client.intraday(st.spot_id, "IDX_I", "INDEX", cfg.interval_min, s, e, oi=False)
    if spot is None or spot.empty:
        return pd.DataFrame()

    # Determine volume/OI source
    proxy_frame: pd.DataFrame | None = None
    if st.proxy_symbol:
        # SPOT_PROXY: use named proxy's already-loaded frame (e.g. NIFTY for SENSEX)
        proxy_frame = frames.get(st.proxy_symbol)
    # Note: SPOT_FUTURES mode (proxy_symbol=None, spot_id set) would need own futures fetched
    # separately and passed here. For now, degrade gracefully to SPOT_ONLY when no proxy.
    # Warn once per instrument so the operator knows volume/OI gates will be bypassed.
    if st.spot_id and not st.proxy_symbol:
        import warnings as _w
        _w.warn(
            f"{st.symbol}: operating in SPOT_ONLY mode (no proxy_symbol configured). "
            "Volume and OI data are unavailable; all volume/OI-based gates will be skipped for this instrument. "
            "Configure a proxy_symbol to enable RVOL and OI scoring.",
            UserWarning,
            stacklevel=3,
        )

    return merge_proxy(spot, proxy_frame)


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
        proxy_m15 = frames_m15.get(st.proxy_symbol or "") if st.proxy_symbol else None
        if proxy_m15 is None:
            # Build a minimal proxy-compatible frame: only close matters for EMA trend
            return spot[["open", "high", "low", "close"]].assign(volume=0, oi=0) if not spot.empty else None
        return merge_proxy(spot, proxy_m15)
    except Exception:
        return None


def merge_proxy(spot: pd.DataFrame, proxy: pd.DataFrame | None) -> pd.DataFrame:
    """Index OHLC + proxy future volume/OI.

    When proxy is None or empty: return spot OHLC with volume=0, oi=0 (SPOT_ONLY degraded mode).
    This preserves all spot price bars so price-based analysis can continue.

    When proxy is provided: left-join on bar timestamp so spot bars without a matching proxy bar
    get volume=0, oi=0 instead of being dropped. This prevents gaps in a thin proxy contract from
    silently removing valid spot price observations.
    """
    if spot is None or spot.empty:
        return pd.DataFrame()
    out = spot[["open", "high", "low", "close"]].copy()
    if proxy is None or proxy.empty:
        # Degraded / SPOT_ONLY: no volume/OI source available
        out["volume"] = 0.0
        out["oi"] = 0.0
    else:
        # Left join: keep all spot bars; fill missing proxy bars with 0
        proxy_vol_oi = proxy[["volume", "oi"]]
        out = out.join(proxy_vol_oi, how="left")
        out[["volume", "oi"]] = out[["volume", "oi"]].fillna(0.0)
    return out.astype(float)


# ── TITAN: cash-equity frame fetcher ─────────────────────────────────────────

import math as _math_internal


def fetch_equity_frame(client: "DhanClient", eq_security_id: str, cfg: "Config",
                       now: pd.Timestamp,
                       lookback_days: int | None = None) -> pd.DataFrame:
    """Fetch NSE cash-equity 5m candles for TITAN strategy.

    Uses DhanClient.intraday(eq_security_id, "NSE_EQ", "EQUITY", ...) — NOT futures.
    Returns a DataFrame with columns: open, high, low, close, volume.
    Index is tz-aware IST bar-open timestamps.

    Parameters
    ----------
    eq_security_id : str
        The NSE equity security ID (from FnoStock.eq_security_id).
    cfg : Config
        Uses cfg.lookback_days for history depth and cfg.interval_min (expected 5).
    now : pd.Timestamp
        Current tz-aware timestamp (IST).
    lookback_days : int | None
        Override the history lookback.  None → use max(cfg.lookback_days, 6).
        Pass 1 or 2 for the incremental warm-path fetch (only new bars needed).

    Notes
    -----
    - No OI column is returned; TITAN's stock engine does not use futures OI.
    - Bars are sorted chronologically and deduplicated by timestamp.
    - Invalid bars (non-finite prices, negative volume, impossible H/L) are dropped.
    """
    if lookback_days is not None:
        lookback = max(lookback_days, 1)
    else:
        lookback = max(cfg.lookback_days, 6)  # at least 6 calendar days for 600-bar depth
    start = (now - timedelta(days=lookback)).replace(
        hour=9, minute=15, second=0, microsecond=0
    )
    s = start.to_pydatetime().replace(tzinfo=None)
    e = now.to_pydatetime().replace(tzinfo=None)

    df = client.intraday(eq_security_id, "NSE_EQ", "EQUITY", cfg.interval_min, s, e, oi=False)
    if df is None or df.empty:
        return pd.DataFrame()

    # Drop OI column if present (equity feed sometimes returns it as 0)
    df = df.drop(columns=["oi"], errors="ignore")

    # Validate and clean
    df = df.copy()
    for col in ("open", "high", "low", "close"):
        if col in df.columns:
            df = df[df[col].notna() & df[col].gt(0) & df[col].apply(
                lambda x: _math_internal.isfinite(float(x))
            )]
    if "volume" in df.columns:
        df["volume"] = df["volume"].clip(lower=0).fillna(0)
    if "high" in df.columns and "low" in df.columns:
        df = df[df["high"] >= df["low"]]
    df = df[~df.index.duplicated(keep="first")]
    df = df.sort_index()

    return df.astype(float, errors="ignore")

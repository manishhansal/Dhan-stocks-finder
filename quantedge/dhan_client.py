"""Thin, rate-limited DhanHQ v2 client. Read-only: no order endpoints are used."""
from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
import requests

BASE = "https://api.dhan.co/v2"
IST = ZoneInfo("Asia/Kolkata")
_EPOCH_1980 = 315532800  # some Dhan responses count seconds from 1980-01-01


class DhanError(RuntimeError):
    pass


class DhanAuthError(DhanError):
    pass


def normalize_timestamps(raw: list[float]) -> pd.DatetimeIndex:
    """Convert Dhan epoch values to tz-aware IST.

    Dhan has shipped both unix epoch and 1980-based epoch, and some feeds are
    IST-shifted. Try all combinations of base × shift and pick the one whose
    bars best fit 09:15-15:30 IST.
    """
    arr = pd.Series(raw, dtype="float64")
    # Always try both epoch bases: unix (0) and Dhan's 1980-based offset.
    # For recent dates both produce values > 1e9, so a numeric threshold cannot
    # reliably distinguish them — we let the market-hours hit count decide.
    base_candidates = [0.0, float(_EPOCH_1980)]
    best, best_hits = None, -1
    for base in base_candidates:
        for shift in (0, 19800, -19800):
            idx = pd.to_datetime(arr + base + shift, unit="s", utc=True).dt.tz_convert(IST)
            mins = idx.dt.hour * 60 + idx.dt.minute
            hits = int(((mins >= 9 * 60 + 15) & (mins <= 15 * 60 + 30)).sum())
            if hits > best_hits:
                best, best_hits = idx, hits
    return pd.DatetimeIndex(best)


class DhanClient:
    def __init__(self, client_id: str, access_token: str, data_interval_s: float = 0.25,
                 chain_interval_s: float = 3.2, timeout: float = 15.0):
        self.s = requests.Session()
        self.s.headers.update({
            "client-id": client_id,
            "access-token": access_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.timeout = timeout
        self._gap = {"data": data_interval_s, "chain": chain_interval_s, "quote": 1.1}
        self._last = {"data": 0.0, "chain": 0.0, "quote": 0.0}

    def set_credentials(self, client_id: str, access_token: str) -> None:
        self.s.headers.update({"client-id": client_id, "access-token": access_token})

    @property
    def client_id(self) -> str:
        """Return the client-id header value."""
        return self.s.headers.get("client-id", "")

    @property
    def access_token(self) -> str:
        """Return the access-token header value."""
        return self.s.headers.get("access-token", "")

    # ---- transport ----

    @staticmethod
    def _should_retry(status_code: int) -> bool:
        """True for transient server errors that warrant a retry.

        429 (rate-limited) and 5xx (server fault) are retried with back-off.
        4xx errors other than 401/403 are permanent failures and are NOT retried —
        retrying a bad-request or not-found will not change the outcome.
        """
        return status_code == 429 or status_code >= 500

    def _post(self, path: str, payload: dict, bucket: str = "data") -> Any:
        for attempt in range(4):
            wait = self._gap[bucket] - (time.monotonic() - self._last[bucket])
            if wait > 0:
                time.sleep(wait)
            self._last[bucket] = time.monotonic()
            try:
                r = self.s.post(f"{BASE}{path}", json=payload, timeout=self.timeout)
            except requests.RequestException as e:
                if attempt == 3:
                    raise DhanError(f"network error: {e}") from e
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError as _e:
                    raise DhanError(f"{path}: non-JSON body in 200 response: {_e}") from _e
            if r.status_code in (401, 403):
                raise DhanAuthError(f"auth failed ({r.status_code}): {r.text[:200]}")
            if self._should_retry(r.status_code):
                time.sleep(2.0 * (attempt + 1))
                continue
            # permanent non-retryable error (e.g. 400 bad request, 404 not found)
            raise DhanError(f"{path} -> {r.status_code}: {r.text[:300]}")
        raise DhanError(f"{path}: retries exhausted")

    # ---- endpoints ----
    def intraday(self, security_id: str, segment: str, instrument: str, interval_min: int,
                 start: datetime, end: datetime, oi: bool = True) -> pd.DataFrame:
        """POST /charts/intraday. Returns DataFrame indexed by IST bar-start time."""
        if start >= end:
            raise DhanError(
                f"intraday({security_id!r}): start ({start}) must be before end ({end}). "
                "Check for timezone misconfiguration or inverted date range."
            )
        body = self._post("/charts/intraday", {
            "securityId": str(security_id),
            "exchangeSegment": segment,
            "instrument": instrument,
            "interval": str(interval_min),
            "oi": oi,
            "fromDate": start.strftime("%Y-%m-%d %H:%M:%S"),
            "toDate": end.strftime("%Y-%m-%d %H:%M:%S"),
        })
        ts = body.get("timestamp") or body.get("start_Time") or []
        if not ts:
            return pd.DataFrame()
        df = pd.DataFrame({
            "open": body["open"], "high": body["high"], "low": body["low"],
            "close": body["close"], "volume": body["volume"],
        }, index=normalize_timestamps(ts))
        oi_vals = body.get("open_interest") or []
        df["oi"] = oi_vals if len(oi_vals) == len(df) else float("nan")
        df = df[~df.index.duplicated(keep="last")].sort_index().astype(float)
        return df

    def quote(self, instruments: dict[str, list[int]]) -> dict:
        """POST /marketfeed/quote: live LTP, volume, OI, VWAP, OHLC, depth for up to 1000 instruments.
        Limit is 1 request per second."""
        body = self._post("/marketfeed/quote", instruments, "quote")
        return body.get("data") or {}

    def expiry_list(self, underlying_id: str, underlying_seg: str) -> list[str]:
        body = self._post("/optionchain/expirylist",
                          {"UnderlyingScrip": int(underlying_id), "UnderlyingSeg": underlying_seg}, "chain")
        return list(body.get("data") or [])

    def option_chain(self, underlying_id: str, underlying_seg: str, expiry: str) -> dict:
        body = self._post("/optionchain", {"UnderlyingScrip": int(underlying_id),
                                           "UnderlyingSeg": underlying_seg, "Expiry": expiry}, "chain")
        return body.get("data") or {}

    # ---- derived / analytics ----

    def most_active_options(
        self,
        underlyings: list[dict],
        top_n: int = 20,
        sort_by: Literal["oi", "volume", "oi_change", "iv"] = "oi",
        expiry: str | None = None,
        min_dte: int = 0,
    ) -> pd.DataFrame:
        """Return the most active option contracts across one or more underlyings.

        Builds on the existing option_chain() and expiry_list() calls — no
        additional plan tier needed beyond the standard Data APIs subscription.

        Parameters
        ----------
        underlyings:
            List of dicts, each with keys:
              - ``id``   (str)  security ID of the underlying, e.g. ``"13"``
              - ``seg``  (str)  exchange segment, e.g. ``"IDX_I"`` or ``"NSE_FNO"``
              - ``name`` (str)  display label used in the returned DataFrame
        top_n:
            How many rows to return (after sorting). Default 20.
        sort_by:
            Ranking metric:
            - ``"oi"``        – absolute open interest (most held contracts)
            - ``"volume"``    – day's traded volume (most traded)
            - ``"oi_change"`` – OI change vs previous session (buildup / unwinding)
            - ``"iv"``        – implied volatility (highest IV strikes)
        expiry:
            If supplied, all underlyings use this exact expiry date (YYYY-MM-DD).
            If ``None`` the nearest available expiry at least ``min_dte`` days
            away is auto-selected per underlying.
        min_dte:
            Minimum days-to-expiry when auto-selecting. Default 0 (nearest).

        Returns
        -------
        pd.DataFrame
            Columns: underlying, expiry, strike, option_type, security_id,
            ltp, oi, oi_change, oi_change_pct, volume, iv, delta,
            bid, ask, spread_pct.
            Sorted descending by ``sort_by``; ties broken by ``oi``.
        """
        if not underlyings:
            return pd.DataFrame()

        rows: list[dict] = []
        today = date.today()

        for ul in underlyings:
            uid, useg, uname = str(ul["id"]), str(ul["seg"]), str(ul["name"])

            # --- pick expiry ---
            # A per-underlying "expiry" key skips the expiry_list() API call.
            # Useful for F&O stocks whose expiry is already known from the universe.
            if ul_expiry := ul.get("expiry"):
                chosen_expiry = ul_expiry
            elif expiry:
                chosen_expiry = expiry
            else:
                try:
                    expiries = self.expiry_list(uid, useg)
                except DhanError:
                    continue
                valid = sorted(
                    e for e in expiries
                    if e and (date.fromisoformat(e[:10]) - today).days >= min_dte
                )
                if not valid:
                    continue
                chosen_expiry = valid[0]

            # --- fetch chain ---
            try:
                data = self.option_chain(uid, useg, chosen_expiry)
            except DhanError:
                continue

            spot = float(data.get("last_price") or 0)
            oc = data.get("oc") or {}

            for strike_str, legs in oc.items():
                try:
                    strike = float(strike_str)
                except ValueError:
                    continue
                for opt_type, leg in (("CE", legs.get("ce")), ("PE", legs.get("pe"))):
                    if not leg:
                        continue
                    oi = float(leg.get("oi") or 0)
                    prev_oi = float(leg.get("previous_oi") or 0)
                    vol = float(leg.get("volume") or 0)
                    iv = float(leg.get("implied_volatility") or 0)
                    ltp = float(leg.get("last_price") or 0)
                    delta = float((leg.get("greeks") or {}).get("delta") or 0)
                    bid = float(leg.get("top_bid_price") or 0)
                    ask = float(leg.get("top_ask_price") or 0)
                    oi_change = oi - prev_oi
                    oi_change_pct = (oi_change / prev_oi * 100) if prev_oi > 0 else 0.0
                    spread_pct = (
                        (ask - bid) / ((ask + bid) / 2) * 100
                        if bid > 0 and ask > 0 else None
                    )
                    rows.append({
                        "underlying": uname,
                        "expiry": chosen_expiry,
                        "strike": strike,
                        "option_type": opt_type,
                        "security_id": int(leg.get("security_id") or 0),
                        "spot": spot,
                        "ltp": ltp,
                        "oi": oi,
                        "oi_change": oi_change,
                        "oi_change_pct": round(oi_change_pct, 2),
                        "volume": vol,
                        "iv": round(iv, 4),
                        "delta": round(delta, 5),
                        "bid": bid,
                        "ask": ask,
                        "spread_pct": round(spread_pct, 2) if spread_pct is not None else None,
                    })

        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows)
        # Drop deep OTM / zero-volume noise: require at least some OI or volume
        df = df[(df["oi"] > 0) | (df["volume"] > 0)].copy()

        sort_col = {
            "oi": "oi",
            "volume": "volume",
            "oi_change": "oi_change",
            "iv": "iv",
        }.get(sort_by, "oi")

        df = (
            df.sort_values([sort_col, "oi"], ascending=False)
              .head(top_n)
              .reset_index(drop=True)
        )
        return df

    def company_info(
        self,
        security_id: str,
        exchange_segment: str = "NSE_EQ",
        metrics: list[str] | None = None,
    ) -> dict:
        """POST /data/companyinfo — fundamental snapshot for an equity.

        Available on the standard Data APIs Plan (no Pro tier needed).

        Parameters
        ----------
        security_id:
            Dhan security ID, e.g. ``"2885"`` for RELIANCE.
        exchange_segment:
            ``"NSE_EQ"`` (default) or ``"BSE_EQ"``.
        metrics:
            Subset of ``["CO", "RATIOS", "SHP"]`` to fetch.
            - ``CO``     – market cap, sector, EPS, EBITDA, book value, 52-week range
            - ``RATIOS`` – PE, PB, ROE, ROCE, debt-to-equity, industry benchmarks
            - ``SHP``    – promoter %, FII %, DII %, public %
            Defaults to all three sections.

        Returns
        -------
        dict
            ``{"CO": {...}, "RATIOS": {...}, "SHP": {...}}`` — only the requested
            sections are present.  Returns ``{}`` on error.
        """
        if metrics is None:
            metrics = ["CO", "RATIOS", "SHP"]
        body = self._post("/data/companyinfo", {
            "securityId": str(security_id),
            "exchangeSegment": exchange_segment,
            "instrument": "EQUITY",
            "metrics": metrics,
        })
        return body.get("data") or {}

"""Deterministic mock Dhan client and trading client for testing.

Implements the same interface as DhanClient and DhanTradingClient without
making any real HTTP calls. All responses are deterministic given the
configured scenario.

Environment isolation guarantee: this module never reads or writes to
any production directory. All state is in-memory only.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


# ─── Scenario helpers ────────────────────────────────────────────────────────────

def _make_candles(
    start: pd.Timestamp,
    n_bars: int,
    *,
    base_price: float = 1000.0,
    direction: str = "flat",  # "up", "down", "flat", "choppy"
    atr_pct: float = 0.005,
    vol_base: int = 200_000,
    oi_base: int = 1_000_000,
    seed: int = 42,
) -> pd.DataFrame:
    """Generate synthetic OHLCV+OI candles for a given scenario.

    direction:
      "up"    – strong bullish drift with rising OI (long buildup)
      "down"  – strong bearish drift with rising OI (short buildup)
      "flat"  – low-noise sideways movement
      "choppy"– alternating up/down bars, low ER
      "breakout_up" – flat then strong breakout up
      "breakout_down" – flat then strong breakout down
    """
    rng = np.random.default_rng(seed)
    rows, idx = [], []
    px = base_price
    oi = float(oi_base)
    interval = pd.Timedelta(minutes=5)

    for i in range(n_bars):
        ts = start + i * interval
        noise = rng.normal(0, atr_pct * px * 0.5)

        if direction == "up":
            drift = atr_pct * px * 0.6
            oi_mult = 1.001 + rng.normal(0, 0.0003)
            vol_mult = 2.5 + rng.normal(0, 0.3)
        elif direction == "down":
            drift = -atr_pct * px * 0.6
            oi_mult = 1.001 + rng.normal(0, 0.0003)
            vol_mult = 2.5 + rng.normal(0, 0.3)
        elif direction == "choppy":
            drift = atr_pct * px * 0.3 * (1 if i % 2 == 0 else -1)
            oi_mult = 1.0 + rng.normal(0, 0.0002)
            vol_mult = 1.0 + rng.normal(0, 0.1)
        elif direction == "breakout_up":
            if i < n_bars * 0.6:
                drift = rng.normal(0, atr_pct * px * 0.1)
                vol_mult = 1.0 + rng.normal(0, 0.1)
                oi_mult = 1.0
            else:
                drift = atr_pct * px * 1.0
                vol_mult = 4.0 + rng.normal(0, 0.5)
                oi_mult = 1.003
        elif direction == "breakout_down":
            if i < n_bars * 0.6:
                drift = rng.normal(0, atr_pct * px * 0.1)
                vol_mult = 1.0 + rng.normal(0, 0.1)
                oi_mult = 1.0
            else:
                drift = -atr_pct * px * 1.0
                vol_mult = 4.0 + rng.normal(0, 0.5)
                oi_mult = 1.003
        else:  # flat
            drift = rng.normal(0, atr_pct * px * 0.2)
            oi_mult = 1.0 + rng.normal(0, 0.0001)
            vol_mult = 1.0 + rng.normal(0, 0.1)

        o = px
        c = px + drift + noise
        h = max(o, c) * (1 + abs(rng.normal(0, atr_pct * 0.3)))
        l = min(o, c) * (1 - abs(rng.normal(0, atr_pct * 0.3)))
        v = max(10_000, int(vol_base * vol_mult * (1 + abs(rng.normal(0, 0.15)))))
        oi *= max(0.95, oi_mult)

        rows.append((o, h, l, c, v, oi))
        idx.append(ts)
        px = c

    df = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume", "oi"],
                      index=pd.DatetimeIndex(idx))
    # Ensure OHLC integrity
    df["high"] = df[["open", "high", "low", "close"]].max(axis=1)
    df["low"] = df[["open", "high", "low", "close"]].min(axis=1)
    return df


def build_session_df(
    session_date: date,
    n_prev_days: int = 5,
    today_direction: str = "up",
    n_bars_today: int = 24,
    **kwargs,
) -> pd.DataFrame:
    """Build a multi-day candle DataFrame suitable for signals.analyze().

    n_prev_days quiet sessions + today with the given direction.
    Uses same interface as make_df in test_quantedge.py.
    """
    frames = []
    # Previous quiet days for warm-up (RVOL baseline, OI history)
    for d in range(n_prev_days):
        day = pd.Timestamp(session_date, tz=IST) - pd.Timedelta(days=n_prev_days - d)
        # Skip weekends
        if day.weekday() >= 5:
            continue
        start = day.replace(hour=9, minute=15, second=0)
        df_prev = _make_candles(start, 24, direction="flat", **kwargs)
        frames.append(df_prev)

    # Today's session
    today_start = pd.Timestamp(session_date, tz=IST).replace(hour=9, minute=15, second=0)
    df_today = _make_candles(today_start, n_bars_today, direction=today_direction, **kwargs)
    frames.append(df_today)

    return pd.concat(frames).sort_index()


def build_option_chain(
    spot: float,
    expiry: str,
    side: str = "LONG",
    *,
    atm_iv: float = 25.0,
    spread_pct: float = 1.0,
    oi_base: int = 100_000,
    above_vwap: bool = True,
    lot_size: int = 500,
) -> dict:
    """Build a synthetic option chain around spot price.

    Returns a dict in the same format as DhanClient.option_chain().
    """
    strikes = []
    atm = round(spot / 50) * 50  # nearest 50-point strike
    for offset in range(-6, 7):
        strikes.append(atm + offset * 50)

    oc = {}
    for k in strikes:
        moneyness = (spot - k) / spot
        # Black-Scholes approximation for ATM and near strikes
        d1_approx = moneyness / (atm_iv / 100 * 0.1)  # simplified

        # CE pricing
        ce_ltp = max(0.5, spot - k + (atm_iv / 100 * spot * 0.1) * max(0.0, 1.0 - abs(d1_approx)))
        ce_delta = max(0.05, min(0.95, 0.5 + 0.4 * moneyness / 0.1))
        ce_oi = int(oi_base * max(0.1, 1.0 - abs(moneyness) * 5))
        prev_ce_oi = int(ce_oi * (0.90 if side == "LONG" else 1.10))  # OI falling for CE in bull move
        ce_bid = max(0.1, ce_ltp * (1 - spread_pct / 200))
        ce_ask = ce_ltp * (1 + spread_pct / 200)
        # above_vwap=True means option LTP is ABOVE its session VWAP
        # So VWAP should be BELOW LTP: vwap = ltp * 0.95 when above_vwap
        ce_vwap = ce_ltp * (0.95 if above_vwap else 1.05)

        # PE pricing
        pe_ltp = max(0.5, k - spot + (atm_iv / 100 * spot * 0.1) * max(0.0, 1.0 - abs(d1_approx)))
        pe_delta = -max(0.05, min(0.95, 0.5 - 0.4 * moneyness / 0.1))
        pe_oi = int(oi_base * max(0.1, 1.0 - abs(moneyness) * 5))
        prev_pe_oi = int(pe_oi * (0.90 if side == "SHORT" else 1.10))
        pe_bid = max(0.1, pe_ltp * (1 - spread_pct / 200))
        pe_ask = pe_ltp * (1 + spread_pct / 200)
        pe_vwap = pe_ltp * (0.95 if (above_vwap and side == "SHORT") else 1.05)

        security_id_ce = str(10000 + int(k))
        security_id_pe = str(20000 + int(k))

        # Volume must exceed opt_min_vol_lots * lot_size (default=2*500=1000)
        # Use a higher base to ensure liquidity checks pass
        ce_vol = max(lot_size * 5, int(ce_oi * 0.05))
        pe_vol = max(lot_size * 5, int(pe_oi * 0.05))

        oc[f"{float(k):.6f}"] = {
            "ce": {
                "security_id": security_id_ce,
                "last_price": ce_ltp,
                "top_bid_price": ce_bid,
                "top_ask_price": ce_ask,
                "oi": ce_oi,
                "previous_oi": prev_ce_oi,
                "volume": ce_vol,
                "implied_volatility": atm_iv + abs(moneyness) * 10,
                "average_price": ce_vwap,
                "greeks": {
                    "delta": ce_delta,
                    "gamma": 0.002,
                    "theta": -1.5 - abs(moneyness),
                    "vega": 0.5,
                },
            },
            "pe": {
                "security_id": security_id_pe,
                "last_price": pe_ltp,
                "top_bid_price": pe_bid,
                "top_ask_price": pe_ask,
                "oi": pe_oi,
                "previous_oi": prev_pe_oi,
                "volume": pe_vol,
                "implied_volatility": atm_iv + abs(moneyness) * 10,
                "average_price": pe_vwap,
                "greeks": {
                    "delta": pe_delta,
                    "gamma": 0.002,
                    "theta": -1.5 - abs(moneyness),
                    "vega": 0.5,
                },
            },
        }

    return {"last_price": spot, "oc": oc}


# ─── Mock DhanClient ─────────────────────────────────────────────────────────────

class MockDhanClient:
    """Deterministic mock of DhanClient.

    Configured with pre-canned responses. Never makes HTTP calls.
    Raises DhanError on configured failure scenarios.
    """

    def __init__(
        self,
        session_date: date | None = None,
        scenarios: dict[str, dict] | None = None,
    ):
        self._date = session_date or date.today()
        self._scenarios = scenarios or {}
        self._quote_responses: dict[str, dict] = {}
        self._chain_data: dict[tuple, dict] = {}  # (security_id, expiry) -> chain
        self._expiry_data: dict[str, list[str]] = {}  # security_id -> expiry list
        self._intraday_data: dict[str, pd.DataFrame] = {}  # security_id -> DataFrame
        self.calls: list[dict] = []  # call log for assertion
        self._fail_next: dict[str, str | None] = {}  # endpoint -> error message
        self.orders: dict[str, dict] = {}  # order_id -> status
        self._order_counter = 0

    # ── Configuration API ────────────────────────────────────────────────────────

    def add_candle_data(self, security_id: str, df: pd.DataFrame) -> None:
        """Pre-configure candle data returned by intraday()."""
        self._intraday_data[str(security_id)] = df

    def add_option_chain(self, security_id: str, expiry: str, chain: dict) -> None:
        """Pre-configure option chain data."""
        self._chain_data[(str(security_id), expiry)] = chain

    def add_expiry_list(self, security_id: str, expiries: list[str]) -> None:
        self._expiry_data[str(security_id)] = expiries

    def add_quote(self, security_id: str, quote_data: dict) -> None:
        self._quote_responses[str(security_id)] = quote_data

    def set_fail(self, endpoint: str, error: str = "simulated error") -> None:
        """Make the next call to `endpoint` raise DhanError."""
        from quantedge.dhan_client import DhanError
        self._fail_next[endpoint] = error

    # ── DhanClient interface ─────────────────────────────────────────────────────

    def intraday(
        self, security_id: str, segment: str, instrument: str, interval_min: int,
        start: datetime, end: datetime, oi: bool = True
    ) -> pd.DataFrame:
        self.calls.append({"method": "intraday", "security_id": security_id})
        if "intraday" in self._fail_next:
            from quantedge.dhan_client import DhanError
            raise DhanError(self._fail_next.pop("intraday"))
        df = self._intraday_data.get(str(security_id))
        if df is None:
            return pd.DataFrame()
        # Filter to requested date range
        start_ts = pd.Timestamp(start, tz=IST)
        end_ts = pd.Timestamp(end, tz=IST)
        return df[(df.index >= start_ts) & (df.index <= end_ts)].copy()

    def quote(self, instruments: dict[str, list[int]]) -> dict:
        self.calls.append({"method": "quote", "instruments": instruments})
        if "quote" in self._fail_next:
            from quantedge.dhan_client import DhanError
            raise DhanError(self._fail_next.pop("quote"))
        result = {}
        for seg, ids in instruments.items():
            for sid in ids:
                key = str(sid)
                if key in self._quote_responses:
                    result[key] = self._quote_responses[key]
        return result

    def expiry_list(self, underlying_id: str, underlying_seg: str) -> list[str]:
        self.calls.append({"method": "expiry_list", "underlying_id": underlying_id})
        return self._expiry_data.get(str(underlying_id), [])

    def option_chain(self, underlying_id: str, underlying_seg: str, expiry: str) -> dict:
        self.calls.append({"method": "option_chain", "underlying_id": underlying_id, "expiry": expiry})
        if "option_chain" in self._fail_next:
            from quantedge.dhan_client import DhanError
            raise DhanError(self._fail_next.pop("option_chain"))
        return self._chain_data.get((str(underlying_id), expiry), {})

    def set_credentials(self, client_id: str, access_token: str) -> None:
        pass  # no-op for mock


# ─── Mock DhanTradingClient ───────────────────────────────────────────────────────

class MockTradingClient:
    """Deterministic mock of DhanTradingClient. Never places real orders."""

    def __init__(
        self,
        available_funds: float = 100_000.0,
        auto_fill: bool = True,
        fill_delay_polls: int = 0,
        reject_orders: bool = False,
        reject_reason: str = "MOCK_REJECT",
    ):
        self.available_funds = available_funds
        self.auto_fill = auto_fill
        self.fill_delay_polls = fill_delay_polls
        self.reject_orders = reject_orders
        self.reject_reason = reject_reason
        self._orders: dict[str, dict] = {}
        self._order_counter = 0
        self.call_log: list[dict] = []
        self._pending_fills: list[tuple[int, str]] = []  # (polls_remaining, order_id)

    def get_fund_limits(self):
        """Return FundLimits-compatible object."""
        from quantedge.dhan_trading_client import FundLimits
        return FundLimits(
            available_balance=self.available_funds,
            utilized_amount=0.0,
            collateral=0.0,
        )

    def place_order(
        self,
        security_id: str,
        exchange_segment: str,
        transaction_type: str,
        quantity: int,
        order_type: str,
        product_type: str,
        price: float,
        trigger_price: float = 0.0,
        validity: str = "DAY",
        correlation_id: str = "",
        **kwargs,
    ):
        """Simulate order placement. Returns PlaceOrderResult."""
        from quantedge.dhan_trading_client import PlaceOrderResult
        self.call_log.append({
            "method": "place_order",
            "security_id": security_id,
            "transaction_type": transaction_type,
            "quantity": quantity,
            "price": price,
            "correlation_id": correlation_id,
        })

        if self.reject_orders:
            return PlaceOrderResult(
                success=False,
                order_id="",
                correlation_id=correlation_id,
                error_message=self.reject_reason,
            )

        self._order_counter += 1
        order_id = f"MOCK-{self._order_counter:06d}"
        is_filled = self.auto_fill and self.fill_delay_polls == 0
        self._orders[order_id] = {
            "orderId": order_id,
            "orderStatus": "TRADED" if is_filled else "PENDING",
            "filledQty": quantity if is_filled else 0,
            "pendingQty": 0 if is_filled else quantity,
            "price": price,
            "quantity": quantity,
            "transactionType": transaction_type,
            "securityId": security_id,
        }

        if not is_filled and self.fill_delay_polls > 0:
            self._pending_fills.append((self.fill_delay_polls, order_id))

        return PlaceOrderResult(
            success=True,
            order_id=order_id,
            correlation_id=correlation_id,
        )

    def get_order_by_id(self, order_id: str) -> dict | None:
        self.call_log.append({"method": "get_order_by_id", "order_id": order_id})
        return self._orders.get(order_id)

    def cancel_order(self, order_id: str) -> bool:
        self.call_log.append({"method": "cancel_order", "order_id": order_id})
        if order_id in self._orders:
            self._orders[order_id]["orderStatus"] = "CANCELLED"
            return True
        return False

    def get_positions(self) -> list[dict]:
        self.call_log.append({"method": "get_positions"})
        return []

    def get_fund_limits(self):
        """Return FundLimits with configured available funds."""
        from quantedge.dhan_trading_client import FundLimits
        return FundLimits(
            available_balance=self.available_funds,
            sod_limit=0.0,
            collateral=0.0,
            receivable=0.0,
            utilized=0.0,
            blocked_payout=0.0,
            withdrawable=self.available_funds,
        )

    def advance_poll(self) -> None:
        """Simulate one poll cycle passing (for fill_delay_polls testing)."""
        still_pending = []
        for polls_left, oid in self._pending_fills:
            if polls_left <= 1:
                # Fill now
                if oid in self._orders:
                    qty = self._orders[oid]["quantity"]
                    self._orders[oid]["orderStatus"] = "TRADED"
                    self._orders[oid]["filledQty"] = qty
                    self._orders[oid]["pendingQty"] = 0
            else:
                still_pending.append((polls_left - 1, oid))
        self._pending_fills = still_pending

    def get_trade_book(self) -> list[dict]:
        return []


def _unused_helper() -> None:
    """Placeholder - from_quantedge_status removed (OrderStatus is a dataclass, not enum)."""
    pass


# ─── Scenario builder ────────────────────────────────────────────────────────────

class MarketScenario:
    """Pre-built deterministic scenarios for testing.

    Each scenario provides:
    - Multi-day candle data for a stock/index
    - Option chain data
    - Expected signal direction and option type
    - Profitable exit prices for end-to-end tests
    """

    @staticmethod
    def bullish_breakout(
        session_date: date,
        symbol: str = "TEST",
        security_id: str = "1",
        underlying_id: str = "2",
        lot_size: int = 500,
        base_price: float = 1000.0,
        n_prev_days: int = 5,
    ) -> tuple[MockDhanClient, dict]:
        """Strong bullish breakout: should generate LONG CE signal."""
        client = MockDhanClient(session_date=session_date)
        df = build_session_df(
            session_date, n_prev_days, "up", n_bars_today=24,
            base_price=base_price, vol_base=200_000, oi_base=1_000_000,
        )
        client.add_candle_data(security_id, df)

        spot = float(df.close.iloc[-1])
        expiry = (session_date + timedelta(days=7)).isoformat()
        chain = build_option_chain(spot, expiry, "LONG", lot_size=lot_size)
        client.add_option_chain(underlying_id, expiry, chain)
        client.add_expiry_list(underlying_id, [expiry])

        return client, {
            "symbol": symbol,
            "security_id": security_id,
            "underlying_id": underlying_id,
            "lot_size": lot_size,
            "expected_direction": "LONG",
            "expected_option_type": "CE",
            "spot": spot,
            "expiry": expiry,
            "df": df,
        }

    @staticmethod
    def bearish_breakdown(
        session_date: date,
        symbol: str = "TEST",
        security_id: str = "1",
        underlying_id: str = "2",
        lot_size: int = 500,
        base_price: float = 1000.0,
        n_prev_days: int = 5,
    ) -> tuple[MockDhanClient, dict]:
        """Strong bearish breakdown: should generate SHORT PE signal."""
        client = MockDhanClient(session_date=session_date)
        df = build_session_df(
            session_date, n_prev_days, "down", n_bars_today=24,
            base_price=base_price, vol_base=200_000, oi_base=1_000_000,
        )
        client.add_candle_data(security_id, df)

        spot = float(df.close.iloc[-1])
        expiry = (session_date + timedelta(days=7)).isoformat()
        chain = build_option_chain(spot, expiry, "SHORT", lot_size=lot_size)
        client.add_option_chain(underlying_id, expiry, chain)
        client.add_expiry_list(underlying_id, [expiry])

        return client, {
            "symbol": symbol,
            "security_id": security_id,
            "underlying_id": underlying_id,
            "lot_size": lot_size,
            "expected_direction": "SHORT",
            "expected_option_type": "PE",
            "spot": spot,
            "expiry": expiry,
            "df": df,
        }

    @staticmethod
    def sideways_market(
        session_date: date,
        symbol: str = "TEST",
        security_id: str = "1",
        underlying_id: str = "2",
        lot_size: int = 500,
        base_price: float = 1000.0,
    ) -> tuple[MockDhanClient, dict]:
        """Choppy sideways market: should NOT generate signal."""
        client = MockDhanClient(session_date=session_date)
        df = build_session_df(
            session_date, 5, "choppy", n_bars_today=24,
            base_price=base_price, vol_base=100_000, oi_base=1_000_000,
        )
        client.add_candle_data(security_id, df)

        spot = float(df.close.iloc[-1])
        expiry = (session_date + timedelta(days=7)).isoformat()
        chain = build_option_chain(spot, expiry, "LONG", lot_size=lot_size)
        client.add_option_chain(underlying_id, expiry, chain)
        client.add_expiry_list(underlying_id, [expiry])

        return client, {
            "symbol": symbol,
            "security_id": security_id,
            "underlying_id": underlying_id,
            "lot_size": lot_size,
            "expected_direction": None,
            "spot": spot,
            "expiry": expiry,
            "df": df,
        }

    @staticmethod
    def bullish_vwap_reclaim(
        session_date: date,
        symbol: str = "TEST",
        security_id: str = "1",
        underlying_id: str = "2",
        lot_size: int = 500,
        base_price: float = 1000.0,
    ) -> tuple[MockDhanClient, dict]:
        """VWAP reclaim scenario: price dips below VWAP then recovers strongly."""
        client = MockDhanClient(session_date=session_date)
        rng = np.random.default_rng(99)
        bars = []
        idx = []
        px = base_price
        oi = 1_000_000.0
        # 5 prev days quiet
        for d in range(5):
            day = pd.Timestamp(session_date, tz=IST) - pd.Timedelta(days=5 - d)
            if day.weekday() >= 5:
                continue
            for b in range(24):
                ts = day.replace(hour=9, minute=15) + pd.Timedelta(minutes=5 * b)
                o = px
                c = px + rng.normal(0, px * 0.003)
                h, l = max(o, c) * 1.001, min(o, c) * 0.999
                v = int(200_000 * (1 + abs(rng.normal(0, 0.1))))
                oi *= 1.0
                bars.append((o, h, l, c, v, oi))
                idx.append(ts)
                px = c
        # Today: initial dip then strong recovery
        today = pd.Timestamp(session_date, tz=IST)
        for b in range(24):
            ts = today.replace(hour=9, minute=15) + pd.Timedelta(minutes=5 * b)
            o = px
            if b < 6:
                # Dip phase: price falls
                drift = -px * 0.003
                vol_m = 1.5
                oi_m = 1.001
            elif b < 10:
                # Transition: flatten
                drift = rng.normal(0, px * 0.001)
                vol_m = 1.5
                oi_m = 1.0
            else:
                # Recovery: strong move up with volume
                drift = px * 0.007
                vol_m = 3.5 + rng.normal(0, 0.3)
                oi_m = 1.002
            c = px + drift + rng.normal(0, px * 0.001)
            h, l = max(o, c) * 1.001, min(o, c) * 0.999
            v = int(200_000 * vol_m * (1 + abs(rng.normal(0, 0.1))))
            oi *= oi_m
            bars.append((o, h, l, c, v, oi))
            idx.append(ts)
            px = c

        df = pd.DataFrame(bars, columns=["open", "high", "low", "close", "volume", "oi"],
                          index=pd.DatetimeIndex(idx))
        df["high"] = df[["open", "high", "low", "close"]].max(axis=1)
        df["low"] = df[["open", "high", "low", "close"]].min(axis=1)
        client.add_candle_data(security_id, df)

        spot = float(df.close.iloc[-1])
        expiry = (session_date + timedelta(days=7)).isoformat()
        chain = build_option_chain(spot, expiry, "LONG", lot_size=lot_size)
        client.add_option_chain(underlying_id, expiry, chain)
        client.add_expiry_list(underlying_id, [expiry])

        return client, {
            "symbol": symbol, "security_id": security_id,
            "underlying_id": underlying_id, "lot_size": lot_size,
            "expected_direction": "LONG", "expected_option_type": "CE",
            "spot": spot, "expiry": expiry, "df": df,
        }


# ─── Fake live signal for paper trading tests ────────────────────────────────────

def make_fake_live_signal(
    symbol: str = "TEST",
    side: str = "LONG",
    ask: float = 20.0,
    lot: int = 500,
    stop_pct: float = 0.09,  # RC-4 FIX: 9% gives risk=(20×0.09×500)=₹900 ≤ ₹1,000 natural limit
    is_index: bool = False,
    signal_id: str | None = None,
    opt_quality_above_vwap: bool = True,
    rvol: float = 2.0,
    rank: float = 80.0,
    spread_pct: float = 1.5,
    oi: int = 100_000,
    security_id: str = "9999",
    n_lots: int = 1,
) -> object:
    """Build a minimal LiveSignal-compatible object for paper trading tests.

    Does NOT touch any production dependency or network. Used in isolated unit tests.
    """
    from datetime import date as _date
    from quantedge.universe import FnoStock
    from quantedge.states import OptionQuality

    stop = round(ask * (1 - stop_pct), 2)
    opt = {
        "name": f"25 Dec 2026 1000 {'CE' if side == 'LONG' else 'PE'}",
        "type": "CE" if side == "LONG" else "PE",
        "strike": 1000.0,
        "expiry": "2026-12-25",
        "security_id": security_id,
        "segment": "NSE_FNO",
        "instrument": "OPTSTK",
        "lot": lot,
        "entry": ask,
        "stop": stop,
        "t1": ask * 1.4,
        "t2": ask * 2.0,
        "rr_t1": 1.5,
        "rr_t2": 3.0,
        "ltp": ask,
        "bid": ask - 0.5,
        "ask": ask,
        "spread_pct": spread_pct,
        "oi": oi,
        "volume": max(100, int(oi * 0.05)),
        "cost_per_lot": ask * lot,
        "max_loss_per_lot": (ask - stop) * lot,
        "above_vwap": opt_quality_above_vwap,
        "vwap_opt": ask * 0.95 if opt_quality_above_vwap else ask * 1.05,
    }

    kind = "INDEX" if is_index else "STOCK"
    expiry_date = _date(2026, 12, 25)
    stock = FnoStock(symbol, "1", expiry_date, lot, "2", kind=kind)

    class FakeLiveSignal:
        pass

    sig = FakeLiveSignal()
    sig.side = side
    sig.rank = rank
    sig.option = opt
    sig.option_ltp = ask
    sig.opt_quality = OptionQuality.ABOVE_VWAP if opt_quality_above_vwap else OptionQuality.BUYER_TRAP
    sig.signal_id = signal_id or str(uuid.uuid4())
    sig.stock = stock
    sig.option_vwap = ask * 0.95 if opt_quality_above_vwap else None
    sig.ce_directional_factor = 0.5 if side == "LONG" else -0.5
    sig.pe_directional_factor = -0.5 if side == "LONG" else 0.5
    sig.base_composite = 70.0 if side == "LONG" else -70.0

    class FakeEv:
        passes = True
        rvol = 2.0
        activity = 70.0
        vel = 1.0
        burst = 2.0
        comps = {}
        oi_state = "LONG BUILDUP"
        oi_chg_pct = 0.0
        fails = []

    sig.ev = FakeEv()
    sig.ev.rvol = rvol
    return sig

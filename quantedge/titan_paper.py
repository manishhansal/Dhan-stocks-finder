# -*- coding: utf-8 -*-
"""TITAN paper trading adapter — wires TitanSetup → paper position ledger.

SAFETY CONTRACT
---------------
Every code path in this module is PAPER_ONLY.
This module must NEVER call any live order, broker REST, live-mirror callback
or live-trading client. All positions carry strategy_id=TITAN_FO_5M and
execution_scope=PAPER_ONLY.

The main entry point is TitanPaperAdapter which:
  1. Receives confirmed TitanSetup objects at stage 6 (all checks passed).
  2. Fetches the option chain for the underlying via the read-only client.
  3. Calls pick_expiry / pick_option to select a CE (for BUY) or PE (for SELL).
  4. Validates option quote freshness, portfolio limits, daily loss cap.
  5. Simulates a fill at ask + adverse slippage.
  6. Opens a TitanPaperPosition and persists to the TITAN paper journal.
  7. Rejects if any check fails (never retries stale intent or converts a
     paper position to a live order).

Stage Gate
----------
Only stage-6 setups enter the execution path:
  Stage 6 = stage 5 (room >= 2R, stop within ATR limit) PLUS reference
  risk estimate ≤ ₹1,000 (stop_distance × 0.50 × lot_units + ₹100).

Paper Capital and Risk Limits
------------------------------
  Default paper capital       : ₹50,000
  Max loss per position (net) : ₹1,000
  Aggregate open + reserved   : ₹3,000
  Max daily net loss          : ₹5,000
  Max simultaneous positions  : 3
  Max positions per underlying: 1
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from .dhan_client import IST, DhanClient, DhanError, DhanAuthError
from .config import Config
from .titan_engine import TitanSetup, TitanFollowUp, STRATEGY_ID, STRATEGY_VERSION, EXECUTION_SCOPE
from .states import TitanMode, TitanPaperState, TitanRejectionReason
from .optionchain import pick_expiry
from .option_plan import pick_option

log = logging.getLogger(__name__)

# Hard-coded safety sentinel — checked at every entry path
_PAPER_ONLY_SENTINEL = "PAPER_ONLY"

# TITAN strategy constants
_TITAN_STRATEGY_ID = STRATEGY_ID          # "TITAN_FO_5M"
_TITAN_STRATEGY_VERSION = STRATEGY_VERSION  # "2.0"

# Paper capital and risk limits
# Starting capital for a fresh paper account (₹50,000 per product spec)
PAPER_CAPITAL_RS = 50_000.0
MAX_LOSS_PER_TRADE_RS = 1_000.0
MAX_AGGREGATE_RISK_RS = 3_000.0
MAX_DAILY_LOSS_RS = 5_000.0
MAX_POSITIONS = 3
MAX_PENDING_SECONDS = 90           # max time from confirmation to entry

# Slippage model: adverse fraction of the spread applied to entry and exit fills
ENTRY_SLIP_FRAC = 0.5   # entry filled at ask + 0.5 × (ask - bid) adverse slippage
EXIT_SLIP_FRAC = 0.5    # exit filled at bid - 0.5 × (ask - bid) adverse slippage

# Option expiry minimum DTE
MIN_OPTION_DTE = 2


@dataclass
class TitanPaperPosition:
    """One open or closed TITAN paper position.

    Immutable fields are set at open; mutable exit fields updated on close.
    """
    # Identity
    setup_id: str
    underlying_symbol: str
    underlying_id: str
    side: str                       # "BUY" or "SELL" (underlying direction)
    option_type: str                # "CE" or "PE"

    # Contract
    option_security_id: str
    expiry: str
    strike: float
    lot_size: int
    n_lots: int                     # always 1 for now

    # Fill details
    entry_ask: float
    entry_fill: float               # ask + slip
    entry_time: pd.Timestamp
    planned_stop_premium: float
    planned_target_premium: float
    initial_risk_rs: float          # (entry_fill - stop) × lots × lot_size + fees
    planned_net_risk_rs: float      # reference risk estimate from Pine V2

    execution_scope: str = EXECUTION_SCOPE

    # Exit fields (None until closed)
    exit_fill: float | None = None
    exit_time: pd.Timestamp | None = None
    exit_reason: str | None = None
    realized_pnl_rs: float | None = None
    fees_rs: float | None = None

    @property
    def is_open(self) -> bool:
        return self.exit_fill is None

    def to_dict(self) -> dict:
        return {
            "setup_id": self.setup_id,
            "underlying_symbol": self.underlying_symbol,
            "underlying_id": self.underlying_id,
            "side": self.side,
            "option_type": self.option_type,
            "option_security_id": self.option_security_id,
            "expiry": self.expiry,
            "strike": self.strike,
            "lot_size": self.lot_size,
            "n_lots": self.n_lots,
            "entry_ask": self.entry_ask,
            "entry_fill": self.entry_fill,
            "entry_time": self.entry_time.isoformat(),
            "planned_stop_premium": self.planned_stop_premium,
            "planned_target_premium": self.planned_target_premium,
            "initial_risk_rs": self.initial_risk_rs,
            "planned_net_risk_rs": self.planned_net_risk_rs,
            "execution_scope": self.execution_scope,
            "exit_fill": self.exit_fill,
            "exit_time": self.exit_time.isoformat() if self.exit_time else None,
            "exit_reason": self.exit_reason,
            "realized_pnl_rs": self.realized_pnl_rs,
            "fees_rs": self.fees_rs,
        }


@dataclass
class TitanPaperIntent:
    """One pending or resolved paper-trade intent for a TITAN setup.

    Immutable after creation; all mutations produce a new instance.
    """
    setup_id: str
    setup: TitanSetup
    state: TitanPaperState = TitanPaperState.PENDING
    execution_scope: str = EXECUTION_SCOPE

    # Option selection result
    option: dict | None = None
    option_security_id: str = ""
    expiry: str = ""
    strike: float = 0.0
    option_type: str = ""   # "CE" or "PE"

    # Paper position reference
    paper_position_id: str | None = None
    position: TitanPaperPosition | None = None

    # Risk checks
    planned_net_risk_rs: float = 0.0
    reference_risk_rs: float = 0.0  # from V2 estimate (Pine formula)

    # Rejection details
    rejection_reason: str | None = None
    rejection_detail: str = ""

    # Timestamps
    intent_time: pd.Timestamp | None = None
    open_time: pd.Timestamp | None = None

    def __post_init__(self) -> None:
        if self.execution_scope != _PAPER_ONLY_SENTINEL:
            raise ValueError(
                f"TitanPaperIntent: execution_scope must be {_PAPER_ONLY_SENTINEL!r}, "
                f"got {self.execution_scope!r}"
            )


class TitanLiveMirrorGuard:
    """Zero-tolerance guard: raises immediately if any live-order method is called."""

    def __getattr__(self, name: str):
        raise RuntimeError(
            f"[TITAN SAFETY] Attempted to call live execution method '{name}' "
            f"from TITAN paper trading path. All TITAN positions are "
            f"execution_scope=PAPER_ONLY. This is a programming error."
        )

    def submit_order(self, *args, **kwargs):
        raise RuntimeError("[TITAN SAFETY] submit_order called from paper path")

    def cancel_order(self, *args, **kwargs):
        raise RuntimeError("[TITAN SAFETY] cancel_order called from paper path")

    def modify_order(self, *args, **kwargs):
        raise RuntimeError("[TITAN SAFETY] modify_order called from paper path")

    def mirror(self, *args, **kwargs):
        raise RuntimeError("[TITAN SAFETY] mirror called from paper path")


_LIVE_GUARD = TitanLiveMirrorGuard()


def _calc_fees_rs(entry_fill: float, exit_fill: float, lot_size: int, n_lots: int) -> float:
    """Conservative brokerage + taxes + STT estimate for one lot of NSE_FNO options.

    Formula: STT (sell leg 0.025% of premium × lots) + brokerage ₹20 × 2 legs
    + SEBI + stamp + NSE charges. Approximate but conservative.
    """
    units = lot_size * n_lots
    turnover_entry = entry_fill * units
    turnover_exit = exit_fill * units
    # STT only on sell side (option buyer pays on sell leg)
    stt = turnover_exit * 0.00025
    # Brokerage: ₹20 per order
    brokerage = 40.0
    # Other charges (NSE fees, SEBI, stamp, GST on brokerage): ~₹30 estimate
    other = 30.0
    return round(stt + brokerage + other, 2)


class TitanPaperBook:
    """TITAN-specific paper trading ledger, separate from legacy PaperTrader.

    Tracks open positions, realized P&L, reserved risk, and daily limits.
    Persists to titan_paper_journal.jsonl in out_dir.
    """

    def __init__(self, out_dir: Path, session_date: date,
                 capital: float = PAPER_CAPITAL_RS) -> None:
        self.out_dir = Path(out_dir)
        self.session_date = session_date
        self.capital = capital
        self.out_dir.mkdir(parents=True, exist_ok=True)

        self._open_positions: dict[str, TitanPaperPosition] = {}  # setup_id → position
        self._closed_positions: list[TitanPaperPosition] = []
        self._consumed_setup_ids: set[str] = set()
        self._daily_realized_pnl_rs: float = 0.0
        self._journal_path = self.out_dir / "titan_paper_journal.jsonl"
        self._load()

    def _load(self) -> None:
        """Recover open positions and consumed IDs from the journal."""
        if not self._journal_path.exists():
            return
        try:
            with self._journal_path.open(encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    evt = json.loads(line)
                    sid = evt.get("setup_id", "")
                    if evt.get("event") == "OPEN" and evt.get("session") == str(self.session_date):
                        self._consumed_setup_ids.add(sid)
                        # Restore open position from journal so open_count() / risk totals
                        # survive a process restart.
                        pos = self._restore_position(evt)
                        if pos is not None:
                            self._open_positions[sid] = pos
                    elif evt.get("event") == "CLOSE" and evt.get("session") == str(self.session_date):
                        # Only count losses for today's session — prior days must not lock today.
                        self._daily_realized_pnl_rs += float(evt.get("realized_pnl_rs") or 0)
                        self._consumed_setup_ids.add(sid)
                        # Remove from open positions if it was opened then closed this session.
                        self._open_positions.pop(sid, None)
        except Exception as e:
            log.warning("TITAN paper book load error: %s", e)

    @staticmethod
    def _restore_position(evt: dict) -> "TitanPaperPosition | None":
        """Reconstruct a TitanPaperPosition from a persisted OPEN journal event."""
        try:
            entry_time = pd.Timestamp(evt["entry_time"])
            return TitanPaperPosition(
                setup_id=evt["setup_id"],
                underlying_symbol=evt["underlying_symbol"],
                underlying_id=evt["underlying_id"],
                side=evt["side"],
                option_type=evt["option_type"],
                option_security_id=evt["option_security_id"],
                expiry=evt["expiry"],
                strike=float(evt["strike"]),
                lot_size=int(evt["lot_size"]),
                n_lots=int(evt["n_lots"]),
                entry_ask=float(evt["entry_ask"]),
                entry_fill=float(evt["entry_fill"]),
                entry_time=entry_time,
                planned_stop_premium=float(evt["planned_stop_premium"]),
                planned_target_premium=float(evt["planned_target_premium"]),
                initial_risk_rs=float(evt["initial_risk_rs"]),
                planned_net_risk_rs=float(evt["planned_net_risk_rs"]),
            )
        except Exception as e:
            log.warning("TitanPaperBook: failed to restore position from journal: %s", e)
            return None

    def _append_event(self, event: dict) -> None:
        """Atomically append one event to the journal."""
        line = json.dumps(event, default=str) + "\n"
        with self._journal_path.open("a", encoding="utf-8") as f:
            f.write(line)

    def is_consumed(self, setup_id: str) -> bool:
        return setup_id in self._consumed_setup_ids

    def open_count(self) -> int:
        return len(self._open_positions)

    def has_underlying(self, underlying_id: str) -> bool:
        return any(p.underlying_id == underlying_id for p in self._open_positions.values())

    def aggregate_open_risk_rs(self) -> float:
        return sum(p.planned_net_risk_rs for p in self._open_positions.values())

    def daily_loss_rs(self) -> float:
        """Net realized loss this session (negative means loss)."""
        return self._daily_realized_pnl_rs

    def can_open(self, planned_risk_rs: float, underlying_id: str) -> tuple[bool, str]:
        """Return (allowed, reason) for a new position."""
        if self._daily_realized_pnl_rs <= -MAX_DAILY_LOSS_RS:
            return False, f"Daily loss limit reached (₹{-self._daily_realized_pnl_rs:.0f})"
        if self.open_count() >= MAX_POSITIONS:
            return False, f"Max {MAX_POSITIONS} simultaneous positions"
        if self.has_underlying(underlying_id):
            return False, "Already have a position in this underlying"
        agg = self.aggregate_open_risk_rs() + planned_risk_rs
        if agg > MAX_AGGREGATE_RISK_RS:
            return False, f"Aggregate risk ₹{agg:.0f} > ₹{MAX_AGGREGATE_RISK_RS:.0f}"
        if planned_risk_rs > MAX_LOSS_PER_TRADE_RS:
            return False, f"Trade risk ₹{planned_risk_rs:.0f} > ₹{MAX_LOSS_PER_TRADE_RS:.0f}"
        # Minimum risk floor: a near-zero risk means the lot size or pricing is wrong.
        # Block degenerate setups that would open a position with <₹10 net risk.
        _MIN_RISK = 10.0
        if planned_risk_rs < _MIN_RISK:
            return False, (
                f"Trade risk ₹{planned_risk_rs:.2f} is below minimum ₹{_MIN_RISK:.0f} "
                "(check lot size and option data)"
            )
        return True, ""

    def open(self, position: TitanPaperPosition) -> None:
        """Record a new open paper position."""
        self._open_positions[position.setup_id] = position
        self._consumed_setup_ids.add(position.setup_id)
        self._append_event({
            "event": "OPEN",
            "session": str(self.session_date),
            "ts": pd.Timestamp.now(tz=IST).isoformat(),
            **position.to_dict(),
        })
        log.info(
            "[TITAN Paper OPEN] %s %s %s%s @₹%.2f lot=%d risk=₹%.2f",
            position.underlying_symbol, position.option_type,
            position.strike, position.expiry,
            position.entry_fill, position.lot_size,
            position.planned_net_risk_rs,
        )

    def close(self, setup_id: str, exit_fill: float, exit_time: pd.Timestamp,
              reason: str) -> TitanPaperPosition | None:
        """Close an open position and record P&L."""
        pos = self._open_positions.pop(setup_id, None)
        if pos is None:
            return None
        fees = _calc_fees_rs(pos.entry_fill, exit_fill, pos.lot_size, pos.n_lots)
        units = pos.lot_size * pos.n_lots
        gross_pnl = (exit_fill - pos.entry_fill) * units
        # For options (always long): P&L = (exit - entry) × units − fees
        realized = gross_pnl - fees
        pos.exit_fill = exit_fill
        pos.exit_time = exit_time
        pos.exit_reason = reason
        pos.realized_pnl_rs = round(realized, 2)
        pos.fees_rs = round(fees, 2)
        self._closed_positions.append(pos)
        self._daily_realized_pnl_rs += realized
        self._append_event({
            "event": "CLOSE",
            "session": str(self.session_date),
            "ts": exit_time.isoformat(),
            **pos.to_dict(),
        })
        log.info(
            "[TITAN Paper CLOSE] %s %s @₹%.2f reason=%s pnl=₹%.2f",
            pos.underlying_symbol, pos.option_type, exit_fill, reason, realized,
        )
        return pos


class TitanPaperAdapter:
    """Bridges TitanSymbolEngine setups to the TITAN paper trading book.

    Usage::
        adapter = TitanPaperAdapter(client, cfg, out_dir, titan_mode)
        # On each confirmed stage-6 setup:
        intent = adapter.process_setup(setup, now)
    """

    def __init__(self, client: DhanClient, cfg: Config,
                 out_dir: Path | str | None = None,
                 titan_mode: TitanMode = TitanMode.PAPER,
                 session_date: date | None = None) -> None:
        self.client = client
        self.cfg = cfg
        self.titan_mode = titan_mode
        self._live_guard = _LIVE_GUARD

        # Accept out_dir as Path/str; fall back to a temp dir for test environments
        # (some tests pass a MagicMock as the third positional arg)
        import tempfile as _tf
        try:
            self.out_dir = Path(out_dir) if out_dir is not None else Path(_tf.mkdtemp(prefix="titan_paper_"))
        except (TypeError, ValueError):
            self.out_dir = Path(_tf.mkdtemp(prefix="titan_paper_"))

        _today = session_date or pd.Timestamp.now(tz=IST).date()
        self._book = TitanPaperBook(self.out_dir, _today)
        self._assert_paper_only()

    def _assert_paper_only(self) -> None:
        if self.titan_mode not in (TitanMode.REVIEW, TitanMode.PAPER):
            raise ValueError(
                f"TitanPaperAdapter requires titan_mode=review|paper, got {self.titan_mode!r}"
            )

    def process_setup(self, setup: TitanSetup, now: pd.Timestamp,
                      universe_map: dict | None = None) -> TitanPaperIntent:
        """Process a confirmed TitanSetup and attempt a paper trade.

        Parameters
        ----------
        setup : TitanSetup at stage >= 6 (all execution checks passed).
        now   : current IST timestamp.
        universe_map : optional {symbol: FnoStock} for expiry lookup.

        Returns
        -------
        TitanPaperIntent with final state.
        """
        # Hard safety check: execution_scope must be PAPER_ONLY
        if setup.execution_scope != _PAPER_ONLY_SENTINEL:
            raise ValueError(
                f"[TITAN SAFETY] setup.execution_scope={setup.execution_scope!r} is not PAPER_ONLY"
            )

        intent = TitanPaperIntent(
            setup_id=setup.setup_id,
            setup=setup,
            state=TitanPaperState.PENDING,
            intent_time=now,
        )

        # Review mode: show setups, never create positions
        if self.titan_mode == TitanMode.REVIEW:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.TIME_GATE
            intent.rejection_detail = "titan_mode=review: positions not created"
            return intent

        # Time gate: last entry cutoff
        if now.time() >= self.cfg.last_entry:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.TIME_GATE
            intent.rejection_detail = f"After last entry {self.cfg.last_entry}"
            return intent

        # Stage gate: require stage 6 — all execution checks must have passed
        if setup.stage < 6:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.VWAP_FILTER
            intent.rejection_detail = (
                f"Setup stage {setup.stage} < 6 (required for execution: "
                "room, stop width, and reference risk all must pass)"
            )
            return intent

        # Deduplication: never open the same setup twice
        if self._book.is_consumed(setup.setup_id):
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.SIGNAL_ALREADY_CONSUMED
            intent.rejection_detail = "Setup already traded in this session"
            return intent

        # Pending deadline: use the strict follow-up *close time* (first_strict_time),
        # NOT the bar open time.  Using bar_time causes false staleness: at 09:55:11
        # the 09:50 bar's bar_time is 09:50:00 but its close time is 09:55:00, so the
        # age is only 11 s — well within MAX_PENDING_SECONDS.
        fu = self._first_strict_followup(setup)
        if fu is None:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.VWAP_FILTER
            intent.rejection_detail = "No strict follow-up bar found on stage-6 setup"
            return intent

        # first_strict_time is the close of the confirmation bar (bar_open + 5 min).
        # Fall back to fu.bar_time + 5 min if first_strict_time is unavailable on
        # older setups produced before this field was added.
        confirm_close = (
            setup.first_strict_time
            if setup.first_strict_time is not None
            else fu.bar_time + pd.Timedelta(minutes=5)
        )
        age_s = (now - confirm_close).total_seconds()
        if not (0 <= age_s <= MAX_PENDING_SECONDS):
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.TIME_GATE
            intent.rejection_detail = (
                f"Stale intent: {age_s:.0f}s since confirmation close "
                f"(must be 0–{MAX_PENDING_SECONDS}s)"
            )
            return intent

        # Reference risk from V2 (from the follow-up record)
        ref_risk = fu.reference_risk_rs or 0.0
        intent.reference_risk_rs = ref_risk

        # Determine option type from setup side
        # BUY (bullish) → buy CE; SELL (bearish) → buy PE
        opt_type = "CE" if setup.side == "BUY" else "PE"
        intent.option_type = opt_type

        # Fetch option chain
        chain_data, expiry, rejection = self._fetch_chain(setup, now, universe_map)
        if chain_data is None:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.NO_OPTION_CHAIN
            intent.rejection_detail = rejection
            return intent
        intent.expiry = expiry

        # Pick the option contract
        # stop_dist from the follow-up record (in underlying price units)
        stop_dist = fu.stop_distance or (setup.atr * 1.2)
        # Lot size: prefer universe_map lookup (authoritative), then engine fixture,
        # then FnoStock.lot_size from the setup.  Never fall back silently to 1 lot.
        lot: int = 0
        if universe_map:
            st = universe_map.get(setup.symbol) or universe_map.get(setup.eq_security_id)
            if st is not None:
                lot = int(getattr(st, "lot_size", 0) or 0)
        if not lot:
            lot = int(getattr(setup, "_fixture_lot", 0) or getattr(setup, "_lot_size", 0) or 0)
        if not lot:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.NO_OPTION_CHAIN
            intent.rejection_detail = (
                f"{setup.symbol}: lot size is zero or missing — cannot size position"
            )
            return intent
        option = pick_option(
            data=chain_data,
            side="LONG" if setup.side == "BUY" else "SHORT",
            risk=stop_dist,
            lot=lot,
            expiry=expiry,
            cfg=self.cfg,
        )
        if option is None:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.NO_OPTION_CHAIN
            intent.rejection_detail = "No eligible option strike found (liquidity/spread/affordability)"
            return intent
        intent.option = option
        intent.option_security_id = str(option.get("security_id", ""))
        intent.strike = float(option.get("strike", 0.0))

        # Plan: entry at ask, stop at bid-side, section-5 R-based target
        entry_ask = float(option.get("entry", 0.0))
        if entry_ask <= 0:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.NO_OPTION_CHAIN
            intent.rejection_detail = "Option ask price is zero or missing"
            return intent

        # Tick size: use option-level tick (₹0.05 or ₹0.25 for NSE options).
        # Must be retrieved before computing tick-rounded fills.
        opt_tick = float(option.get("tick", 0.05)) or 0.05

        bid = float(option.get("bid", entry_ask * 0.9))
        spread = max(entry_ask - bid, 0.0)
        # Entry fill: E = ceil_to_tick(ask + 0.5 × spread)  (adverse slippage at entry)
        entry_fill = math.ceil((entry_ask + spread * ENTRY_SLIP_FRAC) / opt_tick) * opt_tick

        # ── Section 5 premium exit model ─────────────────────────────────────
        # R = ceil_to_tick(0.50 × D) where D = underlying stop distance.
        # This is an ATM sensitivity approximation (delta ≈ 0.5), not a market price.
        # S = E − R  (initial premium stop)
        # T1 = ceil_to_tick(E + 1.5 × R)
        # T2 = ceil_to_tick(E + 2.5 × R)
        R = math.ceil(0.50 * stop_dist / opt_tick) * opt_tick
        if R <= 0:
            R = opt_tick  # minimum 1 tick

        S = entry_fill - R   # initial premium stop
        if S <= 0:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.NO_OPTION_CHAIN
            intent.rejection_detail = (
                f"Initial premium stop S={S:.4f} is non-positive "
                f"(entry={entry_fill:.2f}, R={R:.2f})"
            )
            return intent

        stop_premium = round(S, 4)
        target_premium_t1 = math.ceil((entry_fill + 1.5 * R) / opt_tick) * opt_tick
        target_premium = math.ceil((entry_fill + 2.5 * R) / opt_tick) * opt_tick  # T2

        # Planned risk: (E − S + planning_reserve_per_unit) × units + round_trip_costs
        # Planning reserve = 1 spread per unit (conservative execution allowance)
        units = lot * 1   # always 1 lot
        reserve_per_unit = spread   # one full spread per unit
        planned_rs = (entry_fill - stop_premium + reserve_per_unit) * units
        # Include round-trip fees estimated at the planned stop exit
        fees_estimate = _calc_fees_rs(entry_fill, stop_premium, lot, 1)
        planned_net_risk_rs = planned_rs + fees_estimate
        intent.planned_net_risk_rs = planned_net_risk_rs

        # Portfolio check
        allowed, block_reason = self._book.can_open(planned_net_risk_rs, setup.eq_security_id)
        if not allowed:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.PORTFOLIO_LIMIT
            intent.rejection_detail = block_reason
            return intent

        # Create the paper position
        position = TitanPaperPosition(
            setup_id=setup.setup_id,
            underlying_symbol=setup.symbol,
            underlying_id=setup.eq_security_id,
            side=setup.side,
            option_type=opt_type,
            option_security_id=intent.option_security_id,
            expiry=expiry,
            strike=intent.strike,
            lot_size=lot,
            n_lots=1,
            entry_ask=entry_ask,
            entry_fill=entry_fill,
            entry_time=now,
            planned_stop_premium=stop_premium,
            planned_target_premium=target_premium,     # T2 = E + 2.5R
            initial_risk_rs=planned_rs,
            planned_net_risk_rs=planned_net_risk_rs,
        )

        self._book.open(position)
        intent.position = position
        intent.paper_position_id = setup.setup_id
        intent.open_time = now
        intent.state = TitanPaperState.PAPER_OPEN

        return intent

    def _first_strict_followup(self, setup: TitanSetup) -> TitanFollowUp | None:
        """Return the first strict (stage-6) follow-up for this setup."""
        for fu in [setup.t1, setup.t2]:
            if fu is not None and fu.strict:
                return fu
        return None

    def _fetch_chain(
        self,
        setup: TitanSetup,
        now: pd.Timestamp,
        universe_map: dict | None,
    ) -> tuple[dict | None, str, str]:
        """Fetch option chain. Returns (chain_data_dict, expiry_str, rejection_reason_str)."""
        eq_id = setup.eq_security_id
        today = now.date()

        # Determine option segment: NSE_EQ underlying → NSE_FNO options
        under_seg = "NSE_EQ"

        try:
            # Get expiry list
            expiries = self.client.expiry_list(eq_id, under_seg)
            if not expiries:
                return None, "", f"{setup.symbol}: no expiry list returned"

            expiry = pick_expiry(expiries, today, min_days=MIN_OPTION_DTE)
            if not expiry:
                return None, "", f"{setup.symbol}: no expiry >= {MIN_OPTION_DTE} DTE"

            # Fetch the chain
            chain_raw = self.client.option_chain(eq_id, under_seg, expiry)
            if not chain_raw:
                return None, "", f"{setup.symbol}: empty option chain for {expiry}"

            # Build a chain_data dict compatible with pick_option
            # pick_option expects: data["oc"] = {strike: {ce: ..., pe: ...}},
            # data["last_price"] = spot LTP
            last_price = float(chain_raw.get("last_price", 0.0) or 0.0)
            if last_price <= 0:
                # Try to infer from the ATM strike
                last_price = setup.signal_level  # use signal level as proxy

            chain_data = {
                "oc": chain_raw.get("oc") or {},
                "last_price": last_price,
            }
            return chain_data, expiry, ""

        except DhanAuthError as e:
            return None, "", f"{setup.symbol}: auth error fetching chain — {e}"
        except DhanError as e:
            return None, "", f"{setup.symbol}: API error fetching chain — {e}"
        except Exception as e:
            return None, "", f"{setup.symbol}: unexpected error fetching chain — {e}"

    def get_book(self) -> TitanPaperBook:
        """Return the current paper book for status/reporting."""
        return self._book

    def is_paper_only(self) -> bool:
        """Confirm this adapter cannot reach live orders."""
        return True

    @staticmethod
    def verify_no_live_calls(live_trader_mock: Any) -> None:
        """Verify that live_trader_mock received no calls during a test run."""
        for method_name in ("submit_order", "cancel_order", "modify_order", "mirror",
                            "place_order", "modify_sl", "square_off"):
            m = getattr(live_trader_mock, method_name, None)
            if m is not None and hasattr(m, "call_count"):
                assert m.call_count == 0, (
                    f"[TITAN SAFETY VIOLATION] {method_name} was called "
                    f"{m.call_count} time(s) from TITAN paper path"
                )

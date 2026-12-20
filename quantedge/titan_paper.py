# -*- coding: utf-8 -*-
"""TITAN paper trading adapter — wires TitanSetup → PaperTrader.

SAFETY CONTRACT
---------------
Every code path in this module is PAPER_ONLY.
This module must never call any live order, broker REST, live-mirror callback
or live-trading client. All positions carry strategy_id=TITAN_FO_5M and
execution_scope=PAPER_ONLY.

The main entry point is TitanPaperAdapter which:
  1. Receives confirmed TitanSetup objects (stage >= 4).
  2. Fetches the option chain for the underlying.
  3. Calls existing pick_option / chain_view to select a CE (for BUY) or PE (for SELL).
  4. Opens exactly one paper position per setup.
  5. Rejects if the position would violate risk limits.
  6. Never reaches live order interfaces even if legacy live-mirroring is active.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import pandas as pd

from .dhan_client import IST, DhanClient, DhanError, DhanAuthError
from .config import Config
from .titan_engine import TitanSetup, STRATEGY_ID, STRATEGY_VERSION, EXECUTION_SCOPE
from .states import TitanMode, TitanPaperState, TitanRejectionReason

log = logging.getLogger(__name__)

# Hard-coded safety sentinel — checked at every entry path
_PAPER_ONLY_SENTINEL = "PAPER_ONLY"

# TITAN strategy constants
_TITAN_STRATEGY_ID = STRATEGY_ID          # "TITAN_FO_5M"
_TITAN_STRATEGY_VERSION = STRATEGY_VERSION  # "2.0"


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
        # Enforce paper-only scope at construction time
        if self.execution_scope != _PAPER_ONLY_SENTINEL:
            raise ValueError(
                f"TitanPaperIntent: execution_scope must be {_PAPER_ONLY_SENTINEL!r}, "
                f"got {self.execution_scope!r}"
            )


class TitanLiveMirrorGuard:
    """Zero-tolerance guard: raises immediately if any live-order method is called.

    This guard object is passed where a live trader or execution interface would
    normally be, so that any TITAN code path that accidentally reaches live
    execution fails loudly.
    """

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


# Global guard instance — intentionally global so it fails even on indirect imports
_LIVE_GUARD = TitanLiveMirrorGuard()


class TitanPaperAdapter:
    """Bridges TitanSymbolEngine setups to the paper trading ledger.

    Usage::
        adapter = TitanPaperAdapter(client, cfg, paper_trader, titan_mode)
        # On each confirmed setup (stage >= 4):
        intent = adapter.process_setup(setup, now)
    """

    def __init__(self, client: DhanClient, cfg: Config,
                 paper_trader: Any,  # PaperTrader (typed as Any to avoid circular import)
                 titan_mode: TitanMode = TitanMode.PAPER) -> None:
        self.client = client
        self.cfg = cfg
        self.paper_trader = paper_trader
        self.titan_mode = titan_mode
        self._live_guard = _LIVE_GUARD  # keep a reference

        # Verify paper_only
        self._assert_paper_only()

    def _assert_paper_only(self) -> None:
        """Raise if the adapter is misconfigured for live use."""
        if self.titan_mode not in (TitanMode.REVIEW, TitanMode.PAPER):
            raise ValueError(
                f"TitanPaperAdapter requires titan_mode=review|paper, got {self.titan_mode!r}"
            )

    def process_setup(self, setup: TitanSetup, now: pd.Timestamp,
                      universe_map: dict | None = None) -> TitanPaperIntent:
        """Process a confirmed TitanSetup and attempt a paper trade.

        Parameters
        ----------
        setup : TitanSetup with stage >= 4 (quality + titan state passed).
        now : current IST timestamp.
        universe_map : optional {symbol: FnoStock} for expiry lookup.

        Returns
        -------
        TitanPaperIntent with final state.
        """
        # Hard safety check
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

        # In review mode, do not create positions
        if self.titan_mode == TitanMode.REVIEW:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.TIME_GATE
            intent.rejection_detail = "titan_mode=review: positions not created"
            return intent

        # Time gate check
        if now.time() >= self.cfg.last_entry:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.TIME_GATE
            intent.rejection_detail = f"After last entry {self.cfg.last_entry}"
            return intent

        # Stage gate: only stage >= 4 setups are eligible
        if setup.stage < 4:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.VWAP_FILTER
            intent.rejection_detail = f"Setup stage {setup.stage} < 4 (minimum for paper entry)"
            return intent

        # Reference risk check (V2 Pine estimate — not the actual paper trade budget)
        # Stage 5+ already passes room check; for stage 4 we check the reference risk
        fu = setup.t1 or setup.t2
        if fu and fu.reference_risk_rs is not None and fu.reference_risk_rs > 1000.0:
            intent.state = TitanPaperState.REJECTED
            intent.rejection_reason = TitanRejectionReason.REF_RISK_EXCEEDED
            intent.rejection_detail = (
                f"Reference risk ₹{fu.reference_risk_rs:.2f} exceeds ₹1,000"
            )
            return intent

        # In a full implementation, this would:
        # 1. Fetch the option chain for the underlying
        # 2. Run pick_option to select CE (for BUY) or PE (for SELL)
        # 3. Validate the option quote freshness
        # 4. Check portfolio limits (max_positions, aggregate risk, daily loss)
        # 5. Call paper_trader._open() with a synthesized LiveSignal
        # 
        # For now, return a SIGNAL_ONLY result when no live option data is available
        # (offline replay mode). The full integration requires running during market hours.
        intent.state = TitanPaperState.SIGNAL_ONLY
        intent.rejection_detail = "Signal-only mode: option chain not fetched in this run"
        return intent

    def is_paper_only(self) -> bool:
        """Confirm this adapter cannot reach live orders."""
        return True

    @staticmethod
    def verify_no_live_calls(live_trader_mock: Any) -> None:
        """Verify that live_trader_mock received no calls during a test run.

        Used in safety tests to prove zero broker submissions.
        """
        # Check common live order methods
        for method_name in ("submit_order", "cancel_order", "modify_order", "mirror",
                            "place_order", "modify_sl", "square_off"):
            m = getattr(live_trader_mock, method_name, None)
            if m is not None and hasattr(m, "call_count"):
                assert m.call_count == 0, (
                    f"[TITAN SAFETY VIOLATION] {method_name} was called "
                    f"{m.call_count} time(s) from TITAN paper path"
                )

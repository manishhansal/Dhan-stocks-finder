"""Paper trading engine for QuantEdge live signals.

Virtual book:
  Starting capital  : Rs 75,000
  Per trade         : 1 lot, Rs 1,500 target profit, Rs 500 max loss
  Max concurrent    : 3 positions (if capital allows)
  Signal filter     : confirmed, high-quality, liquid, no-buyer-trap only

Trailing stop logic (activates only after the profit target is hit):
  Phase 1 — ACTIVE
      Entry → stop (−Rs 500) / target (+Rs 1,500).
      If signal is WEAK at target: exit immediately at the target.
      If signal is GOOD  at target: → TRAILING phase.

  Phase 2 — TRAILING  (only after a profitable target, never on a losing signal)
      Stop locked at the target level (Rs 1,500 profit guaranteed).
      New target  = locked level + Rs 300 (ratchets in Rs 300 steps).
      Each time the new target is reached: stop ratchets up by Rs 300.
      If signal weakens during trailing: exit at the locked level.
      If market drops to the trail-stop: exit there (gap-down model, same as regular stop).

Restart recovery:
  PaperTrader.load(cfg, out_dir) restores open positions from paper_trades.json so a
  process restart does not lose the intraday book.

Integration:
  Call  paper.on_poll(now, eng.active, eng.recent)  after every attach_options() call.
  Call  paper.write(now, eng.active, eng.recent)    after every eng.write() call.
  Call  paper.close_all(...)                         when the session loop exits.
"""
from __future__ import annotations

import csv
import json
import subprocess
import uuid as _uuid
from dataclasses import dataclass, field
from datetime import time as _time
from pathlib import Path

import pandas as pd


# ─── strategy/application version helpers ────────────────────────────────────────
STRATEGY_VERSION = "v3.0"   # Phase 6: live trading, order flow, production hardening, scorer

def _git_sha() -> str:
    """Return the current git commit short SHA (7 chars), or 'unknown' on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3,
            cwd=Path(__file__).resolve().parent.parent,
        )
        return result.stdout.strip() or "unknown"
    except Exception:
        return "unknown"

from .config import Config
from .dhan_client import IST
from .states import (
    CooldownState, EntryRejectionReason, EntryState,
    ExecutionQuality, LivePositionStatus, LogCooldownState,
    OptionQuality, PaperOutcome, PaperPhase,
    PendingSignalState, QuoteFreshnessState,
)
# Phase 3: lazy import to avoid circular dependency
def _get_scorer():
    from .scorer import TradeOpportunityScorer
    return TradeOpportunityScorer




# --- consumed-signal registry ------------------------------------------------

class ConsumedSignalRegistry:
    # Persistent per-session registry: one paper trade per signal lifecycle.
    # Loaded at startup; persisted atomically on each trade open.
    # Restart-safe: today's consumed IDs are restored from disk on reload.

    def __init__(self, out_dir, session_date, log=print):
        self.out_dir = out_dir
        self.session_date = session_date
        self.log = log
        self._consumed = {}
        self.duplicates_prevented = 0
        self._audit = []
        self._load()

    @property
    def _path(self):
        return self.out_dir / "consumed_signals.json"

    def _load(self):
        if not self._path.exists():
            return
        try:
            import json as _j
            data = _j.loads(self._path.read_text())
            for record in data.get("consumed", []):
                if record.get("session_date") == self.session_date:
                    sid = record.get("signal_id")
                    if sid:
                        self._consumed[sid] = record
            if self._consumed:
                self.log(
                    f"  SIGNAL REGISTRY: loaded {len(self._consumed)} consumed"
                    f" signal(s) for {self.session_date}"
                )
        except (OSError, ValueError, KeyError):
            pass

    def is_consumed(self, signal_id):
        if not signal_id:
            return False
        return signal_id in self._consumed

    def mark_consumed(self, signal_id, symbol, side, trade_id, now, strategy_version):
        if not signal_id or signal_id in self._consumed:
            return
        import json as _j
        record = {
            "signal_id"       : signal_id,
            "session_date"    : self.session_date,
            "symbol"          : symbol,
            "side"            : side,
            "trade_id"        : trade_id,
            "consumed_at"     : str(now),
            "strategy_version": strategy_version,
        }
        self._consumed[signal_id] = record
        self._persist()

    def _persist(self):
        import json as _j
        self.out_dir.mkdir(exist_ok=True)
        existing_other = []
        try:
            if self._path.exists():
                data = _j.loads(self._path.read_text())
                existing_other = [
                    r for r in data.get("consumed", [])
                    if r.get("session_date") != self.session_date
                ]
        except (OSError, ValueError):
            pass
        all_records = existing_other + list(self._consumed.values())
        tmp = self._path.parent / "consumed_signals.json.tmp"
        tmp.write_text(_j.dumps({"consumed": all_records}, indent=2, default=str))
        tmp.replace(self._path)

    def add_audit(self, signal_id, symbol, side, decision, reason,
                  trade_id="", is_duplicate=False, now=None):
        if is_duplicate:
            self.duplicates_prevented += 1
        self._audit.append({
            "signal_id"   : signal_id,
            "symbol"      : symbol,
            "side"        : side,
            "decision"    : decision,
            "reason"      : reason,
            "trade_id"    : trade_id,
            "is_duplicate": is_duplicate,
            "timestamp"   : str(now) if now else "",
        })

    def stats(self):
        return {
            "consumed_today"      : len(self._consumed),
            "duplicates_prevented": self.duplicates_prevented,
            "audit_events"        : len(self._audit),
        }


# ─── hard-coded defaults (overridable in PaperTrader.__init__) ───────────────────
STARTING_CAPITAL  = 75_000.0
PROFIT_TARGET_RS  = 1_500.0   # live profit target per trade (Rs)
LOSS_LIMIT_RS     = 1_000.0   # stop loss per trade (Rs) — calibrated on real data:
                               # Rs 500 = 1-3% of premium → noise stops
                               # Rs 1000 = 3-9% → optimal: PF 2.05 on today's data
                               # Rs 2000 = 5-15% → too wide, admits low-quality signals
                               # RR = PROFIT_TARGET_RS / LOSS_LIMIT_RS = 1.5 (before trailing)
TRAIL_STEP_RS     =   300.0   # Rs per trailing ratchet step
MAX_POSITIONS     = 3

# Phase 16 consolidation note:
# These module-level constants are the PRODUCTION DEFAULTS for quality gates.
# They are referenced via getattr(self.cfg, "paper_min_rank", MIN_RANK) in _open(),
# so they serve as backward-compat fallbacks for callers that use Config() without
# setting these fields. The Config fields (paper_min_rank, paper_min_rvol, etc.)
# take precedence when explicitly set. Both sources define the same effective values.
# Do not remove these constants — they are the guaranteed fallback.
MIN_RANK           = 55.0    # minimum signal rank to enter
MIN_RVOL           = 1.2     # minimum relative volume at entry
MAX_SPREAD_PCT     = 3.0     # maximum bid/ask spread as % of mid
MIN_OI_LOTS        = 10.0    # minimum option OI in lots
# ── option viability: correct checks for OPTION (not stock) entry ──────────────
# Root-cause fix: MIN_STOP_PER_UNIT = 3.0 was blocking 42/51 signals because it
# treats options like stocks.  For options what matters is:
#   1. The option is not a penny option (entry_px ≥ MIN_ENTRY_PX per unit)
#   2. The stop distance is a meaningful % of the option premium
#   3. The stop is wider than the bid-ask spread
MIN_ENTRY_PX       = 3.0     # skip options trading < Rs 3/unit (penny options gap past the stop in one tick)
MIN_STOP_PCT       = 5.0     # stop must be ≥ 5 % of option entry — prevents 1-2 tick stop-outs

PAPER_JOURNAL_FIELDS = [
    "trade_id",             # unique trade identifier (assigned at open)
    "date",
    "strategy_version",     # e.g. "v2.0" — version of entry/exit logic at trade time
    "entry_time", "exit_time",
    "side", "symbol", "contract",
    "entry_ask_recorded",   # ask price at entry (from option plan); may differ from entry_fill after slippage
    "entry_fill",           # actual simulated fill price (ask + adverse slippage)
    "exit_fill",            # actual simulated exit price (bid estimate or stop/trail level)
    "entry_px", "exit_px",  # backward-compat aliases (= entry_fill, exit_fill)
    "lot_size", "cost_rs",
    "profit_target_px", "stop_px",
    "max_risk_rs",          # (entry_fill - stop_px) × lot_size — ACTUAL configured risk
    "execution_quality",    # ExecutionQuality at entry: LIVE_BOOK_VALID, LTP_ONLY, etc.
    "simulator_id",         # LIVE_PAPER_v1 (distinguishes from candle journal CANDLE_SIM_v1)
    "gross_pnl_rs", "trade_costs_rs", "net_pnl_rs",
    "pnl_rs",               # kept for backward compat (= gross_pnl_rs)
    "risk_breach_rs",       # > 0 when actual loss exceeded configured loss_limit_rs
    "signal_id",            # stable UUID of the originating signal lifecycle
    "planned_risk_rs",      # calculated planned gross risk at entry (should be <= risk_budget_rs)
    "planned_net_risk_rs",  # planned gross risk + estimated transaction costs (Phase 3)
    "estimated_entry_costs_rs",  # estimated round-trip costs at entry time (Phase 3)
    "risk_budget_rs",       # configured max planned loss per trade
    "signal_stop_px",       # signal delta-adjusted stop from option plan
    "risk_cap_stop_px",     # stop derived from the risk budget
    "n_lots",               # number of option contract lots
    "is_index_trade",       # 1 if sized via index_position_budget_rs
    "status",
    "trail_activated", "trail_count", "locked_pnl_rs",
    "rank", "quality", "rvol", "spread_pct",
    "running_pnl_rs", "running_capital",
    "of_verdict", "of_score",   # order flow verdict and score at entry time
]


# ─── position dataclass ──────────────────────────────────────────────────────────
@dataclass
class PaperPosition:
    """One open (or closed) paper trade, with an optional trailing-stop phase."""

    # Identity
    side: str
    symbol: str
    contract_name: str
    security_id: str

    # Entry
    entry_time: pd.Timestamp
    entry_px: float
    lot_size: int
    cost_rs: float

    # Phase-1 levels (Rs-based, 1 lot)
    profit_target_rs: float
    loss_limit_rs: float
    profit_target_px: float     # entry + profit_target_rs / lot
    stop_px: float              # entry − loss_limit_rs  / lot

    # Exchange segment for the option — used by priority LTP polling
    opt_segment: str = "NSE_FNO"

    # Unique trade identity (assigned at open; immutable; "" for recovered/legacy trades)
    trade_id: str = ""

    # Trailing configuration
    trail_step_rs: float = TRAIL_STEP_RS

    # ── lifecycle state ───────────────────────────────────────────────────────────
    # phase: "ACTIVE" = normal trade, "TRAILING" = trailing stop engaged
    phase: PaperPhase = PaperPhase.ACTIVE

    # Trailing levels (set when _start_trailing() is called)
    trail_stop_px: float = 0.0      # price at which we book the locked profit
    trail_target_px: float = 0.0    # next ratchet target
    locked_pnl_rs: float = 0.0      # Rs guaranteed at the trail stop
    trail_count: int = 0            # how many ratchet steps we've taken

    # Internal log-deduplication sentinels (not stored in journal)
    _logged_trail_start: bool = False   # True once TRAIL STARTED has been logged
    _logged_trail_count: int = 0        # trail_count value at last TRAIL RATCHET log

    # Signal identity (Phase 2 — deduplication)
    signal_id: str = ""       # stable UUID of the originating signal lifecycle

    # Risk audit fields (Phase 2 — per-trade risk budget)
    risk_budget_rs: float = 0.0        # configured max planned loss (Rs 1,000)
    planned_risk_rs: float = 0.0       # actual planned gross risk at entry (stop × qty)
    planned_net_risk_rs: float = 0.0   # Phase 3: gross risk + estimated entry costs
    estimated_entry_costs_rs: float = 0.0  # Phase 3: estimated round-trip transaction costs
    signal_stop_px: float = 0.0        # signal delta-adjusted stop (from option plan)
    risk_cap_stop_px: float = 0.0      # stop derived from risk budget alone
    # Index sizing fields (Phase 2)
    n_lots: int = 1                    # number of option contract lots
    is_index_trade: bool = False       # True when sized by index_position_budget_rs
    index_budget_rs: float = 0.0      # budget used for sizing (0 = stock trade)

    # Closed state
    status: PaperOutcome = PaperOutcome.OPEN
    exit_px: float | None = None
    exit_time: pd.Timestamp | None = None
    pnl_rs: float = 0.0
    # Net P&L after transaction costs (populated on close)
    trade_costs_rs: float = 0.0
    net_pnl_rs: float = 0.0

    # Audit
    rank: float = 0.0
    quality: str = ""
    rvol: float = 0.0
    spread_pct: float = 0.0

    # ── Execution quality tracking ────────────────────────────────────────────────
    # Recorded at open (entry) time; used for journal and risk analysis.
    entry_ask_recorded: float = 0.0        # ask price from option plan at entry
    entry_fill: float = 0.0               # actual fill = ask + adverse slippage
    exit_fill: float = 0.0                # actual exit fill (bid estimate or stop level)
    execution_quality: str = ExecutionQuality.LTP_ONLY  # quality at entry
    quote_age_s_at_entry: float = 0.0     # age of option quote in seconds at entry
    risk_breach_rs: float = 0.0           # > 0 when actual loss > loss_limit_rs (breach amount)
    # ── Order flow snapshot at entry ─────────────────────────────────────────────
    of_verdict: str  = "UNKNOWN"   # OrderFlowVerdict at the moment of entry
    of_score: float  = 0.0         # order flow composite score at entry

    # ── helpers ──────────────────────────────────────────────────────────────────
    @property
    def key(self) -> tuple[str, str]:
        return (self.side, self.symbol)

    @property
    def is_open(self) -> bool:
        return self.status == PaperOutcome.OPEN

    @property
    def is_trailing(self) -> bool:
        return self.phase == PaperPhase.TRAILING

    def unrealised_pnl(self, ltp: float) -> float:
        return (ltp - self.entry_px) * self.lot_size

    def check_exit(
        self,
        ltp: float,
        now: pd.Timestamp,
        hard_exit: _time,
        signal_active: bool = True,
    ) -> PaperOutcome | None:
        """Return the exit-status name if the position should close (or None to hold).

        Parameters
        ----------
        signal_active : whether the live signal is still passing quality gates.
                        Only affects the TRAILING decision — a losing signal is
                        never promoted to trailing, so this has no effect on
                        positions that have not yet hit their initial target.
        """
        if self.phase == PaperPhase.ACTIVE:
            # ── stop wins over target on the same tick (conservative) ─────────────
            if ltp <= self.stop_px:
                return PaperOutcome.STOP_HIT

            if ltp >= self.profit_target_px:
                if not signal_active:
                    # Signal is weak: take the Rs 2,000 and leave.
                    return PaperOutcome.TARGET_HIT
                # Signal still strong → lock in Rs 2,000 and trail.
                self._start_trailing()
                return None     # don't exit; continue in TRAILING phase

            if now.time() >= hard_exit:
                return PaperOutcome.MARKET_CLOSE
            return None

        # ── TRAILING phase ────────────────────────────────────────────────────────
        # The trail stop is in profit territory.  Priority: stop > weak-exit > ratchet.
        if ltp <= self.trail_stop_px:
            return PaperOutcome.TRAIL_STOP             # market reversed to the locked level

        if not signal_active:
            # Signal has weakened; book the locked profit and exit.
            return PaperOutcome.TRAIL_WEAK_EXIT

        if ltp >= self.trail_target_px:
            # Capture ALL ratchet levels in one tick (LTP may have jumped multiple steps)
            while ltp >= self.trail_target_px:
                self._ratchet_up()
            return None                     # continue holding

        if now.time() >= hard_exit:
            return PaperOutcome.MARKET_CLOSE
        return None

    def _start_trailing(self) -> None:
        """Promote ACTIVE → TRAILING: lock stop at first target, set next mini-target."""
        step_px = self.trail_step_rs / self.lot_size
        self.phase           = PaperPhase.TRAILING
        self.trail_stop_px   = self.profit_target_px          # lock Rs 2,000
        self.trail_target_px = round(self.profit_target_px + step_px, 2)
        self.locked_pnl_rs   = self.profit_target_rs

    def _ratchet_up(self) -> None:
        """Ratchet the trail stop and target up by one step."""
        step_px = self.trail_step_rs / self.lot_size
        self.trail_stop_px   = self.trail_target_px
        self.trail_target_px = round(self.trail_target_px + step_px, 2)
        self.locked_pnl_rs  += self.trail_step_rs
        self.trail_count     += 1

    def close(self, exit_px: float, exit_time: pd.Timestamp, status: PaperOutcome,
              trade_costs_rs: float = 0.0) -> None:
        self.exit_px   = exit_px
        self.exit_time = exit_time
        self.status    = status
        # Round to nearest integer Rs so that sum(p.pnl_rs) == running_pnl_rs in the
        # journal.  Using round(..., 2) previously allowed sub-rupee fractions (e.g.
        # 1498.5) that accumulated into a 1–2 Rs discrepancy vs the integer-formatted
        # journal column.  Integer rounding is the correct unit for retail P&L.
        self.pnl_rs    = round((exit_px - self.entry_px) * self.lot_size)
        self.trade_costs_rs = round(trade_costs_rs, 2)
        self.net_pnl_rs = round(self.pnl_rs - trade_costs_rs, 2)


# ─── paper trader ────────────────────────────────────────────────────────────────
class PaperTrader:
    """Live paper trading engine: manages a Rs 50k virtual book on QuantEdge signals.

    Usage in the live loop (run_live):
        paper = PaperTrader(cfg, out_dir)
        # inside the poll loop, after eng.attach_options():
        paper.on_poll(now, eng.active, eng.recent)
        paper.write(now, eng.active, eng.recent)
        # on session end:
        paper.close_all(now, eng.active, eng.recent)
    """

    def __init__(
        self,
        cfg: Config,
        out_dir: Path,
        starting_capital: float = STARTING_CAPITAL,
        profit_target_rs: float = PROFIT_TARGET_RS,
        loss_limit_rs: float    = LOSS_LIMIT_RS,
        trail_step_rs: float    = TRAIL_STEP_RS,
        max_positions: int      = MAX_POSITIONS,
        log=print,
    ):
        self.cfg              = cfg
        self.out_dir          = out_dir
        self.starting_capital = starting_capital
        self.profit_target_rs = profit_target_rs
        self.loss_limit_rs    = loss_limit_rs
        self.trail_step_rs    = trail_step_rs
        self.max_positions    = max_positions
        self.log              = log

        self.capital: float                 = starting_capital
        self.positions: list[PaperPosition] = []
        self.closed: list[PaperPosition]    = []
        self.total_pnl_rs: float            = 0.0
        self.total_costs_rs: float          = 0.0   # cumulative transaction costs
        # ── Session-date P&L tracking (Phase 3 B2) ───────────────────────────────
        # Separates today's P&L from any prior-session P&L inherited via stale JSON.
        # _session_start_* is the cumulative P&L at the START of this trading session.
        # daily_net_pnl = (total_pnl - start_pnl) - (total_costs - start_costs) + unrealised
        _today = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
        self._session_date: str = _today
        self._session_start_total_pnl_rs: float   = 0.0
        self._session_start_total_costs_rs: float = 0.0
        self._ltp_cache: dict[str, float]   = {}
        # stop-cooldown: (side, symbol) → earliest timestamp for re-entry after a stop-out
        # prevents the live engine from jumping back into a signal that just gapped through its stop.
        self._stop_cooldown_until: dict[tuple, pd.Timestamp] = {}
        self._pending: dict[tuple, pd.Timestamp] = {}
        # LTP cache: security_id → latest LTP from any source
        self._extra_ltp: dict[str, float] = {}
        # Per-instrument option LTP timestamp: security_id → pd.Timestamp of last received quote.
        # Used to calculate quote_age_s at entry and to block stale-quote entries.
        self._option_ltp_time: dict[str, pd.Timestamp] = {}
        # Last reconciliation result (written to JSON for dashboard health display)
        self._last_recon: dict = {"ok": True, "issues": [], "timestamp": ""}
        # Daily loss limit: prefer the explicit Rs amount from config (Phase 2).
        # Fall back to the legacy pct-based calculation if paper_max_daily_loss_rs == 0.
        self._max_daily_loss_rs: float = (
            cfg.paper_max_daily_loss_rs
            if cfg.paper_max_daily_loss_rs > 0
            else starting_capital * cfg.paper_max_daily_loss_pct / 100.0
        )
        # Signal deduplication registry (Phase 2)
        _today = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
        self._signal_registry = ConsumedSignalRegistry(out_dir, _today, log)
        # Entry-checkpoint registry for crash-safe entry (Phase 3)
        self._entry_checkpoints: dict[str, dict] = {}  # trade_id → checkpoint data
        # Phase 3: TradeOpportunityScorer — lazy-initialized on first use
        self._scorer = None
        # Phase 3: counterfactual tracking — rejected signal outcomes
        # {signal_id: {"rejected_at": ts, "opt": {...}, "outcome": None|str, "exit_px": None|float}}
        self._counterfactuals: dict[str, dict] = {}
        # Phase 3: last market mood score — set by on_poll from the live engine
        self._last_mood_score: float = 0.0
        # ── Live trading callbacks (Phase 2 — live execution mirroring) ──────────
        # Set by LiveTrader to receive paper trade lifecycle events.
        # These are plain callables: on_trade_opened(pos, now), on_trade_closed(pos, now)
        # They must NEVER raise — any error is logged and ignored.
        self.on_trade_opened_callback = None   # Callable[[PaperPosition, pd.Timestamp], None] | None
        self.on_trade_closed_callback = None   # Callable[[PaperPosition, pd.Timestamp], None] | None
        self.on_stop_changed_callback = None   # Callable[[PaperPosition, float, pd.Timestamp], None] | None

        # ── Skip-log deduplication (Fix: prevent log spam) ────────────────────────
        # Maps (side, symbol, reason_prefix) → epoch-float of last log time.
        # A PAPER SKIP for the same (key, reason) is suppressed if it was
        # logged within the last _SKIP_LOG_COOLDOWN_S seconds.
        self._skip_suppressed: dict[tuple, float] = {}
        _SKIP_LOG_COOLDOWN_S = 300.0   # re-log the same skip at most once per 5 min

    # ── Skip-log deduplication helpers ───────────────────────────────────────────
    _SKIP_LOG_COOLDOWN_S: float = 300.0   # suppress repeat skips for 5 min per (key, reason)

    def _skip_log(self, key: tuple, reason_prefix: str, message: str, now: pd.Timestamp) -> None:
        """Log a PAPER SKIP message at most once per 5 min per (side, symbol, reason).

        reason_prefix is a short stable string like "STOP_TOO_TIGHT" — it must NOT
        include the numeric value that changes every poll (that goes in `message`).
        """
        if self._skip_cooldown_state(key, reason_prefix, now) == LogCooldownState.COOLING:
            return  # suppress duplicate
        cache_key = (key[0], key[1], reason_prefix)
        try:
            self._skip_suppressed[cache_key] = now.timestamp()
        except AttributeError:
            self._skip_suppressed[cache_key] = 0.0
        self.log(message)

    def _clear_skip_cache(self, key: tuple) -> None:
        """Clear all cached skip entries for a signal key (call when signal disappears)."""
        to_del = [k for k in self._skip_suppressed if k[:2] == key]
        for k in to_del:
            del self._skip_suppressed[k]

    # ── Phase 3: scorer accessor ──────────────────────────────────────────────────
    @property
    def scorer(self):
        """Lazy-initialize the TradeOpportunityScorer on first access."""
        if self._scorer is None:
            ScorerCls = _get_scorer()
            self._scorer = ScorerCls(self.cfg)
        return self._scorer

    # ── Phase 5: audit trail helpers ──────────────────────────────────────────────

    def _write_closed_event(self, pos: "PaperPosition", now: pd.Timestamp) -> None:
        """Write a CLOSED paper trade event to the reporter audit trail.

        Called after every position close (stop, target, trail, session end, daily limit).
        Non-blocking: reporter failures are silently swallowed.
        """
        try:
            from .reporter import write_paper_trade_event
            write_paper_trade_event(
                trade_id=pos.trade_id or "",
                signal_id=pos.signal_id or "",
                symbol=pos.symbol,
                contract=pos.contract_name,
                side=pos.side,
                event_type="CLOSED",
                entry_time=pos.entry_time.isoformat(),
                entry_fill=pos.entry_fill or pos.entry_px,
                entry_quantity=pos.lot_size,
                n_lots=pos.n_lots,
                stop_px=pos.stop_px,
                planned_risk_rs=pos.planned_risk_rs,
                exit_time=pos.exit_time.isoformat() if pos.exit_time else now.isoformat(),
                exit_fill=pos.exit_fill or pos.exit_px or 0.0,
                exit_reason=str(pos.status),
                gross_pnl_rs=pos.pnl_rs,
                trade_costs_rs=pos.trade_costs_rs,
                net_pnl_rs=pos.net_pnl_rs,
                risk_breach_rs=pos.risk_breach_rs if pos.risk_breach_rs else 0.0,
                execution_quality=pos.execution_quality or "",
                strategy_version=STRATEGY_VERSION,
            )
        except Exception:
            pass  # reporter failure must never block trading

    # ── shortcuts ────────────────────────────────────────────────────────────────

    @classmethod
    def load(cls, cfg: "Config", out_dir: Path, *, session_date: "str | None" = None,
             **kwargs) -> "PaperTrader":
        """Restore a PaperTrader from a saved paper_trades.json (restart recovery).

        Only open positions are restored; closed trades are reloaded from the
        paper journal CSV for performance calculations.  If the JSON file does
        not exist or cannot be parsed the method returns a fresh empty trader.

        Parameters
        ----------
        session_date : str | None
            Override the date (YYYY-MM-DD) used for the stale-position guard.
            Pass when the caller knows the session date differs from the real
            wall-clock date (e.g. unit tests with a fixed ``NOW``).
            Defaults to ``pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")`` when None.
            The signal-dedup registry always loads from the real saved session
            date so consumed-signal records are found regardless of this override.
        """
        trader = cls(cfg, out_dir, **kwargs)
        _real_today = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
        # ``_today`` is the reference date for the stale-position guard.
        # When ``session_date`` is provided (test override), positions whose
        # entry_time matches ``session_date`` are treated as current-session.
        _today = session_date if session_date is not None else _real_today
        # The signal registry ALWAYS uses the real today first; we'll re-create
        # it with the saved session date below once we know what it is.
        trader._signal_registry = ConsumedSignalRegistry(out_dir, _real_today, trader.log)
        path = out_dir / "paper_trades.json"
        if not path.exists():
            # No saved state — recover from entry checkpoints if any
            trader._recover_entry_checkpoints()
            return trader
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            trader._recover_entry_checkpoints()
            return trader

        # ── Phase 3 B2: Session-date guard ───────────────────────────────────────
        # If the saved JSON is from a different session date, the total_pnl_rs it
        # contains belongs to a prior day.  Record the loaded values as session-start
        # offsets so _daily_net_pnl_rs correctly shows only today's P&L.
        saved_session_date = state.get("session_date", "")

        # Re-initialise the signal registry using the SAVED session date so that
        # consumed-signal records (which were written with that date) are correctly
        # loaded.  This is especially important when ``session_date`` was overridden
        # (e.g. in tests with a fixed NOW) and differs from _real_today.
        _registry_date = saved_session_date if saved_session_date else _real_today
        trader._signal_registry = ConsumedSignalRegistry(out_dir, _registry_date, trader.log)

        # Restore running totals
        # Prefer available_capital (net of open-position costs, accurate after Step-4 format upgrade).
        # Fall back to current_capital for old JSON where available_capital didn't exist.
        trader.capital       = float(state.get("available_capital",
                                               state.get("current_capital", trader.starting_capital)))
        trader.total_pnl_rs  = float(state.get("total_pnl_rs",       0.0))
        trader.total_costs_rs = 0.0  # will be summed from journal below; reset to avoid double-counting

        # If loaded from a prior session, record those totals as session-start offsets.
        # _session_start_total_costs_rs is intentionally left at 0.0 here because
        # total_costs_rs is reset to 0.0 above and then reconstructed from today's
        # journal entries only. So _session_start_total_costs_rs = 0.0 is correct:
        # today_costs = total_costs_rs(today_only) - 0.0 = today_only. ✓
        # Previous analysis flag "DEFECT-10" was a false alarm — no code change needed here.
        if saved_session_date and saved_session_date != _today:
            trader._session_start_total_pnl_rs   = trader.total_pnl_rs
            trader._session_start_total_costs_rs = 0.0  # costs also reset to 0 above, so offset = 0
            trader.log(
                f"  SESSION DATE MISMATCH: loaded state from {saved_session_date},"
                f" today is {_today}. Session P&L tracking starts at Rs {trader.total_pnl_rs:,.0f}."
            )
        # Restore open positions
        for item in state.get("open_positions", []):
            try:
                # entry_time_iso stores the full ISO timestamp needed for recovery.
                # entry_time (HH:MM:SS only) is the display-only field.
                ts_str = item.get("entry_time_iso") or ""
                if ts_str:
                    entry_time = pd.Timestamp(ts_str, tz=IST)
                else:
                    # fall back: use today + HH:MM:SS
                    hms = item.get("entry_time", "09:15:00")
                    entry_time = pd.Timestamp.now(tz=IST).normalize() + pd.Timedelta(
                        hours=int(hms[:2]), minutes=int(hms[3:5]), seconds=int(hms[6:8]))

                # Intraday system: positions NEVER carry over to a new trading day.
                # If the entry date is not today, return its cost to available capital
                # and skip — the exchange has already settled/expired it overnight.
                entry_date = entry_time.strftime("%Y-%m-%d")
                if entry_date != _today:
                    cost = float(item.get("cost_rs", 0.0))
                    trader.capital += cost
                    # RC-7 FIX: generate a traceable recovery/migration identity for
                    # stale positions (like TORNTPHARM: prior-session position with missing
                    # trade_id/signal_id).  This ensures audit trail completeness even
                    # when legacy records lack proper identifiers.
                    old_trade_id = str(item.get("trade_id") or "")
                    old_signal_id = str(item.get("signal_id") or "")
                    _recovery_note = (
                        f"stale:{entry_date}"
                        + (f":tid={old_trade_id[:8]}" if old_trade_id else ":tid=MISSING")
                        + (f":sid={old_signal_id[:8]}" if old_signal_id else ":sid=MISSING")
                    )
                    trader.log(
                        f"  ⚠ STALE POSITION SKIPPED: {item.get('side')} {item.get('symbol')}"
                        f" {item.get('contract', '')}"
                        f" from {entry_date} (not today {_today})"
                        f" — returning Rs {cost:,.0f} to available capital"
                        f"  [{_recovery_note}]"
                        f"  Trade must be manually reconciled against broker records."
                    )
                    continue

                phase = PaperPhase(item.get("phase", "ACTIVE"))
                _ep  = float(item["entry_px"])
                _ef  = float(item.get("entry_fill",         0.0) or 0.0)
                _ear = float(item.get("entry_ask_recorded", 0.0) or 0.0)
                pos = PaperPosition(
                    side             = item["side"],
                    symbol           = item["symbol"],
                    contract_name    = item["contract"],
                    security_id      = str(item.get("security_id") or ""),
                    opt_segment      = item.get("opt_segment", "NSE_FNO"),
                    entry_time       = entry_time,
                    entry_px         = _ep,
                    lot_size         = int(item["lot"]),
                    cost_rs          = float(item["cost_rs"]),
                    profit_target_rs = float(item.get("profit_target_rs", trader.profit_target_rs)),
                    loss_limit_rs    = float(item.get("loss_limit_rs",    trader.loss_limit_rs)),
                    profit_target_px = float(item["profit_target_px"]),
                    stop_px          = float(item["stop_px"]),
                    trail_step_rs    = float(item.get("trail_step_rs",    trader.trail_step_rs)),
                    phase            = phase,
                    trail_stop_px    = float(item.get("trail_stop_px",   0.0)),
                    trail_target_px  = float(item.get("trail_target_px", 0.0)),
                    locked_pnl_rs    = float(item.get("locked_pnl_rs",   0.0)),
                    trail_count      = int(item.get("trail_count",        0)),
                    rank             = float(item.get("rank",             0.0)),
                    quality          = str(item.get("quality",            "")),
                    rvol             = float(item.get("rvol",             0.0)),
                    spread_pct       = float(item.get("spread_pct",       0.0)),
                    # H-2: previously-missing fields — now fully restored
                    signal_id               = str(item.get("signal_id",   "") or ""),
                    trade_id                = str(item.get("trade_id",    "") or ""),
                    entry_fill              = _ef  if _ef  > 0 else _ep,
                    entry_ask_recorded      = _ear if _ear > 0 else (_ef if _ef > 0 else _ep),
                    execution_quality       = str(item.get("execution_quality", ExecutionQuality.LTP_ONLY)),
                    n_lots                  = int(item.get("n_lots", 1) or 1),
                    is_index_trade          = bool(item.get("is_index_trade", False)),
                    index_budget_rs         = float(item.get("index_budget_rs",          0.0) or 0.0),
                    planned_risk_rs         = float(item.get("planned_risk_rs",          0.0) or 0.0),
                    planned_net_risk_rs     = float(item.get("planned_net_risk_rs",      0.0) or 0.0),
                    risk_budget_rs          = float(item.get("risk_budget_rs",           0.0) or 0.0),
                    signal_stop_px          = float(item.get("signal_stop_px",           0.0) or 0.0),
                    risk_cap_stop_px        = float(item.get("risk_cap_stop_px",         0.0) or 0.0),
                    estimated_entry_costs_rs= float(item.get("estimated_entry_costs_rs", 0.0) or 0.0),
                    # Order flow at entry
                    of_verdict = str(item.get("of_verdict", "UNKNOWN") or "UNKNOWN"),
                    of_score   = float(item.get("of_score", 0.0) or 0.0),
                )
                trader.positions.append(pos)
            except (KeyError, ValueError, TypeError):
                continue   # skip corrupted entry; better to miss a position than crash
        if trader.positions:
            trader.log(f"  📋 PAPER RECOVERY: restored {len(trader.positions)} open position(s) from {path.name}")

        # H-1: restore stop-cooldown state so rapid-reentry is still blocked after restart
        for key_str, ts_str in state.get("stop_cooldowns", {}).items():
            try:
                parts = key_str.split(":", 1)
                if len(parts) != 2:
                    continue
                key = (parts[0], parts[1])
                ts  = pd.Timestamp(ts_str)
                ts  = ts if ts.tzinfo is not None else ts.tz_localize(IST)
                ts  = ts.tz_convert(IST)
                # Only restore future cooldowns (past ones are expired anyway)
                if ts > pd.Timestamp.now(tz=IST):
                    trader._stop_cooldown_until[key] = ts
            except (ValueError, TypeError, AttributeError):
                continue
        if trader._stop_cooldown_until:
            trader.log(
                f"  📋 PAPER RECOVERY: restored {len(trader._stop_cooldown_until)} "
                f"stop-cooldown(s) from previous session"
            )

        # Restore today's closed trades from journal CSV so summary() shows correct trade counts
        # after a restart. Capital and P&L totals are already restored from the JSON above;
        # we just need self.closed populated for trade-count metrics.
        journal_path = out_dir / "paper_journal.csv"
        today_str = pd.Timestamp.now(tz=IST).strftime("%Y-%m-%d")
        if journal_path.exists():
            try:
                with journal_path.open() as jf:
                    for row in csv.DictReader(jf):
                        if row.get("date") != today_str:
                            continue
                        try:
                            entry_px   = float(row.get("entry_px", 0) or 0)
                            exit_px    = float(row.get("exit_px", 0) or 0)
                            lot        = int(row.get("lot_size", 1) or 1)
                            cost_rs    = float(row.get("cost_rs", 0) or 0)
                            # gross_pnl_rs is the new field; pnl_rs is the backward-compat alias
                            gross_pnl  = float(row.get("gross_pnl_rs") or row.get("pnl_rs") or 0)
                            trade_cost = float(row.get("trade_costs_rs", 0) or 0)
                            net_pnl    = float(row.get("net_pnl_rs") or gross_pnl)

                            hms = row.get("entry_time", "09:15:00")
                            entry_time = pd.Timestamp.now(tz=IST).normalize() + pd.Timedelta(
                                hours=int(hms[:2]), minutes=int(hms[3:5]), seconds=int(hms[6:8]))

                            exit_hms = row.get("exit_time", "")
                            if exit_hms:
                                exit_time = pd.Timestamp.now(tz=IST).normalize() + pd.Timedelta(
                                    hours=int(exit_hms[:2]), minutes=int(exit_hms[3:5]),
                                    seconds=int(exit_hms[6:8]))
                            else:
                                exit_time = entry_time

                            status_str = row.get("status", "OPEN")
                            try:
                                status = PaperOutcome(status_str)
                            except ValueError:
                                status = PaperOutcome.MARKET_CLOSE

                            pos = PaperPosition(
                                side          = row.get("side", "LONG"),
                                symbol        = row.get("symbol", ""),
                                contract_name = row.get("contract", ""),
                                security_id   = "",
                                entry_time    = entry_time,
                                entry_px      = entry_px,
                                lot_size      = lot,
                                cost_rs       = cost_rs,
                                profit_target_rs = trader.profit_target_rs,
                                loss_limit_rs    = trader.loss_limit_rs,
                                profit_target_px = float(row.get("profit_target_px", 0) or 0) or entry_px,
                                stop_px          = float(row.get("stop_px", 0) or 0) or entry_px * 0.8,
                                trail_step_rs    = trader.trail_step_rs,
                                trade_id         = row.get("trade_id", ""),
                                signal_id        = row.get("signal_id", ""),
                                n_lots           = int(row.get("n_lots", 1) or 1),
                                is_index_trade   = row.get("is_index_trade") in ("1", "True", "true"),
                                planned_risk_rs  = float(row.get("planned_risk_rs", 0) or 0),
                                risk_budget_rs   = float(row.get("risk_budget_rs", 0) or 0),
                                rank             = float(row.get("rank", 0) or 0),
                                quality          = row.get("quality", ""),
                                rvol             = float(row.get("rvol", 0) or 0),
                                spread_pct       = float(row.get("spread_pct", 0) or 0),
                                trail_count      = int(row.get("trail_count", 0) or 0),
                                locked_pnl_rs    = float(row.get("locked_pnl_rs", 0) or 0),
                            )
                            pos.status       = status
                            pos.exit_px      = exit_px
                            pos.exit_time    = exit_time
                            pos.pnl_rs       = gross_pnl
                            pos.trade_costs_rs = trade_cost
                            pos.net_pnl_rs   = net_pnl
                            trader.closed.append(pos)
                            # Sum costs from journal (may differ from JSON due to rounding)
                            trader.total_costs_rs += trade_cost
                        except (ValueError, TypeError, KeyError):
                            continue   # skip corrupted rows
            except (OSError, csv.Error):
                pass  # journal missing or unreadable: use totals from JSON

        if trader.closed:
            trader.log(f"  📋 PAPER RECOVERY: restored {len(trader.closed)} closed trade(s) from journal for today")

        # ── Phase 3 B1: Recover any uncommitted entry checkpoints ────────────────
        trader._recover_entry_checkpoints()

        return trader

    def _calc_costs_rs(self, entry_px: float, exit_px: float, lot: int, opt_segment: str = "NSE_FNO") -> float:
        """Calculate all-in transaction costs for one round-trip paper trade (Rs).

        Components (2025 NSE/BSE rates, configurable via Config):
          Brokerage      : flat per lot (zero-brokerage model cap)
          STT            : 0.0625 % of sell-side turnover (options only)
          Exchange charge: 0.0503 % of combined turnover (NSE); same for BSE_FNO
          SEBI fee       : 0.0001 % of combined turnover
          GST            : 18 % on (brokerage + exchange charge)
          Stamp duty     : 0.003 % of buy-side turnover only
        """
        cfg = self.cfg
        buy_turnover  = entry_px * lot
        sell_turnover = exit_px  * lot
        total_turnover = buy_turnover + sell_turnover
        brokerage = cfg.paper_brokerage_rs
        exc_charge = cfg.paper_exc_charge_pct / 100.0 * total_turnover
        sebi       = cfg.paper_sebi_pct       / 100.0 * total_turnover
        gst        = cfg.paper_gst_pct        / 100.0 * (brokerage + exc_charge)
        stt        = cfg.paper_stt_sell_pct   / 100.0 * sell_turnover   # options: sell-side only
        stamp      = cfg.paper_stamp_duty_pct / 100.0 * buy_turnover    # buy-side only
        return round(brokerage + stt + exc_charge + sebi + gst + stamp, 2)

    @property
    def _daily_loss_rs(self) -> float:
        """Today's gross realised loss (positive number, Rs). Session-date scoped."""
        today_gross_realised = self.total_pnl_rs - self._session_start_total_pnl_rs
        return -min(0.0, today_gross_realised)

    @property
    def _daily_net_pnl_rs(self) -> float:
        """Today's net P&L = today's net realised + current net unrealised.

        Session-date scoped (Phase 3 B2): only P&L earned THIS session is counted.
        If the system restarted with a stale paper_trades.json from a prior session,
        _session_start_* offsets prevent cross-session contamination.

        Conservative: estimated exit costs are deducted from open-position unrealised P&L.
        """
        # Today's net realised = total since start − what we inherited from prior sessions
        today_net_realised = (
            (self.total_pnl_rs  - self._session_start_total_pnl_rs)
            - (self.total_costs_rs - self._session_start_total_costs_rs)
        )
        unr = 0.0
        for pos in self.positions:
            if not pos.is_open:
                continue
            ltp = (self._extra_ltp.get(pos.security_id)
                   or self._ltp_cache.get(pos.security_id))
            if ltp and ltp > 0:
                gross = (ltp - pos.entry_px) * pos.lot_size
                est_costs = self._calc_costs_rs(pos.entry_px, ltp,
                                                pos.lot_size, pos.opt_segment)
                unr += gross - est_costs
        return today_net_realised + unr

    @property
    def _daily_limit_breached(self) -> bool:
        """True when today's net P&L (realised + unrealised) is at or below -daily_loss_limit."""
        return self._daily_net_pnl_rs <= -self._max_daily_loss_rs

    @property
    def _open_keys(self) -> set[tuple[str, str]]:
        return {p.key for p in self.positions if p.is_open}

    @property
    def _open_count(self) -> int:
        return sum(1 for p in self.positions if p.is_open)

    @property
    def _aggregate_open_risk_rs(self) -> float:
        """Sum of max_risk_rs across all currently open positions (Phase D gate)."""
        return sum(
            max(0.0, (p.entry_px - p.stop_px) * p.lot_size)
            for p in self.positions if p.is_open
        )

    # ── LTP resolution ───────────────────────────────────────────────────────────
    def _refresh_ltp_cache(self, active: dict, recent: list, now: pd.Timestamp | None = None) -> None:
        # RC-1 FIX (stale cache timestamp): Only update _ltp_cache with signal option_ltp
        # values as a last-resort fallback price — do NOT update _option_ltp_time here.
        # Timestamps are only valid when they come from a genuine market-data event
        # (extra_ltp, populated by ingest() with the actual receipt time).
        # Stamping a signal's cached option_ltp with the current poll time makes stale
        # prices appear fresh and can silently block stale-quote detection at entry.
        for sig in list(active.values()) + recent:
            if sig.option and sig.option_ltp and sig.option_ltp > 0:
                sid = str(sig.option.get("security_id") or "")
                if sid:
                    # Only update _ltp_cache when we have no fresher data from extra_ltp.
                    # Never overwrite an extra_ltp entry (which carries a genuine timestamp)
                    # with a signal's potentially-stale cached LTP.
                    if sid not in self._extra_ltp:
                        self._ltp_cache[sid] = sig.option_ltp
                    # Crucially: do NOT set self._option_ltp_time[sid] = now.
                    # That would make an old signal price appear freshly received.

    def _get_quote_age_s(self, security_id: str, now: pd.Timestamp) -> float:
        """Return age of the last received option quote in seconds (∞ if never seen)."""
        t = self._option_ltp_time.get(security_id)
        if t is None:
            return float("inf")
        return (now - t).total_seconds()

    def _option_ltp_freshness_state(self, security_id: str, now: pd.Timestamp) -> QuoteFreshnessState:
        """NEVER_RECEIVED if no quote seen; FRESH within paper_max_quote_age_s (inclusive); STALE beyond."""
        t = self._option_ltp_time.get(security_id)
        if t is None:
            return QuoteFreshnessState.NEVER_RECEIVED
        return (QuoteFreshnessState.FRESH
                if (now - t).total_seconds() <= self.cfg.paper_max_quote_age_s
                else QuoteFreshnessState.STALE)

    def _skip_cooldown_state(self, key: tuple, reason_prefix: str, now: pd.Timestamp) -> LogCooldownState:
        """COOLING if this (key, reason) was logged within _SKIP_LOG_COOLDOWN_S; ELIGIBLE otherwise."""
        cache_key = (key[0], key[1], reason_prefix)
        last_ts = self._skip_suppressed.get(cache_key, 0.0)
        try:
            now_epoch = now.timestamp()
        except AttributeError:
            now_epoch = 0.0
        if last_ts == 0.0:
            return LogCooldownState.NEVER_EMITTED
        return (LogCooldownState.ELIGIBLE
                if now_epoch - last_ts >= self._SKIP_LOG_COOLDOWN_S
                else LogCooldownState.COOLING)

    def _get_option_ltp(
        self, pos: "PaperPosition", active: dict, recent: list
    ) -> float | None:
        # 1. Try live signal (highest priority — same poll cycle)
        key = pos.key
        sig = active.get(key)
        if sig is not None and sig.option_ltp and sig.option_ltp > 0:
            return sig.option_ltp
        # 2. Try extra_ltp: option IDs the live engine fetched specifically for open paper positions
        if pos.security_id and pos.security_id in self._extra_ltp:
            return self._extra_ltp[pos.security_id]
        # 3. Try recent signals
        for s in recent:
            if (
                s.side == pos.side
                and s.stock.symbol == pos.symbol
                and s.option
                and str(s.option.get("security_id") or "") == pos.security_id
                and s.option_ltp and s.option_ltp > 0
            ):
                return s.option_ltp
        # 4. Fall back to general LTP cache
        return self._ltp_cache.get(pos.security_id)

    # ── signal quality for trailing ───────────────────────────────────────────────
    def _is_signal_still_active(
        self, pos: PaperPosition, active: dict, recent: list
    ) -> bool:
        """Return True if the live signal is still passing quality gates.

        Used to decide whether to:
          - start trailing when target is first hit, or just take the Rs 2,000
          - keep trailing vs exit at the locked level during TRAILING phase

        Conservative: if the signal has dropped from active (even if only briefly),
        treat it as not active so we lock in the profit rather than chasing further.
        """
        key = pos.key
        sig = active.get(key)
        if sig is None:
            return False    # signal not in active confirmed list
        # Must still be passing all live gates AND not a buyer trap
        return (
            sig.ev.passes
            and sig.opt_quality != OptionQuality.BUYER_TRAP
            and sig.ev.rvol >= MIN_RVOL
        )

    def _cooldown_state(self, key: tuple, now: pd.Timestamp) -> CooldownState:
        """Return the current re-entry cooldown state for a (side, symbol) pair.

        COOLING: a stop-out or trail-stop occurred recently; re-entry is blocked.
        CLEAR:   cooldown has expired or was never set; the position may be re-entered.
        """
        if now < self._stop_cooldown_until.get(key, now):
            return CooldownState.COOLING
        return CooldownState.CLEAR

    def _pending_signal_state(
        self, key: tuple, now: pd.Timestamp, active: dict
    ) -> PendingSignalState:
        """Derive the removal-or-keep state for a pending (side, symbol) key.

        Should only be called for keys that are present in self._pending.

        AWAITING_OPTION  — signal is active but its option plan has not arrived yet; keep.
        ENTERED          — option plan is now attached; entry will be attempted; remove.
        TIMED_OUT        — option never arrived within paper_pending_timeout_s; remove.
        FADED_BEFORE_OPT — signal left the active dict before the option arrived; remove.
        """
        first_seen = self._pending[key]
        sig = active.get(key)
        if sig is None:
            self._clear_skip_cache(key)   # signal gone — reset skip-log cache
            return PendingSignalState.FADED_BEFORE_OPT
        if sig.option is None:
            # Ensure tz-awareness before arithmetic (defensive: should always be tz-aware)
            if first_seen.tzinfo is None:
                first_seen = first_seen.tz_localize(IST)
            _now = now if now.tzinfo is not None else pd.Timestamp(now, tz=IST)
            if (_now - first_seen).total_seconds() > self.cfg.paper_pending_timeout_s:
                return PendingSignalState.TIMED_OUT
            return PendingSignalState.AWAITING_OPTION
        return PendingSignalState.ENTERED

    # ── main poll callback ────────────────────────────────────────────────────────
    def on_poll(self, now: pd.Timestamp, active: dict, recent: list,
                extra_ltp: dict | None = None,
                mood_score: float = 0.0) -> None:
        """Main update: refresh LTPs, close positions, open new ones.

        extra_ltp maps option security_id (str) → live LTP from the quote feed.
        mood_score is passed from the live engine so the scorer can use market context.
        """
        self._extra_ltp = extra_ltp or {}
        # Track freshness: any security_id arriving via extra_ltp is live right now
        for sid in self._extra_ltp:
            self._option_ltp_time[sid] = now
        # Phase 3: store mood score for use in scorer (avoid passing through call chain)
        self._last_mood_score = mood_score
        self._refresh_ltp_cache(active, recent, now)
        self._update_open_positions(now, active, recent)
        self._enforce_daily_loss_limit(now, active, recent)
        self._update_pending(now, active)
        self._try_open_positions(now, active)

    def _enforce_daily_loss_limit(
        self, now: pd.Timestamp, active: dict, recent: list
    ) -> None:
        """Trigger protective liquidation when the daily net loss limit is breached."""
        if not self._daily_limit_breached:
            return
        open_pos = [p for p in self.positions if p.is_open]
        if not open_pos:
            return
        self.log(
            f"  DAILY LOSS LIMIT BREACHED"
            f"  net Rs {self._daily_net_pnl_rs:,.0f}"
            f" (limit -Rs {self._max_daily_loss_rs:,.0f})"
            f"  -- PROTECTIVE LIQUIDATION of {len(open_pos)} position(s)"
        )
        exit_sf = 1.0 - self.cfg.paper_exit_slippage_pct / 100.0
        for pos in list(open_pos):
            ltp = self._get_option_ltp(pos, active, recent)
            # RC-5 FIX: when no executable quote exists during forced liquidation,
            # do NOT substitute entry_px (which fabricates a zero-P&L exit).
            # Record unresolved state and skip — position stays open until recovered.
            if ltp is None or ltp <= 0:
                pos.execution_quality = ExecutionQuality.NO_EXECUTABLE_QUOTE
                self.log(
                    f"  ⚠️ NO_EXECUTABLE_QUOTE (daily limit exit): {pos.symbol}"
                    f" — no LTP; cannot execute forced liquidation honestly."
                    f" Position left open pending market-data recovery."
                )
                continue  # don't close with a fabricated price
            # RC-5 FIX: for trailing, don't use max(ltp, trail_stop_px).
            # If market has gapped below trail_stop, the actual fill is at LTP, not the locked level.
            exit_px  = round(ltp * exit_sf, 2)
            pos.exit_fill = exit_px
            costs = self._calc_costs_rs(
                pos.entry_px, exit_px, pos.lot_size, pos.opt_segment)
            pos.close(exit_px, now, PaperOutcome.MARKET_CLOSE, trade_costs_rs=costs)
            self.capital       += pos.cost_rs + pos.pnl_rs
            self.total_pnl_rs  += pos.pnl_rs
            self.total_costs_rs += costs
            self.closed.append(pos)
            self.positions.remove(pos)
            self.log(
                f"  PROTECTIVE LIQUIDATION  {pos.side} {pos.symbol}"
                f"  entry {pos.entry_px:.2f} -> {exit_px:.2f}"
                f"  P&L Rs {pos.pnl_rs:+,.0f}  net Rs {pos.net_pnl_rs:+,.0f}"
            )

    def _update_pending(self, now: pd.Timestamp, active: dict) -> None:
        """Track signals that qualify but have no option yet. Enter immediately when option arrives."""
        if now.time() >= self.cfg.last_entry:
            self._pending.clear()   # no new entries after last_entry — just manage open positions
            return
        # Daily loss limit: block and clear pending entries.
        if self._daily_limit_breached:
            self._pending.clear()
            return
        open_keys = self._open_keys
        to_remove = []
        for key in list(self._pending.keys()):
            state = self._pending_signal_state(key, now, active)
            if state == PendingSignalState.AWAITING_OPTION:
                continue  # option not yet attached; keep waiting
            to_remove.append(key)
            if state != PendingSignalState.ENTERED:
                continue  # signal faded or timed out; no entry attempt
            # option has arrived — try to enter now
            sig = active[key]
            if key in open_keys:
                continue
            if self._cooldown_state(key, now) == CooldownState.COOLING:
                continue
            if self._open_count >= self.max_positions:
                continue
            opt = sig.option
            cost_rs = opt["entry"] * opt["lot"]
            if cost_rs > self.capital:
                continue
            if not self._is_viable(opt):
                continue
            if not self._passes_quality_gates(sig):
                continue
            self._open(sig, now)
        for k in to_remove:
            self._pending.pop(k, None)

    # ── position management ───────────────────────────────────────────────────────
    def _update_open_positions(
        self, now: pd.Timestamp, active: dict, recent: list
    ) -> None:
        for pos in list(self.positions):
            if not pos.is_open:
                continue
            ltp = self._get_option_ltp(pos, active, recent)
            if ltp is None or ltp <= 0:
                continue

            signal_active = self._is_signal_still_active(pos, active, recent)
            status        = pos.check_exit(ltp, now, self.cfg.opt_hard_exit, signal_active)

            if status is None:
                # Position still open.  Log only on the exact poll when the state changed.
                if pos.is_trailing and not pos._logged_trail_start:
                    # First tick in TRAILING phase — log once
                    pos._logged_trail_start = True
                    pos._logged_trail_count = 0
                    self.log(
                        f"  📋 TRAIL STARTED  {pos.side} {pos.symbol}"
                        f"  stop locked at Rs {pos.locked_pnl_rs:,.0f} profit"
                        f"  ({pos.trail_stop_px:.2f})"
                        f"  next target {pos.trail_target_px:.2f}"
                        f"  (+Rs {pos.trail_step_rs:,.0f} more)"
                    )
                    # Notify live trader that the stop level changed
                    if self.on_stop_changed_callback is not None:
                        try:
                            self.on_stop_changed_callback(pos, pos.trail_stop_px, now)
                        except Exception as _cb_err:
                            self.log(f"  ! on_stop_changed_callback error (trail start): {_cb_err}")
                elif pos.is_trailing and pos.trail_count > pos._logged_trail_count:
                    # One or more ratchets happened since last log
                    pos._logged_trail_count = pos.trail_count
                    self.log(
                        f"  📋 TRAIL RATCHET ↑ {pos.side} {pos.symbol}"
                        f"  step {pos.trail_count}"
                        f"  locked Rs {pos.locked_pnl_rs:,.0f}"
                        f"  stop {pos.trail_stop_px:.2f}"
                        f"  next target {pos.trail_target_px:.2f}"
                    )
                    # Notify live trader that the stop ratcheted up
                    if self.on_stop_changed_callback is not None:
                        try:
                            self.on_stop_changed_callback(pos, pos.trail_stop_px, now)
                        except Exception as _cb_err:
                            self.log(f"  ! on_stop_changed_callback error (ratchet): {_cb_err}")
                continue

            # ── Phase C: determine exit price with bid-side slippage ─────────────────
            # For LTP-based exits (MARKET_CLOSE), the market bid is typically below LTP
            # by half the spread. Apply configurable adverse exit slippage.
            exit_slippage_factor = 1.0 - self.cfg.paper_exit_slippage_pct / 100.0
            if status == PaperOutcome.STOP_HIT:
                exit_px = min(ltp, pos.stop_px)         # gap-down slippage model
            elif status == PaperOutcome.TARGET_HIT:
                # RC-5 FIX: apply exit slippage to target — can't guarantee exact fill.
                # LTP ≥ target when this triggers; actual fill is bid which is ≤ LTP.
                # Applying slippage to the target is realistic and conservative.
                exit_px = round(pos.profit_target_px * exit_slippage_factor, 2)
            elif status == PaperOutcome.TRAIL_STOP:
                # RC-5 FIX: gap-down model — LTP dropped to or below trail_stop_px.
                # Actual fill is min(ltp, trail_stop), same logic as STOP_HIT.
                # Previous code used trail_stop_px exactly, fabricating a fill at
                # a price the market may have already gapped through.
                exit_px = min(ltp, pos.trail_stop_px)
            elif status == PaperOutcome.TRAIL_WEAK_EXIT:
                # RC-5 FIX: signal weakened while LTP is ABOVE the trail stop.
                # Exit at current market (bid-side slippage); LTP > trail_stop here
                # so exiting at trail_stop would unnecessarily crystallize less profit.
                exit_px = round(ltp * exit_slippage_factor, 2)
            else:
                # MARKET_CLOSE: apply bid-side slippage to the LTP
                exit_px = round(ltp * exit_slippage_factor, 2)

            # Phase D: Risk breach detection
            # If the actual realised loss exceeds the configured loss_limit_rs, record it.
            actual_pnl = round((exit_px - pos.entry_px) * pos.lot_size)
            configured_max_loss = pos.loss_limit_rs  # the per-trade loss budget
            risk_breach = max(0.0, -actual_pnl - configured_max_loss) if actual_pnl < 0 else 0.0
            if risk_breach > 0:
                self.log(
                    f"  ⚠️  RISK BREACH"
                    f"  {pos.side} {pos.symbol}  actual_loss Rs {-actual_pnl:,.0f}"
                    f"  > configured Rs {configured_max_loss:,.0f}"
                    f"  breach Rs {risk_breach:,.0f}"
                    f"  reason {status}  exit {exit_px:.2f}"
                )
            pos.risk_breach_rs = round(risk_breach, 2)
            pos.exit_fill = exit_px

            costs = self._calc_costs_rs(pos.entry_px, exit_px, pos.lot_size, pos.opt_segment)
            pos.close(exit_px, now, status, trade_costs_rs=costs)
            self.capital      += pos.cost_rs + pos.pnl_rs
            self.total_pnl_rs += pos.pnl_rs
            self.total_costs_rs += costs
            self.closed.append(pos)
            self.positions.remove(pos)

            # Phase 5: write CLOSED event to audit trail
            self._write_closed_event(pos, now)

            # -- Live trading callback (Phase 2) ---------------------------------
            if self.on_trade_closed_callback is not None:
                try:
                    self.on_trade_closed_callback(pos, now)
                except Exception as _cb_err:
                    self.log(f"  ! live on_trade_closed error: {_cb_err}")

            # ── cooldown: prevent re-entering the same signal too soon after any exit ──
            if status == PaperOutcome.STOP_HIT:
                # Phase 1 fix (DEFECT-8): cooldown duration now comes from Config.
                # Previously hard-coded as interval_min * 5 = 25 min (non-configurable).
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=self.cfg.paper_cooldown_stop_min)
                )
            elif status == PaperOutcome.TRAIL_STOP:
                # Phase 1 fix (DEFECT-8): cooldown duration now comes from Config.
                # Previously hard-coded as interval_min * 3 = 15 min (non-configurable).
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=self.cfg.paper_cooldown_trail_min)
                )
            elif status in (PaperOutcome.TARGET_HIT, PaperOutcome.TRAIL_WEAK_EXIT):
                # Phase 1 fix (DEFECT-8): cooldown duration now comes from Config.
                # 15 min after profitable exit: prevents the SAME contract being
                # re-entered 2-4× in a minute (GODREJCP x3, KAYNES x4 today)
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=self.cfg.paper_cooldown_target_min)
                )
            # MARKET_CLOSE: session over, no re-entry needed

            emoji = {
                PaperOutcome.TARGET_HIT      : "🎯",
                PaperOutcome.STOP_HIT        : "🛑",
                PaperOutcome.TRAIL_STOP      : "🔒",
                PaperOutcome.TRAIL_WEAK_EXIT : "📉",
                PaperOutcome.MARKET_CLOSE    : "⏰",
            }.get(status, "✗")

            trail_note = ""
            if pos.phase == PaperPhase.TRAILING or pos.trail_count > 0 or status in (PaperOutcome.TRAIL_STOP, PaperOutcome.TRAIL_WEAK_EXIT):
                trail_note = (
                    f"  [trailed {pos.trail_count}× locked Rs {pos.locked_pnl_rs:,.0f}]"
                )

            self.log(
                f"  📋 PAPER {status} {emoji}"
                f"  {pos.side} {pos.symbol}  {pos.contract_name}"
                f"  entry {pos.entry_px:.2f} → {exit_px:.2f}"
                f"  P&L Rs {pos.pnl_rs:+,.0f}"
                f"{trail_note}"
                f"  |  book Rs {self.capital:,.0f}  total Rs {self.total_pnl_rs:+,.0f}"
            )

    def _try_open_positions(self, now: pd.Timestamp, active: dict) -> None:
        if now.time() >= self.cfg.last_entry:
            return
        # Daily loss limit: stop opening new positions if max drawdown is breached.
        if self._daily_limit_breached:
            return
        while self._open_count < self.max_positions:
            candidates = self._rank_signals(active, now)
            progress = False
            for sig in candidates:
                opt     = sig.option
                cost_rs = opt["entry"] * opt["lot"]
                if cost_rs > self.capital:
                    continue
                if not self._is_viable(opt):
                    continue
                # 5-bar stop cooldown: skip if we stopped out of this signal recently
                sig_key = (sig.side, sig.stock.symbol)
                if self._cooldown_state(sig_key, now) == CooldownState.COOLING:
                    continue
                # ── Bug fix: check _open_count before and after to detect actual commitment ──
                # _open() has many early-return paths (stale quote, risk exceeded, etc.)
                # Setting opened=True without verifying commitment causes stall loops.
                count_before = self._open_count
                self._open(sig, now)
                if self._open_count > count_before:
                    # A position was actually committed — real progress
                    progress = True
                    break
                # _open rejected — try the next candidate in this poll cycle
                # but do NOT set progress=True (no position was opened)
            if not progress:
                break

    def _passes_quality_gates(self, sig) -> bool:
        """Shared quality check used by both _rank_signals and _update_pending.

        Phase 3 addition: when paper_require_opt_quality=True (default), entry
        requires opt_quality to be ABOVE_VWAP or SHORT_COVERING_BLAST whenever
        the option's exchange VWAP is known (> 0).

        UNKNOWN is allowed only when option_vwap is None/0 (VWAP not yet published
        — typical in the opening minutes before the option has sufficient volume).

        Evidence: Dec 04 — MARUTI (−₹2,428) and HINDUNILVR (−₹3,870) both had
        blank opt_quality while every winning trade had ABOVE_VWAP or SC_BLAST.
        Adding this gate blocks both losers and costs zero wins.
        """
        if not sig.ev.passes:                               return False
        if sig.opt_quality == OptionQuality.BUYER_TRAP:    return False
        if sig.ev.rvol < MIN_RVOL:                         return False
        opt = sig.option or {}
        if opt.get("spread_pct", 999) > MAX_SPREAD_PCT:    return False
        if opt.get("oi", 0) < MIN_OI_LOTS * opt.get("lot", 1): return False
        if sig.rank < MIN_RANK:                             return False

        # Phase 3: option quality gate
        if self.cfg.paper_require_opt_quality:
            opt_vwap = getattr(sig, "option_vwap", None)
            vwap_known = opt_vwap is not None and float(opt_vwap or 0) > 0
            if vwap_known:
                allowed = (OptionQuality.ABOVE_VWAP, OptionQuality.SHORT_COVERING_BLAST)
                if sig.opt_quality not in allowed:
                    return False

        return True

    def _rank_signals(self, active: dict, now: pd.Timestamp) -> list:
        open_keys = self._open_keys
        result    = []
        for key, sig in active.items():
            if key in open_keys:                                    continue
            if not sig.ev.passes:                                   continue
            opt = sig.option
            if opt is None:
                # No option yet — record as pending so we enter immediately when it arrives
                if (key not in self._pending
                        and self._cooldown_state(key, now) != CooldownState.COOLING
                        and sig.opt_quality != OptionQuality.BUYER_TRAP
                        and sig.ev.rvol >= MIN_RVOL
                        and sig.rank >= MIN_RANK):
                    # Always store a tz-aware timestamp to prevent tz-naive/aware arithmetic crash.
                    _ts = now if now.tzinfo is not None else pd.Timestamp(now, tz=IST)
                    self._pending[key] = _ts   # tz-aware timestamp from the caller
                continue
            if sig.opt_quality == OptionQuality.BUYER_TRAP:        continue
            if sig.ev.rvol < MIN_RVOL:                             continue
            if opt.get("spread_pct", 999) > MAX_SPREAD_PCT:        continue
            if opt.get("oi", 0) < MIN_OI_LOTS * opt["lot"]:        continue
            if sig.rank < MIN_RANK:                                 continue
            # Phase 3: option quality gate (mirrors _passes_quality_gates)
            if self.cfg.paper_require_opt_quality:
                _vwap = getattr(sig, "option_vwap", None)
                if _vwap is not None and float(_vwap or 0) > 0:
                    if sig.opt_quality not in (OptionQuality.ABOVE_VWAP,
                                                OptionQuality.SHORT_COVERING_BLAST):
                        continue

            # ── Phase 3: portfolio-aware concentration check ──────────────────
            # Reject if adding this signal would exceed direction or underlying limits
            if not self._portfolio_allows(sig):
                continue

            result.append(sig)

        # Phase 3: score with TradeOpportunityScorer and sort by opportunity_score
        # Exclude DATA_DEGRADED signals (stale quotes) — they will be rejected by _open()
        # anyway, so showing them in the ranked list wastes capacity.
        scored = []
        for sig in result:
            sid = str(opt.get("security_id") or "") if (opt := sig.option) else ""
            age_s = self._get_quote_age_s(sid, now) if sid else float("inf")
            mood = getattr(self, "_last_mood_score", 0.0)
            sc = self.scorer.score(
                sig,
                mood_score=mood,
                quote_age_s=age_s,
                profit_target_rs=self.profit_target_rs,
                loss_limit_rs=self.loss_limit_rs,
            )
            # Exclude DATA_DEGRADED: will be rejected by _open() anyway
            if sc.verdict == "DATA_DEGRADED":
                continue
            scored.append((sig, sc.opportunity_score, sc.verdict))

        # Prioritise: EXECUTABLE > PROVISIONAL > others, then by opportunity_score
        def _sort_key(item):
            _, opp_score, verdict = item
            if verdict == "EXECUTABLE":
                return 1000.0 + opp_score
            if verdict == "PROVISIONAL":
                return 500.0 + opp_score
            return opp_score

        scored.sort(key=_sort_key, reverse=True)
        return [sig for sig, _, _ in scored]

    def _portfolio_allows(self, sig) -> bool:
        """Phase 3: portfolio-aware concentration gate.

        Returns False if accepting this signal would breach:
          - paper_max_long_positions or paper_max_short_positions (direction limit)
          - paper_max_per_underlying (same underlying in portfolio)

        Limits of 0 mean disabled (default for direction limits).
        paper_max_per_underlying=1 (default) prevents double-stacking same stock/index.
        """
        cfg = self.cfg
        open_positions = [p for p in self.positions if p.is_open]
        sym = sig.stock.symbol

        # Direction concentration check
        if sig.side == "LONG" and cfg.paper_max_long_positions > 0:
            long_count = sum(1 for p in open_positions if p.side == "LONG")
            if long_count >= cfg.paper_max_long_positions:
                return False
        elif sig.side == "SHORT" and cfg.paper_max_short_positions > 0:
            short_count = sum(1 for p in open_positions if p.side == "SHORT")
            if short_count >= cfg.paper_max_short_positions:
                return False

        # Same-underlying concentration check
        if cfg.paper_max_per_underlying > 0:
            underlying_count = sum(1 for p in open_positions if p.symbol == sym)
            if underlying_count >= cfg.paper_max_per_underlying:
                return False

        return True

    def _is_viable(self, opt: dict) -> bool:
        """Signal stop must be viable as an intraday option stop.

        Uses the signal's delta-adjusted stop (opt["stop"]) for all checks.
        The old hybrid Rs-500/lot formula created 1-3% stops for expensive options
        (BANKNIFTY, NIFTY, MARUTI etc.), which are hit by normal bid-ask noise.
        """
        lot      = opt["lot"]
        entry_px = opt["entry"]
        sig_stop  = opt.get("stop", entry_px * 0.85)
        stop_pu   = entry_px - sig_stop              # signal stop distance per unit
        spread_rs = (opt.get("spread_pct", 0) / 100) * entry_px

        if entry_px < MIN_ENTRY_PX:                                   return False
        if stop_pu <= 0 or stop_pu / entry_px * 100 < MIN_STOP_PCT:  return False
        if spread_rs > 0 and stop_pu < spread_rs:                     return False
        # Paper-trading RR check: skip if potential loss >> profit_target
        # (badly sized options with negative expected value at the paper target level)
        max_loss_rs = stop_pu * lot
        if max_loss_rs > 2.5 * self.profit_target_rs:                 return False
        return True

    # ── Phase 3: Crash-safe entry checkpoint methods ─────────────────────────────

    def _write_entry_checkpoint(
        self, trade_id: str, signal_id: str, pos: "PaperPosition", now: pd.Timestamp
    ) -> None:
        """Write an atomic entry checkpoint for crash recovery.

        Called BEFORE signal consumption so that a crash at any point in _open()
        leaves a recoverable record. write() and load() clean up committed checkpoints.
        """
        try:
            self.out_dir.mkdir(exist_ok=True)
            data = {
                "state": EntryState.RESERVED,
                "trade_id": trade_id,
                "signal_id": signal_id,
                "symbol": pos.symbol,
                "side": pos.side,
                "contract": pos.contract_name,
                "security_id": pos.security_id,
                "opt_segment": pos.opt_segment,
                "entry_time_iso": pos.entry_time.isoformat(),
                "entry_px": pos.entry_px,
                "entry_fill": pos.entry_fill,
                "entry_ask_recorded": pos.entry_ask_recorded,
                "lot_size": pos.lot_size,
                "cost_rs": pos.cost_rs,
                "profit_target_rs": pos.profit_target_rs,
                "loss_limit_rs": pos.loss_limit_rs,
                "profit_target_px": pos.profit_target_px,
                "stop_px": pos.stop_px,
                "trail_step_rs": pos.trail_step_rs,
                "risk_budget_rs": pos.risk_budget_rs,
                "planned_risk_rs": pos.planned_risk_rs,
                "signal_stop_px": pos.signal_stop_px,
                "risk_cap_stop_px": pos.risk_cap_stop_px,
                "n_lots": pos.n_lots,
                "is_index_trade": pos.is_index_trade,
                "execution_quality": pos.execution_quality,
                "rank": pos.rank,
                "quality": pos.quality,
                "rvol": pos.rvol,
                "spread_pct": pos.spread_pct,
                "written_at": now.isoformat(),
            }
            cp_path = self.out_dir / f"entry_checkpoint_{trade_id}.json"
            tmp = cp_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, default=str))
            tmp.replace(cp_path)
        except OSError:
            pass  # checkpoint write failure is non-fatal (crash safety degrades gracefully)

    def _cleanup_entry_checkpoints(self) -> None:
        """Delete checkpoints for trades that are now committed in paper_trades.json."""
        committed_ids = (
            {p.trade_id for p in self.positions if p.trade_id}
            | {p.trade_id for p in self.closed if p.trade_id}
        )
        for cp in self.out_dir.glob("entry_checkpoint_*.json"):
            try:
                data = json.loads(cp.read_text())
                if data.get("trade_id") in committed_ids:
                    cp.unlink(missing_ok=True)
            except (OSError, ValueError):
                try:
                    cp.unlink(missing_ok=True)  # corrupt checkpoint, clean it up
                except OSError:
                    pass

    def _recover_entry_checkpoints(self) -> None:
        """On restart: reconstruct positions from uncommitted entry checkpoints.

        Called by load() after restoring paper_trades.json.  Any checkpoint whose
        trade_id is NOT already in self.positions or self.closed represents a position
        that was opened but not persisted before the crash.  We reconstruct it.
        """
        existing_ids = (
            {p.trade_id for p in self.positions if p.trade_id}
            | {p.trade_id for p in self.closed if p.trade_id}
        )
        recovered = 0
        for cp in sorted(self.out_dir.glob("entry_checkpoint_*.json")):
            try:
                data = json.loads(cp.read_text())
                trade_id = data.get("trade_id", "")
                if trade_id in existing_ids:
                    cp.unlink(missing_ok=True)  # already committed, clean up
                    continue
                # Reconstruct the position from the checkpoint
                ts_str = data.get("entry_time_iso", "")
                entry_time = (
                    pd.Timestamp(ts_str, tz=IST)
                    if ts_str else pd.Timestamp.now(tz=IST)
                )
                pos = PaperPosition(
                    side             = data.get("side", "LONG"),
                    symbol           = data.get("symbol", ""),
                    contract_name    = data.get("contract", ""),
                    security_id      = str(data.get("security_id") or ""),
                    opt_segment      = data.get("opt_segment", "NSE_FNO"),
                    entry_time       = entry_time,
                    entry_px         = float(data.get("entry_px", 0)),
                    lot_size         = int(data.get("lot_size", 1)),
                    cost_rs          = float(data.get("cost_rs", 0)),
                    profit_target_rs = float(data.get("profit_target_rs", self.profit_target_rs)),
                    loss_limit_rs    = float(data.get("loss_limit_rs",    self.loss_limit_rs)),
                    profit_target_px = float(data.get("profit_target_px", 0)),
                    stop_px          = float(data.get("stop_px", 0)),
                    trade_id         = trade_id,
                    trail_step_rs    = float(data.get("trail_step_rs", self.trail_step_rs)),
                    signal_id        = data.get("signal_id", ""),
                    risk_budget_rs   = float(data.get("risk_budget_rs", 0)),
                    planned_risk_rs  = float(data.get("planned_risk_rs", 0)),
                    signal_stop_px   = float(data.get("signal_stop_px", 0)),
                    risk_cap_stop_px = float(data.get("risk_cap_stop_px", 0)),
                    n_lots           = int(data.get("n_lots", 1)),
                    is_index_trade   = bool(data.get("is_index_trade", False)),
                    entry_ask_recorded = float(data.get("entry_ask_recorded", 0)),
                    entry_fill       = float(data.get("entry_fill", 0)),
                    execution_quality = data.get("execution_quality", ExecutionQuality.LTP_ONLY),
                    rank             = float(data.get("rank", 0)),
                    quality          = data.get("quality", ""),
                    rvol             = float(data.get("rvol", 0)),
                    spread_pct       = float(data.get("spread_pct", 0)),
                )
                self.positions.append(pos)
                self.capital -= pos.cost_rs
                recovered += 1
                self.log(
                    f"  🔄 CHECKPOINT RECOVERY: restored {pos.side} {pos.symbol}"
                    f"  {pos.contract_name}"
                    f"  entry {pos.entry_px:.2f}  trade_id={trade_id[:12]}"
                )
                self._signal_registry.add_audit(
                    pos.signal_id, pos.symbol, pos.side,
                    "CHECKPOINT_RECOVERED", EntryRejectionReason.CHECKPOINT_RECOVERY,
                    trade_id=trade_id, now=pd.Timestamp.now(tz=IST),
                )
                # Mark signal consumed if it has an ID and isn't already
                if pos.signal_id and not self._signal_registry.is_consumed(pos.signal_id):
                    self._signal_registry.mark_consumed(
                        pos.signal_id, pos.symbol, pos.side,
                        trade_id, entry_time, STRATEGY_VERSION,
                    )
                # Keep checkpoint until the next write() confirms persistence
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.log(f"  ⚠️ CHECKPOINT READ ERROR: {cp.name}: {e}")

        if recovered:
            self.log(f"  🔄 CHECKPOINT RECOVERY: {recovered} position(s) recovered from crash checkpoints")
    def _open(self, sig, now: pd.Timestamp) -> None:
        opt       = sig.option
        lot       = opt["lot"]          # contract lot size
        entry_ask = opt["entry"]        # ask price from option plan

        # L-4: read per-trade thresholds from cfg (with backward-compat fallback to module constants)
        _min_rank      = getattr(self.cfg, "paper_min_rank",      MIN_RANK)
        _min_rvol      = getattr(self.cfg, "paper_min_rvol",      MIN_RVOL)
        _min_entry_px  = getattr(self.cfg, "paper_min_entry_px",  MIN_ENTRY_PX)
        _min_stop_pct  = getattr(self.cfg, "paper_min_stop_pct",  MIN_STOP_PCT)

        # 0a. Signal deduplication (FIRST gate)
        signal_id = getattr(sig, "signal_id", "") or ""
        if signal_id and self._signal_registry.is_consumed(signal_id):
            self.log(
                f"  PAPER SKIP [SIGNAL_ALREADY_TRADED]"
                f"  {sig.side} {sig.stock.symbol}  id={signal_id[:8]}"
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.SIGNAL_ALREADY_TRADED,
                is_duplicate=True, now=now,
            )
            return

        # 0a2. Buyer-trap check — also enforced defensively inside _open()
        # so it fires even when called directly (bypassing _rank_signals).
        if sig.opt_quality == OptionQuality.BUYER_TRAP:
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "BUYER_TRAP",
                f"  PAPER SKIP [BUYER_TRAP]  {sig.side} {sig.stock.symbol}"
                f"  — option below its session VWAP (institutional selling)",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.INVALID_OPTION, now=now)
            return

        # 0b. Phase 3 B1: Missing signal_id audit (never silently bypass dedup)
        if not signal_id:
            self._signal_registry.add_audit(
                "", sig.stock.symbol, sig.side,
                "WARNED", EntryRejectionReason.MISSING_SIGNAL_ID,
                is_duplicate=False, now=now,
            )
            self.log(
                f"  PAPER WARN [MISSING_SIGNAL_ID]"
                f"  {sig.side} {sig.stock.symbol}  — entry proceeds but cannot be deduped"
            )

        # 0c. Phase 3: Option quality gate (audit-visible rejection)
        # Requires ABOVE_VWAP or SHORT_COVERING_BLAST when the exchange option VWAP
        # is published (> 0).  UNKNOWN is allowed when VWAP is unavailable (early
        # session) so we never miss the opening move on a valid signal.
        if self.cfg.paper_require_opt_quality:
            _opt_vwap = getattr(sig, "option_vwap", None)
            _vwap_known = _opt_vwap is not None and float(_opt_vwap or 0) > 0
            if _vwap_known:
                _allowed = (OptionQuality.ABOVE_VWAP, OptionQuality.SHORT_COVERING_BLAST)
                if sig.opt_quality not in _allowed:
                    _sig_key = (sig.side, sig.stock.symbol)
                    self._skip_log(
                        _sig_key, "NO_OPT_QUALITY",
                        f"  PAPER SKIP [NO_OPT_QUALITY: quality={sig.opt_quality or 'UNKNOWN'}"
                        f"  option_vwap={_opt_vwap:.2f}]"
                        f"  {sig.side} {sig.stock.symbol}"
                        f"  — require ABOVE_VWAP or SC_BLAST, got {sig.opt_quality or 'UNKNOWN'}",
                        now,
                    )
                    self._signal_registry.add_audit(
                        signal_id, sig.stock.symbol, sig.side,
                        "REJECTED", EntryRejectionReason.NO_OPT_QUALITY, now=now)
                    return

        # 1. Entry fill with configurable slippage
        # Bidirectional LTP adjustment: use the live option_ltp as a more current price
        # estimate when the recorded ask (opt["entry"]) is stale.
        # • If LTP moved UP > 2%: fill at estimated current ask (conservative for buyer).
        # • If LTP moved DOWN > 2%: also update fill downward so entry matches the market.
        #   Without this, a signal that peaked and fell back would enter at a phantom high
        #   price and immediately stop out on the first LTP check (COROMANDEL bug, Dec 7).
        # Bounds: cap update at ±20% of recorded ask to prevent bad-data fills.
        live_ltp = getattr(sig, "option_ltp", None)
        half_spread_rs = (opt.get("spread_pct", 0) or 0) / 200.0 * (live_ltp or entry_ask)
        if (live_ltp is not None and live_ltp > MIN_ENTRY_PX):
            live_ask_est = round(live_ltp + half_spread_rs, 2)
            if live_ltp > entry_ask * 1.02 and live_ask_est <= entry_ask * 1.20:
                # LTP moved up: fill at higher current ask (upward adjust, as before)
                entry_ask = live_ask_est
            elif live_ltp < entry_ask * 0.98 and live_ask_est >= entry_ask * 0.80:
                # LTP moved down: fill at lower current ask (bidirectional fix)
                entry_ask = live_ask_est
        slippage_rs_pu = entry_ask * self.cfg.paper_entry_slippage_pct / 100.0
        entry_fill = round(entry_ask + slippage_rs_pu, 2)

        # 2. Quote freshness — PHASE 1 FIX (DEFECT-1):
        # A stale option quote must NEVER be used as an executable fill price.
        # Previously LIVE_BOOK_STALE was logged but entry was NOT blocked.
        # Now: quote_age_s > paper_max_quote_age_s → hard rejection with STALE_QUOTE reason.
        # Additionally, opt["entry"] (the ask price from attach_options()) may also be stale
        # if the signal was confirmed long before _open() runs. We log that age separately.
        sid         = str(opt.get("security_id") or "")
        quote_age_s = self._get_quote_age_s(sid, now) if sid else float("inf")
        spread_pct  = opt.get("spread_pct", 0) or 0

        # Compute option plan ask age (time since attach_options() set opt["entry"]).
        # opt.get("plan_time") is an ISO timestamp set when attach_options() builds the plan.
        # If not present (older code paths), we cannot determine ask age.
        opt_ask_age_s = float("inf")
        plan_time_str = opt.get("plan_time")
        if plan_time_str:
            try:
                # M-1 fix: handle both IST-aware ISO and UTC naive formats gracefully.
                # pd.Timestamp(tz_aware_str, tz=X) raises TypeError — use tz_convert instead.
                plan_ts = pd.Timestamp(plan_time_str)
                if plan_ts.tzinfo is None:
                    plan_ts = plan_ts.tz_localize(IST)   # legacy UTC naive → treat as IST (conservative)
                else:
                    plan_ts = plan_ts.tz_convert(IST)
                _now_aware = now if now.tzinfo is not None else pd.Timestamp(now, tz=IST)
                opt_ask_age_s = (_now_aware - plan_ts).total_seconds()
            except (ValueError, TypeError):
                pass

        ltp_state = self._option_ltp_freshness_state(sid, now) if sid else QuoteFreshnessState.NEVER_RECEIVED
        if ltp_state == QuoteFreshnessState.FRESH:
            eq = ExecutionQuality.LIVE_BOOK_VALID
        elif ltp_state == QuoteFreshnessState.NEVER_RECEIVED:
            # No LTP timestamp for this option — use ask from option plan as LTP_ONLY
            eq = ExecutionQuality.LTP_ONLY
        else:
            # Quote is known to be stale — REJECT the entry (Phase 1 fix)
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "STALE_QUOTE",
                f"  PAPER SKIP [STALE_QUOTE: {quote_age_s:.0f}s"
                f" > {self.cfg.paper_max_quote_age_s:.0f}s]"
                f"  {sig.side} {sig.stock.symbol}"
                f"  — refusing entry with stale option LTP",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.STALE_QUOTE, now=now)
            return

        # Warn (but allow) when the option plan ask itself is stale.
        # This handles the case where opt["entry"] was set at attach_options() time
        # and many minutes have passed. The entry fill = opt["entry"] may be stale
        # even when the LTP timestamp is fresh (they are from different sources).
        # NOTE: The opt["entry"] refresh from live option_ltp IS implemented above
        # (Phase 2 fix — lines ~1505–1520): when live_ltp > opt["entry"] × 1.02, the
        # entry fill uses a current price estimate. This warning covers the complementary
        # case: when the plan_time-based ask is stale but live_ltp has NOT moved above it.
        if opt_ask_age_s < float("inf") and opt_ask_age_s > self.cfg.paper_max_quote_age_s:
            self.log(
                f"  PAPER WARN [STALE_OPT_PLAN_ASK: {opt_ask_age_s:.0f}s]"
                f"  {sig.side} {sig.stock.symbol}"
                f"  — opt['entry']={entry_ask:.2f} from {opt_ask_age_s:.0f}s ago;"
                f"  current option_ltp={sig.option_ltp if sig.option_ltp else 'unknown'}"
                f"  (entry will use plan ask — may differ from current market)"
            )

        # 3. Index position sizing (Rs 20,000 premium budget)
        is_index          = getattr(sig.stock, "is_index", False)
        index_budget_rs   = self.cfg.index_position_budget_rs
        max_loss_per_trade = self.cfg.paper_max_loss_per_trade_rs

        if is_index and index_budget_rs > 0:
            premium_per_lot = entry_ask * lot
            if premium_per_lot <= 0:
                return
            # RC-4 FIX: Size by BOTH capital budget AND risk budget; take the minimum.
            # Previously: n_lots was sized by capital only, then gross-risk gate rejected
            # multi-lot positions where total_risk exceeded ₹1,000.
            # Now: pre-size n_lots so that total planned_risk (n_lots × natural_risk_per_lot)
            # fits within the per-trade loss limit, eliminating gratuitous rejections.
            n_lots_by_capital = int(index_budget_rs // premium_per_lot)
            # Compute natural risk per lot to cap lot count by risk budget
            sig_stop_for_sizing = opt.get("stop", entry_fill * 0.85)
            risk_per_lot = max(0.0, (entry_fill - sig_stop_for_sizing) * lot)
            if risk_per_lot > 0:
                n_lots_by_risk = int(max_loss_per_trade // risk_per_lot)
            else:
                n_lots_by_risk = n_lots_by_capital  # no stop data → use capital sizing
            n_lots = min(n_lots_by_capital, n_lots_by_risk)
            if n_lots == 0:
                self.log(
                    f"  PAPER SKIP [ZERO_LOTS_AFFORDABLE:"
                    f" cost/lot Rs {premium_per_lot:,.0f} > budget Rs {index_budget_rs:,.0f}"
                    f" or risk/lot Rs {risk_per_lot:,.0f} > budget Rs {max_loss_per_trade:,.0f}]"
                    f"  {sig.side} {sig.stock.symbol}"
                )
                self._signal_registry.add_audit(
                    signal_id, sig.stock.symbol, sig.side,
                    "REJECTED", EntryRejectionReason.ZERO_LOTS_AFFORDABLE, now=now)
                return
            total_qty = n_lots * lot
        else:
            n_lots    = 1
            total_qty = lot   # stock: always 1 contract lot

        total_cost = entry_fill * total_qty

        # 4. Capital check
        if total_cost > self.capital:
            if is_index and n_lots > 1:
                n_lots = max(0, int(self.capital // (entry_fill * lot)))
                if n_lots == 0:
                    self.log(f"  PAPER SKIP [INSUFFICIENT_CAPITAL]  {sig.side} {sig.stock.symbol}")
                    self._signal_registry.add_audit(
                        signal_id, sig.stock.symbol, sig.side,
                        "REJECTED", EntryRejectionReason.INSUFFICIENT_CAPITAL, now=now)
                    return
                total_qty  = n_lots * lot
                total_cost = entry_fill * total_qty
            else:
                self.log(f"  PAPER SKIP [INSUFFICIENT_CAPITAL]  {sig.side} {sig.stock.symbol}")
                self._signal_registry.add_audit(
                    signal_id, sig.stock.symbol, sig.side,
                    "REJECTED", EntryRejectionReason.INSUFFICIENT_CAPITAL, now=now)
                return

        # 5. Risk-budget-aware stop calculation
        # RC-4 FIX: Use the signal's natural stop (from option plan) as the final stop.
        # Do NOT impose risk_cap_stop as an override — that would artificially tighten
        # the stop just to fit the ₹1,000 gross limit, which the requirement forbids.
        # ("Do not tighten stops artificially merely to make otherwise unsuitable
        #  contracts fit the risk limit.")
        # Only pct_floor_stop is applied as a LOWER BOUND: a stop below 65% of entry
        # is unrealistically wide and indicates bad data, not genuine signal design.
        # If the natural stop gives gross risk > ₹1,000, the gross-risk gate below
        # correctly REJECTS the trade rather than force-fitting it with a tighter stop.
        # risk_cap_stop is still computed and stored for journal auditability, but it
        # NO LONGER overrides the signal's natural stop.
        sig_stop_px    = opt.get("stop", entry_fill * 0.85)
        pct_floor_stop = max(entry_fill * (1 - self.cfg.opt_max_loss_pct / 100), 0.05)
        risk_cap_stop  = max(entry_fill - max_loss_per_trade / total_qty, pct_floor_stop)
        # Final stop = signal's natural stop, bounded below by pct_floor_stop only.
        final_stop     = round(max(sig_stop_px, pct_floor_stop), 2)
        final_stop     = max(final_stop, 0.05)

        stop_dist     = entry_fill - final_stop
        stop_dist_pct = stop_dist / entry_fill * 100 if entry_fill > 0 else 0.0
        planned_risk  = round(stop_dist * total_qty, 2)
        spread_rs     = (spread_pct / 100.0) * entry_fill

        # 6. Viability checks
        if entry_fill < _min_entry_px:
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.INVALID_OPTION, now=now)
            return

        # LTP-below-stop abort
        if (live_ltp is not None and live_ltp > 0 and live_ltp <= final_stop):
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "LTP_BELOW_STOP",
                f"  PAPER SKIP [LTP_BELOW_STOP: ltp={live_ltp:.2f} <= stop={final_stop:.2f}]"
                f"  {sig.side} {sig.stock.symbol}"
                f"  — LTP already at/below stop; skipping to avoid instant stop-out",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.STOP_TOO_TIGHT, now=now)
            return

        if stop_dist <= 0 or stop_dist_pct < _min_stop_pct:
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "STOP_TOO_TIGHT",
                f"  PAPER SKIP [STOP_TOO_TIGHT: {stop_dist_pct:.2f}%"
                f" < {_min_stop_pct}%]  {sig.side} {sig.stock.symbol}",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.STOP_TOO_TIGHT, now=now)
            return

        if spread_rs > 0 and stop_dist < spread_rs:
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "STOP_INSIDE_SPREAD",
                f"  PAPER SKIP [STOP_TOO_TIGHT: stop inside spread"
                f" dist={stop_dist:.2f} spread={spread_rs:.2f}]  {sig.side} {sig.stock.symbol}",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.STOP_TOO_TIGHT, now=now)
            return

        if planned_risk > max_loss_per_trade + 1.0:  # 1 Rs float guard
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "RISK_BUDGET_EXCEEDED",
                f"  PAPER SKIP [RISK_BUDGET_EXCEEDED:"
                f" Rs {planned_risk:.0f} > Rs {max_loss_per_trade:.0f}]"
                f"  {sig.side} {sig.stock.symbol}",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.RISK_BUDGET_EXCEEDED, now=now)
            return

        # 6b. Phase 3 fix: NET risk gate (gross risk + estimated transaction costs).
        # paper_max_net_risk_per_trade_rs = 0 means disabled (backward compat default).
        # When enabled (e.g. 1_060.0), enforces that the total worst-case exit cost
        # including brokerage + STT + exchange + GST + stamp duty does not exceed the
        # configured net limit.  Uses a worst-case exit at the stop price for cost estimation.
        estimated_entry_costs = self._calc_costs_rs(
            entry_fill, final_stop, total_qty,
            opt.get("segment", "NSE_FNO")
        )
        planned_net_risk_rs = round(planned_risk + estimated_entry_costs, 2)
        net_risk_limit = self.cfg.paper_max_net_risk_per_trade_rs
        if net_risk_limit > 0 and planned_net_risk_rs > net_risk_limit + 1.0:
            _sig_key = (sig.side, sig.stock.symbol)
            self._skip_log(
                _sig_key, "NET_RISK_BUDGET_EXCEEDED",
                f"  PAPER SKIP [NET_RISK_BUDGET_EXCEEDED:"
                f" gross Rs {planned_risk:.0f} + costs Rs {estimated_entry_costs:.0f}"
                f" = net Rs {planned_net_risk_rs:.0f} > limit Rs {net_risk_limit:.0f}]"
                f"  {sig.side} {sig.stock.symbol}",
                now,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "REJECTED", EntryRejectionReason.NET_RISK_BUDGET_EXCEEDED, now=now)
            return

        # 7. Aggregate risk check
        if self.cfg.paper_max_aggregate_risk_rs > 0:
            if self._aggregate_open_risk_rs + planned_risk > self.cfg.paper_max_aggregate_risk_rs:
                _sig_key = (sig.side, sig.stock.symbol)
                self._skip_log(
                    _sig_key, "AGGREGATE_RISK_CAP",
                    f"  PAPER SKIP [AGGREGATE_RISK_CAP]  {sig.side} {sig.stock.symbol}",
                    now,
                )
                self._signal_registry.add_audit(
                    signal_id, sig.stock.symbol, sig.side,
                    "REJECTED", EntryRejectionReason.AGGREGATE_RISK_CAP, now=now)
                return

        # 7b. Order flow final confirmation gate ─────────────────────────────────
        # The order flow state is attached to the LiveSignal by LiveEngine._update_active().
        # It reflects the CURRENT bid/ask imbalance, volume delta, and OI alignment for
        # the UNDERLYING FUTURE (not the option) over the last of_window_s seconds.
        # Only REJECT blocks entry; NEUTRAL and CONFIRM both allow it.
        if getattr(self.cfg, "of_enabled", True):
            _of_state = getattr(sig, "order_flow", None)
            if _of_state is not None:
                from .orderflow import OrderFlowVerdict
                _sig_key = (sig.side, sig.stock.symbol)
                if _of_state.verdict == OrderFlowVerdict.REJECT:
                    self._skip_log(
                        _sig_key, "ORDER_FLOW_REJECT",
                        f"  PAPER SKIP [ORDER_FLOW_REJECT]  {sig.side} {sig.stock.symbol}"
                        f"  {_of_state.detail}",
                        now,
                    )
                    self._signal_registry.add_audit(
                        signal_id, sig.stock.symbol, sig.side,
                        "REJECTED", EntryRejectionReason.ORDER_FLOW_REJECT, now=now)
                    return
                # Clear skip cache on CONFIRM so the confirmation gets logged clearly
                if _of_state.verdict == OrderFlowVerdict.CONFIRM:
                    self._clear_skip_cache(_sig_key)
                    self.log(
                        f"  ✅ ORDER FLOW CONFIRMS {sig.side} {sig.stock.symbol}"
                        f"  score {_of_state.score:+.2f}"
                        f"  book={_of_state.book_score:+.2f}"
                        f"  Δvol={_of_state.delta_score:+.2f}"
                        f"  OI={_of_state.oi_score:+.2f}"
                        f"  ({_of_state.n_samples} polls over {_of_state.window_s:.0f}s)"
                    )

        # 8. Create unique trade ID
        trade_id = (
            f"{now.strftime('%Y%m%d')}_{sig.stock.symbol}_{sig.side[0]}_"
            f"{now.strftime('%H%M%S')}_{str(_uuid.uuid4())[:8]}"
        )

        # 9a. Create position object FIRST (before consuming signal for crash safety).
        #     This ensures that if we crash between position creation and signal
        #     consumption, the position can be recovered from the checkpoint.

        # ── Determine profit target ───────────────────────────────────────────────
        # Phase 6 fix: use the signal's delta-projected T1 from the option plan
        # as the paper profit target, so paper P&L aligns with signal intent.
        # Fallback: fixed Rs target (entry + profit_target_rs/qty) when:
        #   • paper_use_signal_t1_target is False (legacy mode)
        #   • opt["t1"] is missing, ≤ entry_fill (not a valid target)
        #   • opt["t1"] > entry_fill × 5.0 (unrealistic — data error)
        #   • (opt["t1"] - entry_fill) / entry_fill < 1.5% (too small to be meaningful)
        opt_t1 = opt.get("t1", 0.0) or 0.0
        _use_t1 = (
            self.cfg.paper_use_signal_t1_target
            and opt_t1 > entry_fill
            and opt_t1 <= entry_fill * 5.0
            and (opt_t1 - entry_fill) / entry_fill >= 0.015
        )
        if _use_t1:
            # Signal T1: paper target aligns with what the option plan projected.
            # profit_target_rs is derived from the T1 distance (not a fixed Rs amount).
            actual_target_px = round(opt_t1, 2)
            actual_profit_target_rs = round((opt_t1 - entry_fill) * total_qty, 2)
            target_method = "SIGNAL_T1"
        else:
            # Legacy Rs target: fixed profit_target_rs / qty independent of signal.
            actual_target_px = round(entry_fill + self.profit_target_rs / total_qty, 2)
            actual_profit_target_rs = self.profit_target_rs
            target_method = "FIXED_RS"

        pos = PaperPosition(
            side             = sig.side,
            symbol           = sig.stock.symbol,
            contract_name    = opt["name"],
            security_id      = sid,
            opt_segment      = opt.get("segment", "NSE_FNO"),
            entry_time       = now,
            entry_px         = entry_fill,
            lot_size         = total_qty,
            cost_rs          = total_cost,
            profit_target_rs = actual_profit_target_rs,
            loss_limit_rs    = self.loss_limit_rs,
            profit_target_px = actual_target_px,
            stop_px          = final_stop,
            trade_id         = trade_id,
            trail_step_rs    = self.trail_step_rs,
            signal_id        = signal_id,
            risk_budget_rs   = max_loss_per_trade,
            planned_risk_rs  = planned_risk,
            planned_net_risk_rs       = planned_net_risk_rs,
            estimated_entry_costs_rs  = round(estimated_entry_costs, 2),
            signal_stop_px   = round(sig_stop_px, 2),
            risk_cap_stop_px = round(risk_cap_stop, 2),
            n_lots           = n_lots,
            is_index_trade   = is_index,
            index_budget_rs  = index_budget_rs if is_index else 0.0,
            entry_ask_recorded   = entry_ask,
            entry_fill           = entry_fill,
            execution_quality    = str(eq),
            quote_age_s_at_entry = round(
                quote_age_s if quote_age_s != float("inf") else -1.0, 1),
            rank       = sig.rank,
            quality    = str(sig.opt_quality),
            rvol       = round(sig.ev.rvol, 2),
            spread_pct = round(spread_pct, 2),
            # Order flow snapshot — record the state that cleared this entry
            of_verdict = getattr(getattr(sig, "order_flow", None), "verdict", "UNKNOWN"),
            of_score   = round(getattr(getattr(sig, "order_flow", None), "score", 0.0), 3),
        )

        # 9b. Write entry checkpoint (crash-safe: if we crash after this but before
        #     paper_trades.json is written, the checkpoint enables recovery on restart).
        self._write_entry_checkpoint(trade_id, signal_id, pos, now)

        # 9c. Mark signal consumed AFTER the checkpoint is on disk.
        #     If we crash between 9b and 9c: checkpoint exists, signal NOT consumed →
        #     on restart, checkpoint is recovered and signal can be safely consumed then.
        #     If we crash after 9c but before paper.write(): position in memory, signal
        #     consumed, paper_trades.json not yet updated → on restart, checkpoint +
        #     consumed registry allows full recovery.
        if signal_id:
            self._signal_registry.mark_consumed(
                signal_id, sig.stock.symbol, sig.side,
                trade_id, now, STRATEGY_VERSION,
            )
            self._signal_registry.add_audit(
                signal_id, sig.stock.symbol, sig.side,
                "OPENED", EntryRejectionReason.SIGNAL_CONSUMED,
                trade_id=trade_id, now=now,
            )

        # 9d. Add to positions and deduct capital (in-memory commit).
        self.capital -= total_cost
        self.positions.append(pos)

        # ── Live trading callback (Phase 2) ────────────────────────────────────────
        # Fire on_trade_opened_callback so LiveTrader can mirror this paper trade.
        # Non-blocking: callback failures must never disrupt paper trading.
        if self.on_trade_opened_callback is not None:
            try:
                self.on_trade_opened_callback(pos, now)
            except Exception as _cb_err:
                self.log(f"  ! live callback on_trade_opened error: {_cb_err}")

        # 9e. Phase 5: write OPENED event to audit trail (non-blocking).
        # Uses the reporter module's idempotent JSONL append.
        try:
            from .reporter import write_paper_trade_event, write_entry_decision
            write_paper_trade_event(
                trade_id=trade_id,
                signal_id=signal_id or "",
                symbol=sig.stock.symbol,
                contract=opt["name"],
                side=sig.side,
                event_type="OPENED",
                entry_time=now.isoformat(),
                entry_fill=entry_fill,
                entry_quantity=total_qty,
                n_lots=n_lots,
                stop_px=final_stop,
                planned_risk_rs=planned_risk,
                strategy_version=STRATEGY_VERSION,
            )
            write_entry_decision(
                trade_id=trade_id,
                signal_id=signal_id or "",
                symbol=sig.stock.symbol,
                side=sig.side,
                decision="OPENED",
                entry_ask=entry_ask,
                entry_fill=entry_fill,
                entry_quantity=total_qty,
                n_lots=n_lots,
                planned_risk_rs=planned_risk,
                estimated_costs_rs=estimated_entry_costs,
                planned_net_risk_rs=planned_net_risk_rs,
                stop_px=final_stop,
                strategy_version=STRATEGY_VERSION,
            )
        except Exception:
            pass  # reporter failure must never block trading

        # 10. Log the opened position
        pref = {
            OptionQuality.SHORT_COVERING_BLAST: "SC BLAST",
            OptionQuality.ABOVE_VWAP:           "ABOVE VWAP",
        }.get(sig.opt_quality, str(sig.opt_quality) or "UNKNOWN")
        index_note = (
            f"  [{n_lots} lots x {lot} = {total_qty} units"
            f"  budget Rs {index_budget_rs:,.0f}"
            f"  deployed Rs {total_cost:,.0f}]"
        ) if is_index else ""
        slip_note = (
            f"  ask {entry_ask:.2f} -> fill {entry_fill:.2f}"
            if entry_fill != entry_ask else ""
        )
        self.log(
            f"  PAPER OPEN  {sig.side} {sig.stock.symbol}  {opt['name']}"
            f"  entry {entry_fill:.2f}{slip_note}"
            f"  SL {final_stop:.2f}"
            f" (-Rs {planned_risk:,.0f} / budget Rs {max_loss_per_trade:,.0f}  stop {stop_dist_pct:.1f}%)"
            f"  TGT {pos.profit_target_px:.2f} [{target_method}]"
            f"{index_note}"
            f"  lot {total_qty}  cost Rs {total_cost:,.0f}"
            f"  rank {sig.rank:.1f}  {pref}  [{eq}]"
            f"  |  capital Rs {self.capital:,.0f}"
            + (f"  sig={signal_id[:8]}" if signal_id else "")
        )

    # ── session end ───────────────────────────────────────────────────────────────
    def close_all(
        self,
        now: pd.Timestamp,
        active: dict,
        recent: list,
        reason: PaperOutcome = PaperOutcome.MARKET_CLOSE,
    ) -> None:
        self._refresh_ltp_cache(active, recent, now)
        exit_slippage_factor = 1.0 - self.cfg.paper_exit_slippage_pct / 100.0
        for pos in list(self.positions):
            if not pos.is_open:
                continue
            ltp = self._get_option_ltp(pos, active, recent)
            # RC-5 FIX: when LTP is unavailable at session end, record an explicit
            # unresolved state rather than fabricating a zero-P&L exit at entry_px.
            # An open position with stale data remains open in terms of risk;
            # do NOT substitute entry_px as though no trade occurred.
            if ltp is None or ltp <= 0:
                pos.execution_quality = ExecutionQuality.NO_EXECUTABLE_QUOTE
                self.log(
                    f"  ⚠️ NO_EXECUTABLE_QUOTE (session end): {pos.symbol} {pos.contract_name}"
                    f" — no valid LTP at close cutoff; recording UNRESOLVED exit"
                    f" (entry {pos.entry_px:.2f}, trade_id={pos.trade_id or 'UNKNOWN'})"
                )
                try:
                    from .reporter import write_risk_event
                    write_risk_event(
                        event_type="POSITION_OPEN_NO_LTP",
                        description=(
                            f"No executable option LTP at session end for"
                            f" {pos.symbol} {pos.contract_name} (trade_id={pos.trade_id})"
                            f" — position left UNRESOLVED, requires manual reconciliation"
                        ),
                        symbol=pos.symbol,
                        trade_id=pos.trade_id or "",
                        strategy_version=STRATEGY_VERSION,
                    )
                except Exception:
                    pass
                # Leave position open with unresolved exit marker; do NOT close with fake price.
                # The position will be recovered on next restart and needs manual reconciliation.
                pos.execution_quality = ExecutionQuality.NO_EXECUTABLE_QUOTE
                # Still remove from active positions list to avoid re-monitoring after session end,
                # but do NOT call pos.close() — no fabricated P&L.
                self.positions.remove(pos)
                self.closed.append(pos)   # moves to closed list but stays in unresolved state
                continue
            # RC-5 FIX: for trailing positions at session end, exit at the CURRENT
            # LTP with slippage — do NOT use max(ltp, trail_stop_px).
            # Using max() would fabricate profit above actual market price.
            # The gap-down risk at session end is real and must be recorded honestly.
            # Apply bid-side exit slippage
            exit_px = round(ltp * exit_slippage_factor, 2)
            pos.exit_fill = exit_px
            costs = self._calc_costs_rs(pos.entry_px, exit_px, pos.lot_size, pos.opt_segment)
            pos.close(exit_px, now, reason, trade_costs_rs=costs)
            self.capital      += pos.cost_rs + pos.pnl_rs
            self.total_pnl_rs += pos.pnl_rs
            self.total_costs_rs += costs
            self.closed.append(pos)
            # Phase 5: write CLOSED event to audit trail
            self._write_closed_event(pos, now)

            # -- Live trading callback (Phase 2) ---------------------------------
            if self.on_trade_closed_callback is not None:
                try:
                    self.on_trade_closed_callback(pos, now)
                except Exception as _cb_err:
                    self.log(f"  ! live on_trade_closed error: {_cb_err}")

            trail_note = (
                f"  [trailed {pos.trail_count}× locked Rs {pos.locked_pnl_rs:,.0f}]"
                if pos.trail_count > 0 or pos.is_trailing else ""
            )
            self.log(
                f"  📋 PAPER {reason} ⏰"
                f"  {pos.side} {pos.symbol}  {pos.contract_name}"
                f"  entry {pos.entry_px:.2f} → {exit_px:.2f}"
                f"  P&L Rs {pos.pnl_rs:+,.0f}"
                f"{trail_note}"
            )
        self.positions.clear()
        # M-2 fix: write state immediately after all closes so there is no crash window
        # between close_all() and the caller's paper.write() call.
        try:
            self.write(now, active, recent)
        except Exception as _we:
            self.log(f"  ! close_all write error (state may be stale): {_we}")

    # ── dashboard output ──────────────────────────────────────────────────────────
    def summary(self, now: pd.Timestamp, active: dict, recent: list) -> dict:
        open_list = []
        total_unr = 0.0
        for pos in self.positions:
            if not pos.is_open:
                continue
            ltp  = self._get_option_ltp(pos, active, recent)
            upnl = pos.unrealised_pnl(ltp) if ltp else 0.0
            total_unr += upnl
            # Include ALL fields required for restart recovery in addition to display fields
            item: dict = {
                # display fields
                "side"               : pos.side,
                "symbol"             : pos.symbol,
                "contract"           : pos.contract_name,
                "entry_px"           : round(pos.entry_px, 2),
                "entry_ask_recorded" : round(pos.entry_ask_recorded, 2) if pos.entry_ask_recorded > 0 else None,
                "entry_fill"         : round(pos.entry_fill, 2) if pos.entry_fill > 0 else round(pos.entry_px, 2),
                "ltp"                : round(ltp, 2) if ltp else None,
                "lot"                : pos.lot_size,
                "n_lots"             : pos.n_lots,
                "cost_rs"            : int(pos.cost_rs),
                "unrealised_pnl_rs"  : int(upnl),
                "profit_target_px"   : pos.profit_target_px,
                "stop_px"            : pos.stop_px,
                "max_risk_rs"        : round(max(0.0, (pos.entry_px - pos.stop_px) * pos.lot_size)),
                "phase"              : pos.phase,
                "rank"               : round(pos.rank, 1),
                "quality"            : pos.quality,
                "execution_quality"  : pos.execution_quality,
                "quote_age_s"        : self._get_quote_age_s(pos.security_id, now) if pos.security_id else -1,
                "entry_time"         : pos.entry_time.strftime("%H:%M:%S"),
                # recovery fields — needed by load()
                "entry_time_iso"   : pos.entry_time.isoformat(),
                "security_id"      : pos.security_id,
                "opt_segment"      : pos.opt_segment,
                "profit_target_rs" : pos.profit_target_rs,
                "loss_limit_rs"    : pos.loss_limit_rs,
                "trail_step_rs"    : pos.trail_step_rs,
                "trail_stop_px"    : pos.trail_stop_px,
                "trail_target_px"  : pos.trail_target_px,
                "locked_pnl_rs"    : pos.locked_pnl_rs,
                "trail_count"      : pos.trail_count,
                "rvol"             : round(pos.rvol, 2),
                "spread_pct"       : round(pos.spread_pct, 2),
                # H-2 fix: previously-missing fields needed for full restart recovery
                "signal_id"               : pos.signal_id or "",
                "trade_id"                : pos.trade_id or "",
                "entry_fill"              : round(pos.entry_fill, 2) if pos.entry_fill > 0 else round(pos.entry_px, 2),
                "entry_ask_recorded"      : round(pos.entry_ask_recorded, 2) if pos.entry_ask_recorded > 0 else None,
                "is_index_trade"          : pos.is_index_trade,
                "index_budget_rs"         : pos.index_budget_rs,
                "planned_risk_rs"         : round(pos.planned_risk_rs, 2),
                "planned_net_risk_rs"     : round(pos.planned_net_risk_rs, 2),
                "risk_budget_rs"          : round(pos.risk_budget_rs, 2),
                "signal_stop_px"          : round(pos.signal_stop_px, 2),
                "risk_cap_stop_px"        : round(pos.risk_cap_stop_px, 2),
                "estimated_entry_costs_rs": round(pos.estimated_entry_costs_rs, 2),
                "of_verdict"              : str(pos.of_verdict),
                "of_score"                : round(pos.of_score, 3),
            }
            if pos.is_trailing:
                item["locked_profit_note"] = f"Rs {int(pos.locked_pnl_rs):,} locked"
            open_list.append(item)

        closed_list = []
        for pos in reversed(self.closed):
            closed_list.append({
                "side"           : pos.side,
                "symbol"         : pos.symbol,
                "contract"       : pos.contract_name,
                "status"         : pos.status,
                "entry_px"       : round(pos.entry_px, 2),
                "exit_px"        : round(pos.exit_px, 2) if pos.exit_px is not None else None,
                "gross_pnl_rs"   : int(pos.pnl_rs),
                "trade_costs_rs" : round(pos.trade_costs_rs, 2),
                "net_pnl_rs"     : int(pos.net_pnl_rs),
                "pnl_rs"         : int(pos.pnl_rs),   # backward compat alias
                "trail_count"    : pos.trail_count,
                "locked_pnl_rs"  : int(pos.locked_pnl_rs),
                "entry_time"     : pos.entry_time.strftime("%H:%M:%S"),
                "exit_time"      : pos.exit_time.strftime("%H:%M:%S") if pos.exit_time else None,
            })

        # ── performance metrics ──────────────────────────────────────────────────
        _deployed = int(sum(p.cost_rs for p in self.positions if p.is_open))
        _equity   = int(self.capital + _deployed)   # starting_cap + realised_pnl = true equity

        net_pnls = [p.net_pnl_rs for p in self.closed]
        win_vals  = [v for v in net_pnls if v > 0]
        loss_vals = [v for v in net_pnls if v <= 0]
        profit_factor = (sum(win_vals) / -sum(loss_vals)) if loss_vals and sum(loss_vals) < 0 else None

        # Maximum drawdown from closed trades (peak-to-trough on running net P&L)
        running = 0.0
        peak    = 0.0
        max_dd  = 0.0
        for p in sorted(self.closed, key=lambda x: x.exit_time or x.entry_time):
            running += p.net_pnl_rs
            peak = max(peak, running)
            max_dd = max(max_dd, peak - running)

        daily_loss = self._daily_loss_rs

        return {
            "asof"               : now.strftime("%Y-%m-%d %H:%M:%S"),
            "session_date"       : self._session_date,              # Phase 3: session-date guard
            "strategy_version"   : STRATEGY_VERSION,
            "git_sha"            : _git_sha(),
            "starting_capital"   : int(self.starting_capital),
            "total_equity_rs"    : _equity,            # capital + deployed = true current equity
            "current_capital"    : _equity,            # kept for backward compat; now = total equity
            "deployed_capital"   : _deployed,
            "available_capital"  : int(self.capital),  # capital after open-position cost
            "total_pnl_rs"       : int(self.total_pnl_rs),         # gross realised
            "total_costs_rs"     : round(self.total_costs_rs, 2),
            "net_realised_pnl_rs": int(self.total_pnl_rs - self.total_costs_rs),
            # backward-compat alias
            "net_pnl_rs"         : int(self.total_pnl_rs - self.total_costs_rs + total_unr),
            "unrealised_pnl_rs"  : int(total_unr),
            "total_trades"       : len(self.closed),
            "wins"               : len(win_vals),
            "losses"             : len(loss_vals),
            "win_rate_pct"       : round(100 * len(win_vals) / len(self.closed)) if self.closed else 0,
            "avg_win_rs"         : round(sum(win_vals)  / len(win_vals))  if win_vals  else 0,
            "avg_loss_rs"        : round(sum(loss_vals) / len(loss_vals)) if loss_vals else 0,
            "profit_factor"      : round(profit_factor, 2) if profit_factor is not None else None,
            "max_drawdown_rs"    : round(max_dd),
            "daily_loss_rs"      : round(daily_loss),
            "daily_loss_limit_rs": round(self._max_daily_loss_rs),
            "daily_limit_active" : self._daily_limit_breached,
            "pending_signals"    : len(self._pending),
            "open_positions"     : open_list,
            "closed_positions"   : closed_list,
            # Phase G: dashboard health — reconciliation status from last reconcile() call
            "reconciliation_status": self._last_recon,
            "settings": {
                "profit_target_rs"       : self.profit_target_rs,
                "loss_limit_rs"          : self.loss_limit_rs,
                "trail_step_rs"          : self.trail_step_rs,
                "max_positions"          : self.max_positions,
                "min_rank"               : MIN_RANK,
                "min_rvol"               : MIN_RVOL,
                "min_entry_px"           : MIN_ENTRY_PX,
                "min_stop_pct"           : MIN_STOP_PCT,
                "max_daily_loss_pct"     : self.cfg.paper_max_daily_loss_pct,
                "stop_model"             : "SIGNAL_DELTA_ADJUSTED",
                "daily_loss_limit_rs"    : round(self._max_daily_loss_rs),
                "entry_slippage_pct"     : self.cfg.paper_entry_slippage_pct,
                "exit_slippage_pct"      : self.cfg.paper_exit_slippage_pct,
                "max_quote_age_s"        : self.cfg.paper_max_quote_age_s,
                "max_aggregate_risk_rs"  : self.cfg.paper_max_aggregate_risk_rs,
                "max_loss_per_trade_rs"  : self.cfg.paper_max_loss_per_trade_rs,
                "max_net_risk_per_trade_rs": self.cfg.paper_max_net_risk_per_trade_rs,
                "require_opt_quality"    : self.cfg.paper_require_opt_quality,
                "max_daily_loss_rs"      : self._max_daily_loss_rs,
                "index_position_budget_rs": self.cfg.index_position_budget_rs,
            },
            # Signal deduplication stats (Phase 2)
            "signal_dedup"       : self._signal_registry.stats(),
            "daily_net_pnl_rs"   : round(self._daily_net_pnl_rs, 2),
            # H-1 fix: persist stop-cooldown state so restarts don't re-enter stopped signals
            "stop_cooldowns"     : {
                f"{k[0]}:{k[1]}": v.isoformat()
                for k, v in self._stop_cooldown_until.items()
            },
        }

    def write(self, now: pd.Timestamp, active: dict, recent: list) -> None:
        self.out_dir.mkdir(exist_ok=True)
        state = self.summary(now, active, recent)
        # Add fields needed for restart recovery that aren't in summary
        state["total_costs_rs"] = round(self.total_costs_rs, 2)
        tmp   = self.out_dir / "paper_trades.json.tmp"
        tmp.write_text(json.dumps(state, indent=2, default=str))
        tmp.replace(self.out_dir / "paper_trades.json")
        # Phase 3 B1: clean up committed entry checkpoints
        self._cleanup_entry_checkpoints()

        if not self.closed:
            return

        path      = self.out_dir / "paper_journal.csv"
        today_str = now.strftime("%Y-%m-%d")

        prior: list[dict] = []
        if path.exists():
            with path.open() as f:
                prior = list(csv.DictReader(f))
        prior_other = [r for r in prior if r.get("date") != today_str]

        # M-3 fix: use net P&L (after costs) for running totals — consistent with dashboard figures
        running_pnl = sum(
            float(r.get("net_pnl_rs") or r.get("pnl_rs") or 0)
            for r in prior_other
        )
        rows: list[dict] = []
        for pos in sorted(self.closed, key=lambda p: p.entry_time):
            running_pnl += pos.net_pnl_rs   # net, not gross
            rows.append({
                "trade_id"            : pos.trade_id or f"legacy_{pos.entry_time.strftime('%H%M%S')}_{pos.symbol}",
                "date"                : today_str,
                "strategy_version"    : STRATEGY_VERSION,
                "entry_time"          : pos.entry_time.strftime("%H:%M:%S"),
                "exit_time"           : pos.exit_time.strftime("%H:%M:%S") if pos.exit_time else "",
                "side"                : pos.side,
                "symbol"              : pos.symbol,
                "contract"            : pos.contract_name,
                "entry_ask_recorded"  : f"{pos.entry_ask_recorded:.2f}" if pos.entry_ask_recorded > 0 else "",
                "entry_fill"          : f"{pos.entry_fill:.2f}" if pos.entry_fill > 0 else f"{pos.entry_px:.2f}",
                "exit_fill"           : f"{pos.exit_fill:.2f}" if pos.exit_fill else (f"{pos.exit_px:.2f}" if pos.exit_px else ""),
                "entry_px"            : f"{pos.entry_px:.2f}",
                "exit_px"             : f"{pos.exit_px:.2f}" if pos.exit_px is not None else "",
                "lot_size"            : pos.lot_size,
                "cost_rs"             : f"{pos.cost_rs:.0f}",
                "profit_target_px"    : f"{pos.profit_target_px:.2f}",
                "stop_px"             : f"{pos.stop_px:.2f}",
                "max_risk_rs"         : f"{max(0.0, (pos.entry_px - pos.stop_px) * pos.lot_size):.0f}",
                "execution_quality"   : pos.execution_quality or ExecutionQuality.LTP_ONLY,
                "simulator_id"        : "LIVE_PAPER_v1",
                "gross_pnl_rs"        : f"{pos.pnl_rs:.0f}",
                "trade_costs_rs"      : f"{pos.trade_costs_rs:.2f}",
                "net_pnl_rs"          : f"{pos.net_pnl_rs:.0f}",
                "pnl_rs"              : f"{pos.pnl_rs:.0f}",   # backward compat
                "risk_breach_rs"      : f"{pos.risk_breach_rs:.0f}" if pos.risk_breach_rs else "0",
                "status"              : pos.status,
                "trail_activated"     : "1" if pos.phase == PaperPhase.TRAILING or pos.trail_count > 0 else "0",
                "trail_count"         : pos.trail_count,
                "locked_pnl_rs"       : f"{pos.locked_pnl_rs:.0f}",
                "rank"                : f"{pos.rank:.1f}",
                "quality"             : pos.quality,
                "rvol"            : f"{pos.rvol:.2f}",
                "spread_pct"      : f"{pos.spread_pct:.2f}",
                "running_pnl_rs"  : f"{running_pnl:.0f}",
                "running_capital" : f"{self.starting_capital + running_pnl:.0f}",
                # Phase 2 fields
                "signal_id"       : pos.signal_id or "",
                "planned_risk_rs" : f"{pos.planned_risk_rs:.0f}",
                "planned_net_risk_rs": f"{pos.planned_net_risk_rs:.0f}",
                "estimated_entry_costs_rs": f"{pos.estimated_entry_costs_rs:.2f}",
                "risk_budget_rs"  : f"{pos.risk_budget_rs:.0f}",
                "signal_stop_px"  : f"{pos.signal_stop_px:.2f}",
                "risk_cap_stop_px": f"{pos.risk_cap_stop_px:.2f}",
                "n_lots"          : pos.n_lots,
                "is_index_trade"  : "1" if pos.is_index_trade else "0",
                "of_verdict"      : str(pos.of_verdict),
                "of_score"        : f"{pos.of_score:.3f}",
            })

        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=PAPER_JOURNAL_FIELDS, restval="",
                               extrasaction="ignore")  # ignore unknown cols from old schema rows
            w.writeheader()
            w.writerows(prior_other + rows)

    def render_heartbeat(
        self, now: pd.Timestamp, active: dict, recent: list
    ) -> str:
        opens  = [p for p in self.positions if p.is_open]
        wins   = sum(1 for p in self.closed if p.pnl_rs > 0)
        losses = len(self.closed) - wins
        parts  = []
        for pos in opens:
            ltp  = self._get_option_ltp(pos, active, recent)
            upnl = pos.unrealised_pnl(ltp) if ltp else 0.0
            if pos.is_trailing:
                locked = int(pos.locked_pnl_rs)
                parts.append(
                    f"{pos.symbol}({pos.side[0]}) "
                    f"🔒Rs{locked:,}→Rs{int(upnl):+,}"
                )
            else:
                parts.append(f"{pos.symbol}({pos.side[0]}) Rs{int(upnl):+,}")

        open_str = "  Open: " + ", ".join(parts) if parts else "  Idle"
        pending_str = f"  Pending: {len(self._pending)}" if self._pending else ""
        daily_limit_str = f"  ⛔ DAILY LIMIT ({self._daily_loss_rs:,.0f}/{self._max_daily_loss_rs:,.0f})" if self._daily_limit_breached else ""
        net_pnl = int(self.total_pnl_rs - self.total_costs_rs)
        return (
            f"  📋 PAPER"
            f"  capital Rs {self.capital:,.0f}/{self.starting_capital:,.0f}"
            f"  realised Rs {self.total_pnl_rs:+,.0f}  costs Rs {self.total_costs_rs:,.0f}  net Rs {net_pnl:+,.0f}"
            f"  trades {len(self.closed)} ({wins}W / {losses}L)"
            f"{open_str}{pending_str}{daily_limit_str}"
        )

    def reconcile(self, now: pd.Timestamp) -> dict:
        """Check invariants between in-memory state, journal CSV, and JSON snapshot.

        Returns a dict with:
          - ok: bool  (True = no discrepancies found)
          - issues: list of issue descriptions
          - journal_trade_count: int
          - memory_trade_count: int
          - journal_gross_pnl: float
          - memory_gross_pnl: float
          - capital_check_delta: float  (should be 0 if starting_capital + total_pnl == self.capital + deployed)
        """
        issues: list[str] = []

        # 1. Count today's trades in journal
        today_str = now.strftime("%Y-%m-%d")
        journal_path = self.out_dir / "paper_journal.csv"
        journal_trades: list[dict] = []
        if journal_path.exists():
            try:
                with journal_path.open() as jf:
                    for row in csv.DictReader(jf):
                        if row.get("date") == today_str:
                            journal_trades.append(row)
            except (OSError, csv.Error):
                issues.append("WARN: journal CSV unreadable during reconciliation")

        j_count = len(journal_trades)
        m_count = len(self.closed)
        if j_count != m_count:
            issues.append(
                f"TRADE_COUNT_MISMATCH: journal={j_count} memory={m_count}"
            )

        # 2. P&L reconciliation
        # With integer rounding in close(), pnl_rs is always a whole number, so the
        # tolerance is 0.5 Rs (purely for float comparison safety, not a data error allowance).
        j_gross = sum(float(r.get("pnl_rs") or r.get("gross_pnl_rs") or 0) for r in journal_trades)
        m_gross = sum(p.pnl_rs for p in self.closed)
        if abs(j_gross - m_gross) > 0.5:   # 0.5 Rs: float comparison safety only
            issues.append(
                f"PNL_MISMATCH: journal_gross={j_gross:.0f} memory_gross={m_gross:.0f} "
                f"delta={j_gross - m_gross:.0f}"
            )

        # 3. Capital invariant: starting_capital + total_pnl_rs == self.capital + deployed_capital
        deployed = sum(p.cost_rs for p in self.positions if p.is_open)
        expected_capital = self.starting_capital + self.total_pnl_rs - deployed
        capital_delta = self.capital - expected_capital
        if abs(capital_delta) > 1.0:
            issues.append(
                f"CAPITAL_INVARIANT_BROKEN: capital={self.capital:.0f} "
                f"expected={expected_capital:.0f} delta={capital_delta:.0f}"
            )

        # 4. No duplicate trade IDs among closed trades
        ids = [p.trade_id for p in self.closed if p.trade_id]
        if len(ids) != len(set(ids)):
            from collections import Counter
            dupes = [tid for tid, cnt in Counter(ids).items() if cnt > 1]
            issues.append(f"DUPLICATE_TRADE_IDS: {dupes}")

        result = {
            "ok"                  : len(issues) == 0,
            "issues"              : issues,
            "timestamp"           : now.strftime("%Y-%m-%d %H:%M:%S"),
            "journal_trade_count" : j_count,
            "memory_trade_count"  : m_count,
            "journal_gross_pnl"   : round(j_gross, 2),
            "memory_gross_pnl"    : round(m_gross, 2),
            "capital_check_delta" : round(capital_delta, 2),
        }

        if not result["ok"]:
            self.log(f"  ⚠️  RECONCILIATION ALERT: {len(issues)} issue(s)")
            for issue in issues:
                self.log(f"     → {issue}")

        # Store for dashboard visibility (included in next write() call)
        self._last_recon = result
        return result

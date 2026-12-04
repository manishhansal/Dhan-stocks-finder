"""Paper trading engine for QuantEdge live signals.

Virtual book:
  Starting capital  : Rs 50,000
  Per trade         : 1 lot, Rs 2,000 target profit, Rs 500 max loss
  Max concurrent    : 2 positions (if capital allows)
  Signal filter     : confirmed, high-quality, liquid, no-buyer-trap only

Trailing stop logic (activates only after the Rs 2,000 target is hit):
  Phase 1 — ACTIVE
      Entry → stop (−Rs 500) / target (+Rs 2,000).
      If signal is WEAK at target: exit immediately at +Rs 2,000.
      If signal is GOOD  at target: → TRAILING phase.

  Phase 2 — TRAILING  (only after a profitable target, never on a losing signal)
      Stop locked at the target level (Rs 2,000 profit guaranteed).
      New target  = locked level + Rs 500 (ratchets in Rs 500 steps).
      Each time the new target is reached: stop ratchets up by Rs 500.
      If signal weakens during trailing: exit at the locked level (books exactly the
        last locked amount — at least Rs 2,000, potentially Rs 2,500 / Rs 3,000 etc.)
      If market drops to the trail-stop: exit there (gap-down model, same as regular stop).

Integration:
  Call  paper.on_poll(now, eng.active, eng.recent)  after every attach_options() call.
  Call  paper.write(now, eng.active, eng.recent)    after every eng.write() call.
  Call  paper.close_all(...)                         when the session loop exits.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import time as _time
from pathlib import Path

import pandas as pd

from .config import Config
from .states import CooldownState, LivePositionStatus, OptionQuality, PaperOutcome, PaperPhase


# ─── hard-coded defaults (overridable in PaperTrader.__init__) ───────────────────
STARTING_CAPITAL  = 75_000.0
PROFIT_TARGET_RS  = 1_500.0   # lowered: more achievable intraday (was Rs 2,000)
LOSS_LIMIT_RS     =   500.0   # max per-lot loss budget — hybrid stop caps loss at Rs 500/trade
TRAIL_STEP_RS     =   300.0   # Rs per trailing ratchet step (was Rs 250, raised to match new TP)
MAX_POSITIONS     = 3

# Signal quality gates (applied on top of the live engine's existing gates)
MIN_RANK           = 55.0    # slightly raised from 50 for quality
MIN_RVOL           = 1.2
MAX_SPREAD_PCT     = 3.0
MIN_OI_LOTS        = 10.0
# ── option viability: correct checks for OPTION (not stock) entry ──────────────
# Root-cause fix: MIN_STOP_PER_UNIT = 3.0 was blocking 42/51 signals because it
# treats options like stocks.  For options what matters is:
#   1. The option is not a penny option (entry_px ≥ MIN_ENTRY_PX per unit)
#   2. The stop distance is a meaningful % of the option premium
#   3. The stop is wider than the bid-ask spread
MIN_ENTRY_PX       = 3.0     # skip options trading < Rs 3/unit (penny options gap past the stop in one tick)
MIN_STOP_PCT       = 5.0     # stop must be ≥ 5 % of option entry — prevents 1-2 tick stop-outs

PAPER_JOURNAL_FIELDS = [
    "date", "entry_time", "exit_time",
    "side", "symbol", "contract",
    "entry_px", "exit_px", "lot_size", "cost_rs",
    "profit_target_px", "stop_px",
    "pnl_rs", "status",
    "trail_activated", "trail_count", "locked_pnl_rs",
    "rank", "quality", "rvol", "spread_pct",
    "running_pnl_rs", "running_capital",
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

    # Closed state
    status: PaperOutcome = PaperOutcome.OPEN
    exit_px: float | None = None
    exit_time: pd.Timestamp | None = None
    pnl_rs: float = 0.0

    # Audit
    rank: float = 0.0
    quality: str = ""
    rvol: float = 0.0
    spread_pct: float = 0.0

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

    def close(self, exit_px: float, exit_time: pd.Timestamp, status: PaperOutcome) -> None:
        self.exit_px   = exit_px
        self.exit_time = exit_time
        self.status    = status
        self.pnl_rs    = round((exit_px - self.entry_px) * self.lot_size, 2)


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
        self._ltp_cache: dict[str, float]   = {}
        # stop-cooldown: (side, symbol) → earliest timestamp for re-entry after a stop-out
        # prevents the live engine from jumping back into a signal that just gapped through its stop.
        self._stop_cooldown_until: dict[tuple, pd.Timestamp] = {}
        self._pending: dict[tuple, pd.Timestamp] = {}
        # LTP cache: security_id → latest LTP from any source
        self._extra_ltp: dict[str, float] = {}

    # ── shortcuts ────────────────────────────────────────────────────────────────
    @property
    def _open_keys(self) -> set[tuple[str, str]]:
        return {p.key for p in self.positions if p.is_open}

    @property
    def _open_count(self) -> int:
        return sum(1 for p in self.positions if p.is_open)

    # ── LTP resolution ───────────────────────────────────────────────────────────
    def _refresh_ltp_cache(self, active: dict, recent: list) -> None:
        for sig in list(active.values()) + recent:
            if sig.option and sig.option_ltp and sig.option_ltp > 0:
                sid = str(sig.option.get("security_id", ""))
                if sid:
                    self._ltp_cache[sid] = sig.option_ltp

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
                and str(s.option.get("security_id", "")) == pos.security_id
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

    # ── main poll callback ────────────────────────────────────────────────────────
    def on_poll(self, now: pd.Timestamp, active: dict, recent: list,
                extra_ltp: dict | None = None) -> None:
        """Main update: refresh LTPs, close positions, open new ones.

        extra_ltp maps option security_id (str) → live LTP from the quote feed.
        These are fetched by the live engine every poll for all open paper positions,
        ensuring the LTP is always fresh even after the signal fades from active/recent.
        """
        self._extra_ltp = extra_ltp or {}
        self._refresh_ltp_cache(active, recent)
        self._update_open_positions(now, active, recent)
        self._update_pending(now, active)
        self._try_open_positions(now, active)

    def _update_pending(self, now: pd.Timestamp, active: dict) -> None:
        """Track signals that qualify but have no option yet. Enter immediately when option arrives."""
        if now.time() >= self.cfg.last_entry:
            self._pending.clear()   # no new entries after last_entry — just manage open positions
            return
        open_keys = self._open_keys
        to_remove = []
        for key, first_seen in list(self._pending.items()):
            sig = active.get(key)
            if sig is None:
                to_remove.append(key)   # signal faded before option arrived
                continue
            if sig.option is None:
                # still waiting for option — keep pending
                if (now - first_seen).total_seconds() > 60:
                    to_remove.append(key)   # waited too long, give up
                continue
            # option has arrived — try to enter now
            to_remove.append(key)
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
                continue

            # ── determine exit price ──────────────────────────────────────────────
            if status == PaperOutcome.STOP_HIT:
                exit_px = min(ltp, pos.stop_px)         # gap-down slippage model
            elif status == PaperOutcome.TARGET_HIT:
                exit_px = pos.profit_target_px
            elif status == PaperOutcome.TRAIL_STOP:
                # Trail stop is in profit territory. Use the locked level, not min(ltp, trail_stop)
                # — the 5-second live polling would catch the reversal at or near the stop price.
                exit_px = pos.trail_stop_px
            elif status == PaperOutcome.TRAIL_WEAK_EXIT:
                # Signal weakened — exit at the locked level (books exactly locked profit)
                exit_px = pos.trail_stop_px
            else:
                exit_px = ltp                            # MARKET_CLOSE at current LTP

            pos.close(exit_px, now, status)
            self.capital      += pos.cost_rs + pos.pnl_rs
            self.total_pnl_rs += pos.pnl_rs
            self.closed.append(pos)
            self.positions.remove(pos)

            # ── cooldown: prevent re-entering the same signal too soon after any exit ──
            if status == PaperOutcome.STOP_HIT:
                # 25 min after stop-out: momentum fully reversed
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=self.cfg.interval_min * 5)
                )
            elif status == PaperOutcome.TRAIL_STOP:
                # 15 min after trail-stop: trend exhausted
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=self.cfg.interval_min * 3)
                )
            elif status in (PaperOutcome.TARGET_HIT, PaperOutcome.TRAIL_WEAK_EXIT):
                # 15 min after profitable exit: prevents the SAME contract being
                # re-entered 2-4× in a minute (GODREJCP x3, KAYNES x4 today)
                self._stop_cooldown_until[pos.key] = (
                    now + pd.Timedelta(minutes=15)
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
            if pos.phase == "TRAILING" or pos.trail_count > 0 or status in ("TRAIL_STOP", "TRAIL_WEAK_EXIT"):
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
        while self._open_count < self.max_positions:
            candidates = self._rank_signals(active, now)
            opened = False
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
                self._open(sig, now)
                opened = True
                break
            if not opened:
                break

    def _passes_quality_gates(self, sig) -> bool:
        """Shared quality check used by both _rank_signals and _update_pending."""
        if not sig.ev.passes:                               return False
        if sig.opt_quality == OptionQuality.BUYER_TRAP:    return False
        if sig.ev.rvol < MIN_RVOL:                         return False
        opt = sig.option or {}
        if opt.get("spread_pct", 999) > MAX_SPREAD_PCT:    return False
        if opt.get("oi", 0) < MIN_OI_LOTS * opt.get("lot", 1): return False
        if sig.rank < MIN_RANK:                             return False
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
                    self._pending[key] = now   # tz-aware timestamp from the caller
                continue
            if sig.opt_quality == OptionQuality.BUYER_TRAP:        continue
            if sig.ev.rvol < MIN_RVOL:                             continue
            if opt.get("spread_pct", 999) > MAX_SPREAD_PCT:        continue
            if opt.get("oi", 0) < MIN_OI_LOTS * opt["lot"]:        continue
            if sig.rank < MIN_RANK:                                 continue
            result.append(sig)
        # Prioritise quality: SHORT_COVERING_BLAST > others, then rank
        def sort_key(s):
            quality_boost = 20.0 if s.opt_quality == OptionQuality.SHORT_COVERING_BLAST else 0.0
            return s.rank + quality_boost
        result.sort(key=sort_key, reverse=True)
        return result

    def _is_viable(self, opt: dict) -> bool:
        """Hybrid stop guarantees max loss <= LOSS_LIMIT_RS = Rs 500.
        Signal quality checked via MIN_STOP_PCT on the signal stop.
        Hybrid stop = max(signal_stop, entry - Rs500/lot).
        """
        lot      = opt["lot"]
        entry_px = opt["entry"]
        sig_stop  = opt.get("stop", entry_px * 0.85)
        stop_pu   = entry_px - sig_stop
        spread_rs = (opt.get("spread_pct", 0) / 100) * entry_px
        budget_stop_pu = self.loss_limit_rs / lot
        hybrid_stop_pu = min(stop_pu, budget_stop_pu)
        if entry_px < MIN_ENTRY_PX:                                 return False
        if stop_pu <= 0 or stop_pu / entry_px * 100 < MIN_STOP_PCT: return False
        if spread_rs > 0 and hybrid_stop_pu < spread_rs:           return False
        return True
    def _open(self, sig, now: pd.Timestamp) -> None:
        opt      = sig.option
        lot      = opt["lot"]
        entry_px = opt["entry"]
        cost_rs  = entry_px * lot

        pos = PaperPosition(
            side=sig.side,
            symbol=sig.stock.symbol,
            contract_name=opt["name"],
            security_id=str(opt.get("security_id", "")),
            opt_segment=opt.get("segment", "NSE_FNO"),
            entry_time=now,
            entry_px=entry_px,
            lot_size=lot,
            cost_rs=cost_rs,
            profit_target_rs=self.profit_target_rs,
            loss_limit_rs=self.loss_limit_rs,
            profit_target_px=round(entry_px + self.profit_target_rs / lot, 2),
            # ── HYBRID STOP: tighter of (signal's delta-stop, budget-capped stop) ──
            # Guarantees max loss ≤ LOSS_LIMIT_RS regardless of option size.
            #   signal_stop  = opt["stop"]  (delta × underlying_risk → 10-25% of premium)
            #   budget_stop  = entry − LOSS_LIMIT_RS/lot  (Rs 500 max loss per trade)
            # max() picks whichever is CLOSER to entry = SMALLER potential loss.
            stop_px=round(max(opt.get("stop", entry_px * 0.85),
                              entry_px - self.loss_limit_rs / lot), 2),
            trail_step_rs=self.trail_step_rs,
            rank=sig.rank,
            quality=str(sig.opt_quality),
            rvol=round(sig.ev.rvol, 2),
            spread_pct=round(opt.get("spread_pct", 0), 2),
        )
        self.capital -= cost_rs
        self.positions.append(pos)

        pref = {
            OptionQuality.SHORT_COVERING_BLAST: "✓✓ SC BLAST",
            OptionQuality.ABOVE_VWAP:           "✓  ABOVE VWAP",
        }.get(sig.opt_quality, str(sig.opt_quality) or "UNKNOWN")
        actual_loss = max(0.0, (entry_px - pos.stop_px) * lot)
        loss_pu_pct = (entry_px - pos.stop_px) / entry_px * 100

        self.log(
            f"  📋 PAPER OPEN"
            f"  {sig.side} {sig.stock.symbol}  {opt['name']}"
            f"  entry {entry_px:.2f}"
            f"  SL {pos.stop_px:.2f} (−Rs {actual_loss:,.0f} actual · stop {loss_pu_pct:.1f}% of premium)"
            f"  TGT {pos.profit_target_px:.2f} (+Rs {self.profit_target_rs:,.0f})"
            f"  → trail Rs {self.trail_step_rs:,.0f}/step after TGT"
            f"  lot {lot}  cost Rs {cost_rs:,.0f}  rank {sig.rank:.1f}  {pref}"
            f"  |  capital Rs {self.capital:,.0f}"
        )

    # ── session end ───────────────────────────────────────────────────────────────
    def close_all(
        self,
        now: pd.Timestamp,
        active: dict,
        recent: list,
        reason: PaperOutcome = PaperOutcome.MARKET_CLOSE,
    ) -> None:
        self._refresh_ltp_cache(active, recent)
        for pos in list(self.positions):
            if not pos.is_open:
                continue
            ltp = self._get_option_ltp(pos, active, recent) or pos.entry_px
            # For trailing positions at session end: exit at max(ltp, trail_stop)
            if pos.is_trailing:
                ltp = max(ltp, pos.trail_stop_px)
            pos.close(ltp, now, reason)
            self.capital      += pos.cost_rs + pos.pnl_rs
            self.total_pnl_rs += pos.pnl_rs
            self.closed.append(pos)
            trail_note = (
                f"  [trailed {pos.trail_count}× locked Rs {pos.locked_pnl_rs:,.0f}]"
                if pos.trail_count > 0 or pos.is_trailing else ""
            )
            self.log(
                f"  📋 PAPER {reason} ⏰"
                f"  {pos.side} {pos.symbol}  {pos.contract_name}"
                f"  entry {pos.entry_px:.2f} → {ltp:.2f}"
                f"  P&L Rs {pos.pnl_rs:+,.0f}"
                f"{trail_note}"
            )
        self.positions.clear()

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
            item: dict = {
                "side"           : pos.side,
                "symbol"         : pos.symbol,
                "contract"       : pos.contract_name,
                "entry_px"       : round(pos.entry_px, 2),
                "ltp"            : round(ltp, 2) if ltp else None,
                "lot"            : pos.lot_size,
                "cost_rs"        : int(pos.cost_rs),
                "unrealised_pnl_rs": int(upnl),
                "profit_target_px": pos.profit_target_px,
                "stop_px"        : pos.stop_px,
                "phase"          : pos.phase,
                "rank"           : round(pos.rank, 1),
                "quality"        : pos.quality,
                "entry_time"     : pos.entry_time.strftime("%H:%M:%S"),
            }
            if pos.is_trailing:
                item.update({
                    "trail_stop_px"  : pos.trail_stop_px,
                    "trail_target_px": pos.trail_target_px,
                    "locked_pnl_rs"  : int(pos.locked_pnl_rs),
                    "trail_count"    : pos.trail_count,
                })
            open_list.append(item)

        closed_list = []
        for pos in reversed(self.closed):
            closed_list.append({
                "side"        : pos.side,
                "symbol"      : pos.symbol,
                "contract"    : pos.contract_name,
                "status"      : pos.status,
                "entry_px"    : round(pos.entry_px, 2),
                "exit_px"     : round(pos.exit_px, 2) if pos.exit_px is not None else None,
                "pnl_rs"      : int(pos.pnl_rs),
                "trail_count" : pos.trail_count,
                "locked_pnl_rs": int(pos.locked_pnl_rs),
                "entry_time"  : pos.entry_time.strftime("%H:%M:%S"),
                "exit_time"   : pos.exit_time.strftime("%H:%M:%S") if pos.exit_time else None,
            })

        wins   = sum(1 for p in self.closed if p.pnl_rs > 0)
        losses = len(self.closed) - wins

        return {
            "asof"             : now.strftime("%Y-%m-%d %H:%M:%S"),
            "starting_capital" : int(self.starting_capital),
            "current_capital"  : int(self.capital),
            "deployed_capital" : int(sum(p.cost_rs for p in self.positions if p.is_open)),
            "total_pnl_rs"     : int(self.total_pnl_rs),
            "unrealised_pnl_rs": int(total_unr),
            "net_pnl_rs"       : int(self.total_pnl_rs + total_unr),
            "total_trades"     : len(self.closed),
            "wins"             : wins,
            "losses"           : losses,
            "win_rate_pct"     : round(100 * wins / len(self.closed)) if self.closed else 0,
            "pending_signals"  : len(self._pending),   # signals awaiting option attachment
            "open_positions"   : open_list,
            "closed_positions" : closed_list,
            "settings": {
                "profit_target_rs": self.profit_target_rs,
                "loss_limit_rs"   : self.loss_limit_rs,
                "trail_step_rs"   : self.trail_step_rs,
                "max_positions"   : self.max_positions,
                "min_rank"        : MIN_RANK,
                "min_rvol"        : MIN_RVOL,
                "min_entry_px"    : MIN_ENTRY_PX,
                "min_stop_pct"    : MIN_STOP_PCT,
            },
        }

    def write(self, now: pd.Timestamp, active: dict, recent: list) -> None:
        self.out_dir.mkdir(exist_ok=True)
        state = self.summary(now, active, recent)
        tmp   = self.out_dir / "paper_trades.json.tmp"
        tmp.write_text(json.dumps(state, indent=2, default=str))
        tmp.replace(self.out_dir / "paper_trades.json")

        if not self.closed:
            return

        path      = self.out_dir / "paper_journal.csv"
        today_str = now.strftime("%Y-%m-%d")

        prior: list[dict] = []
        if path.exists():
            with path.open() as f:
                prior = list(csv.DictReader(f))
        prior_other = [r for r in prior if r.get("date") != today_str]

        running_pnl = sum(float(r.get("pnl_rs", 0)) for r in prior_other)
        rows: list[dict] = []
        for pos in sorted(self.closed, key=lambda p: p.entry_time):
            running_pnl += pos.pnl_rs
            rows.append({
                "date"            : today_str,
                "entry_time"      : pos.entry_time.strftime("%H:%M:%S"),
                "exit_time"       : pos.exit_time.strftime("%H:%M:%S") if pos.exit_time else "",
                "side"            : pos.side,
                "symbol"          : pos.symbol,
                "contract"        : pos.contract_name,
                "entry_px"        : f"{pos.entry_px:.2f}",
                "exit_px"         : f"{pos.exit_px:.2f}" if pos.exit_px is not None else "",
                "lot_size"        : pos.lot_size,
                "cost_rs"         : f"{pos.cost_rs:.0f}",
                "profit_target_px": f"{pos.profit_target_px:.2f}",
                "stop_px"         : f"{pos.stop_px:.2f}",
                "pnl_rs"          : f"{pos.pnl_rs:.0f}",
                "status"          : pos.status,
                "trail_activated" : "1" if pos.phase == PaperPhase.TRAILING or pos.trail_count > 0 else "0",
                "trail_count"     : pos.trail_count,
                "locked_pnl_rs"   : f"{pos.locked_pnl_rs:.0f}",
                "rank"            : f"{pos.rank:.1f}",
                "quality"         : pos.quality,
                "rvol"            : f"{pos.rvol:.2f}",
                "spread_pct"      : f"{pos.spread_pct:.2f}",
                "running_pnl_rs"  : f"{running_pnl:.0f}",
                "running_capital" : f"{self.starting_capital + running_pnl:.0f}",
            })

        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=PAPER_JOURNAL_FIELDS, restval="")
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
        return (
            f"  📋 PAPER"
            f"  capital Rs {self.capital:,.0f}/{self.starting_capital:,.0f}"
            f"  realised Rs {self.total_pnl_rs:+,.0f}"
            f"  trades {len(self.closed)} ({wins}W / {losses}L)"
            f"{open_str}{pending_str}"
        )

"""Order Flow analysis — pre-entry confirmation gate for QuantEdge live signals.

What it measures
----------------
Every poll (~3-5 s), ``update()`` records a lightweight snapshot:
    (timestamp, ltp, buy_qty, sell_qty, cumulative_volume, oi)

When the paper trader is about to open a position, ``verdict(side)`` scores
three independent sub-components over the rolling window:

  1. Book pressure  (default 40 %)
       Current bid/ask depth imbalance from the quote feed.
       (buy_qty − sell_qty) / total — positive = more buyers.

  2. Volume delta   (default 40 %)
       Net buying vs selling pressure inferred from sequential poll ticks:
       for each tick, sign(Δltp) × ΔVolume accumulates into a "delta".
       A positive delta means most volume was traded on up-ticks (buying).

  3. OI alignment   (default 20 %)
       Is the OI change over the window consistent with the signal direction?
       Long buildup  (↑price ↑OI) or Short covering (↑price ↓OI) → bullish.
       Short buildup (↓price ↑OI) or Long unwinding  (↓price ↓OI) → bearish.

Weighted sum → score (−1 … +1).  Verdict:

  CONFIRM  score ≥ of_confirm_score   strong directional flow, high conviction
  NEUTRAL  of_min_score ≤ score        mixed / insufficient data — entry allowed
  REJECT   score < of_min_score        opposing flow — entry blocked

NEUTRAL is always returned when fewer than ``of_min_samples`` polls exist in
the window (benefit of the doubt given to new signals).

Exhaustion detection (bonus REJECT):
  If the most recent book imbalance has flipped hard against the signal
  direction while the rolling average has been in favour, that is a classic
  exhaustion/fade pattern and the verdict is forced to REJECT regardless of
  the weighted score.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from .config import Config


# ── Verdict ─────────────────────────────────────────────────────────────────

class OrderFlowVerdict(str, Enum):
    CONFIRM = "CONFIRM"   # strong directional flow — high conviction entry
    NEUTRAL = "NEUTRAL"   # insufficient or mixed data — entry allowed
    REJECT  = "REJECT"    # opposing flow — block entry


# ── State dataclass returned by verdict() ────────────────────────────────────

@dataclass
class OrderFlowState:
    """Full order flow verdict for one (symbol, side) pair at one moment in time."""

    verdict: OrderFlowVerdict
    score: float              # weighted composite (-1..+1); positive = confirms direction
    book_score: float         # sub-component: current book imbalance (-1..+1)
    delta_score: float        # sub-component: volume delta (-1..+1)
    oi_score: float           # sub-component: OI alignment (-1..+1)
    n_samples: int            # number of polls used for this verdict
    window_s: float           # actual observation window in seconds
    exhaustion: bool          # True when late-stage book flip detected
    detail: str               # one-line human-readable explanation

    @property
    def passes(self) -> bool:
        return self.verdict != OrderFlowVerdict.REJECT

    def to_dict(self) -> dict:
        return {
            "verdict"    : self.verdict.value,
            "score"      : round(self.score, 3),
            "book_score" : round(self.book_score, 3),
            "delta_score": round(self.delta_score, 3),
            "oi_score"   : round(self.oi_score, 3),
            "n_samples"  : self.n_samples,
            "window_s"   : round(self.window_s, 1),
            "exhaustion" : self.exhaustion,
            "detail"     : self.detail,
        }

    # Convenience constructor for the "not enough data yet" case
    @classmethod
    def insufficient(cls) -> "OrderFlowState":
        return cls(
            verdict=OrderFlowVerdict.NEUTRAL, score=0.0,
            book_score=0.0, delta_score=0.0, oi_score=0.0,
            n_samples=0, window_s=0.0, exhaustion=False,
            detail="insufficient order flow data (new signal)",
        )


# ── Per-poll snapshot ────────────────────────────────────────────────────────

@dataclass(slots=True)
class _OFSnap:
    ts: pd.Timestamp
    ltp: float
    buy_qty: float    # aggregate visible buy depth from quote feed
    sell_qty: float   # aggregate visible sell depth from quote feed
    volume: float     # cumulative day volume (monotonically increasing)
    oi: float         # live open interest


def _clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _tanh_norm(x: float, scale: float) -> float:
    """Soft-clip x into (-1, +1) using tanh(x/scale)."""
    if scale <= 0:
        return 0.0
    return math.tanh(x / scale)


# ── Analyser ─────────────────────────────────────────────────────────────────

class OrderFlowAnalyzer:
    """Per-instrument rolling order flow analyser.

    Lifecycle:
        # once per instrument at startup:
        of = OrderFlowAnalyzer(cfg, symbol="RELIANCE")

        # inside the LiveEngine poll loop, after every quote fetch:
        of.update(now, q.ltp, q.buy_qty, q.sell_qty, q.volume, q.oi)

        # inside PaperTrader._open() as the final entry gate:
        state = of.verdict(side="LONG")
        if state.verdict == OrderFlowVerdict.REJECT:
            return  # block entry
    """

    def __init__(self, cfg: "Config", symbol: str = ""):
        self._sym    = symbol
        self._cfg    = cfg
        self._maxlen = max(60, int(getattr(cfg, "of_window_s", 90.0)))  # plenty of room
        self._buf: deque[_OFSnap] = deque(maxlen=self._maxlen)

    @property
    def symbol(self) -> str:
        return self._sym

    # ── feed ─────────────────────────────────────────────────────────────────

    def update(
        self,
        ts: pd.Timestamp,
        ltp: float,
        buy_qty: float,
        sell_qty: float,
        volume: float,
        oi: float,
    ) -> None:
        """Record one poll snapshot.  Call this after every successful quote fetch."""
        if ltp <= 0:
            return
        self._buf.append(_OFSnap(ts=ts, ltp=ltp, buy_qty=buy_qty, sell_qty=sell_qty,
                                  volume=volume, oi=oi))

    # ── verdict ───────────────────────────────────────────────────────────────

    def verdict(self, side: str) -> OrderFlowState:
        """Compute a CONFIRM / NEUTRAL / REJECT verdict for the given trade direction.

        Returns OrderFlowState.insufficient() when there is not enough data.
        """
        cfg = self._cfg
        if not getattr(cfg, "of_enabled", True):
            return OrderFlowState(
                verdict=OrderFlowVerdict.NEUTRAL, score=0.0,
                book_score=0.0, delta_score=0.0, oi_score=0.0,
                n_samples=0, window_s=0.0, exhaustion=False,
                detail="order flow analysis disabled (of_enabled=False)",
            )

        s = 1.0 if side == "LONG" else -1.0

        # Trim buffer to configured window
        window_s  = getattr(cfg, "of_window_s",    90.0)
        min_samps = getattr(cfg, "of_min_samples",   3)
        min_score = getattr(cfg, "of_min_score",   -0.25)
        conf_thr  = getattr(cfg, "of_confirm_score", 0.30)
        w_book    = getattr(cfg, "of_book_weight",   0.40)
        w_delta   = getattr(cfg, "of_delta_weight",  0.40)
        w_oi      = getattr(cfg, "of_oi_weight",     0.20)

        if not self._buf:
            return OrderFlowState.insufficient()

        now = self._buf[-1].ts
        cutoff = now - pd.Timedelta(seconds=window_s)
        window = [sn for sn in self._buf if sn.ts >= cutoff]

        if len(window) < min_samps:
            return OrderFlowState(
                verdict=OrderFlowVerdict.NEUTRAL, score=0.0,
                book_score=0.0, delta_score=0.0, oi_score=0.0,
                n_samples=len(window), window_s=0.0, exhaustion=False,
                detail=f"only {len(window)}/{min_samps} order flow samples (waiting for more data)",
            )

        oldest = window[0]
        latest = window[-1]
        actual_window_s = (latest.ts - oldest.ts).total_seconds()

        # ── Component 1: Book pressure (current snapshot) ─────────────────────
        # Average book imbalance across the last 3 samples (reduces noise).
        last3 = window[-3:]
        imb_vals = []
        for sn in last3:
            total = sn.buy_qty + sn.sell_qty
            if total > 0:
                imb_vals.append((sn.buy_qty - sn.sell_qty) / total)
        avg_imb = sum(imb_vals) / len(imb_vals) if imb_vals else 0.0
        book_score = _clip(s * avg_imb)   # positive = confirms direction

        # ── Component 2: Volume delta (up-tick vs down-tick volume) ───────────
        # Walk through sequential pairs; sign(Δltp) × ΔVolume gives net delta.
        raw_delta = 0.0
        total_vol = max(latest.volume - oldest.volume, 1.0)
        for i in range(1, len(window)):
            dltp = window[i].ltp - window[i - 1].ltp
            dvol = max(window[i].volume - window[i - 1].volume, 0.0)
            if abs(dltp) > 1e-6:   # skip tick with no price movement
                raw_delta += (1.0 if dltp > 0 else -1.0) * dvol
        # Normalise: raw_delta / total_vol ∈ (-1, +1) in theory; use tanh for safety.
        delta_norm = _tanh_norm(raw_delta / total_vol, 0.3)
        delta_score = _clip(s * delta_norm)

        # ── Component 3: OI alignment ─────────────────────────────────────────
        # Compare OI change direction with price change direction.
        oi_old, oi_new = oldest.oi, latest.oi
        oi_chg   = (oi_new / oi_old - 1) if oi_old > 0 and oi_new > 0 else 0.0
        px_chg   = (latest.ltp / oldest.ltp - 1) if oldest.ltp > 0 else 0.0
        oi_align = _oi_alignment(px_chg, oi_chg)   # +1 = long-buildup/SC, -1 = short-buildup/LU
        # We want oi_score positive when OI alignment confirms the signal direction.
        # Long buildup (+1) confirms LONG; short buildup (-1) confirms SHORT → s × oi_align
        oi_score = _clip(s * oi_align)

        # ── Exhaustion detection ───────────────────────────────────────────────
        # If the HISTORICAL average book imbalance was strongly in the signal direction
        # but the CURRENT imbalance has flipped against it, that is an exhaustion sign.
        all_imb = []
        for sn in window:
            t = sn.buy_qty + sn.sell_qty
            if t > 0:
                all_imb.append((sn.buy_qty - sn.sell_qty) / t)
        exhaustion = False
        if len(all_imb) >= min_samps:
            hist_avg = sum(all_imb[:-3]) / max(len(all_imb[:-3]), 1)   # older portion
            curr_imb  = sum(all_imb[-3:]) / 3                           # recent 3 samples
            # Was strongly in direction, now strongly against: flip ≥ 0.4
            if s * hist_avg > 0.25 and s * curr_imb < -0.15:
                exhaustion = True

        # ── Composite score ───────────────────────────────────────────────────
        score = w_book * book_score + w_delta * delta_score + w_oi * oi_score
        score = _clip(score)

        # ── Verdict ───────────────────────────────────────────────────────────
        if exhaustion:
            verdict = OrderFlowVerdict.REJECT
            detail  = (
                f"exhaustion detected: book flipped against {side} "
                f"(hist imb {s * sum(all_imb[:-3]) / max(len(all_imb[:-3]),1):+.2f} → "
                f"recent {s * sum(all_imb[-3:]) / 3:+.2f})"
            )
        elif score < min_score:
            verdict = OrderFlowVerdict.REJECT
            detail  = (
                f"opposing order flow: score {score:+.2f} < {min_score}"
                f"  book={book_score:+.2f} delta={delta_score:+.2f} oi={oi_score:+.2f}"
            )
        elif score >= conf_thr:
            verdict = OrderFlowVerdict.CONFIRM
            detail  = (
                f"order flow CONFIRMS {side}: score {score:+.2f} ≥ {conf_thr}"
                f"  book={book_score:+.2f} delta={delta_score:+.2f} oi={oi_score:+.2f}"
            )
        else:
            verdict = OrderFlowVerdict.NEUTRAL
            detail  = (
                f"neutral order flow: score {score:+.2f}"
                f"  book={book_score:+.2f} delta={delta_score:+.2f} oi={oi_score:+.2f}"
            )

        return OrderFlowState(
            verdict=verdict, score=score,
            book_score=book_score, delta_score=delta_score, oi_score=oi_score,
            n_samples=len(window), window_s=round(actual_window_s, 1),
            exhaustion=exhaustion, detail=detail,
        )


def _oi_alignment(px_chg: float, oi_chg: float) -> float:
    """Return an OI-direction alignment score (-1..+1).

    Maps the four OI states to a numeric alignment score:
        LONG_BUILDUP   (↑px ↑OI) → +1.0  (new longs entering: bullish)
        SHORT_COVERING (↑px ↓OI) → +0.6  (shorts exiting:    also bullish, but weaker)
        SHORT_BUILDUP  (↓px ↑OI) → -1.0  (new shorts entering: bearish)
        LONG_UNWINDING (↓px ↓OI) → -0.6  (longs exiting:     also bearish, weaker)
        NEUTRAL (tiny changes)   →  0.0
    """
    if abs(px_chg) < 0.0003 or abs(oi_chg) < 0.0005:
        return 0.0
    if px_chg > 0:
        return +1.0 if oi_chg > 0 else +0.6   # long buildup vs short covering
    else:
        return -1.0 if oi_chg > 0 else -0.6   # short buildup vs long unwinding

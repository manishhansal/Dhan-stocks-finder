"""Explicit state definitions for every state machine in QuantEdge.

Each enum documents its states, the transitions between them, and the
variables / thresholds that drive those transitions.
"""
from __future__ import annotations

from enum import Enum, StrEnum, auto


class OIState(StrEnum):
    """Price × OI quadrant: classic open-interest state read.

    Transition rule (signals._oi_state):
        |price_chg| < 0.03 % OR |oi_chg| < 0.05 %  → NEUTRAL
        price ↑, OI ↑  → LONG_BUILDUP      (fresh longs entering)
        price ↑, OI ↓  → SHORT_COVERING    (shorts exiting, weaker signal)
        price ↓, OI ↑  → SHORT_BUILDUP     (fresh shorts entering)
        price ↓, OI ↓  → LONG_UNWINDING    (longs exiting)

    String values match the original literals so JSON output and CSV journals
    are unchanged.  BULL_STATES / BEAR_STATES in mood.py reference these members.
    """

    NEUTRAL = "NEUTRAL"
    LONG_BUILDUP = "LONG BUILDUP"
    SHORT_COVERING = "SHORT COVERING"
    SHORT_BUILDUP = "SHORT BUILDUP"
    LONG_UNWINDING = "LONG UNWINDING"


class MoodLabel(StrEnum):
    """Discrete market mood derived from the continuous mood score.

    Transition thresholds (Config):
        |score| < mood_neutral_band (25)              → NEUTRAL
        mood_neutral_band ≤ |score| < mood_strong (50) → BULLISH / BEARISH
        |score| ≥ mood_strong                          → STRONG_BULLISH / STRONG_BEARISH

    Behaviour per state (mood.apply_mood):
        NEUTRAL       – no ranking change; both sides scored on own merit
        BULLISH       – aligned signals boosted; counter-trend signals penalised
        BEARISH       – mirror of BULLISH
        STRONG_BULLISH – counter-trend signals also face extra composite and RS gates
        STRONG_BEARISH – mirror of STRONG_BULLISH
    """

    NEUTRAL = "NEUTRAL"
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    STRONG_BULLISH = "STRONG BULLISH"
    STRONG_BEARISH = "STRONG BEARISH"


class SessionPhase(Enum):
    """Intraday session phase for a candidate stock.

    Transition (signals.analyze):
        n_bars < cfg.early_bars  → EARLY   (stricter composite, RVOL, EMA replacement gates)
        n_bars ≥ cfg.early_bars  → NORMAL  (standard gates)

    Phase can only advance EARLY → NORMAL within a session.  It is re-evaluated
    on every scan from the live bar count, so a stock that opens with thin early
    data will automatically graduate to NORMAL once enough bars have printed.
    """

    EARLY = "early"
    NORMAL = "normal"


class TradeOutcome(StrEnum):
    """Terminal result of a simulated option trade (tracker.simulate).

    Transition graph:
        AWAITING_FILL ──► NO_FILL        (entry not hit within fill_bars)
                      └─► FULL_POSITION
                               ├──► STOP          (stop hit, full position)
                               ├──► TIME_STOP     (T1 not reached in opt_time_stop_bars)
                               ├──► END_OF_DAY    (session cutoff, full position)
                               └──► HALF_POSITION (T1 hit, half booked, stop → entry)
                                        ├──► T2           (second target hit)
                                        ├──► T1_BREAKEVEN (stop at entry hit)
                                        └──► T1_END_OF_DAY (session cutoff, half position)

    Stop always takes priority over same-bar T2 (conservative: cannot observe
    intrabar order on 5m candles).

    String values match the original literals so CSV journals are unchanged.
    """

    NO_DATA = "NO DATA"
    NO_FILL = "NO FILL"
    SKIPPED = "SKIP"          # premium already at/through the stop when the entry would have filled
    STOP = "STOP"
    T1_BREAKEVEN = "T1+BE"
    T2 = "T2"
    TIME_STOP = "TIME"
    END_OF_DAY = "EOD"
    T1_END_OF_DAY = "T1+EOD"


class TradePhase(Enum):
    """In-flight position state within tracker.simulate.

    AWAITING_FILL → FULL_POSITION → HALF_POSITION → (closed, see TradeOutcome)

    The stop level changes on the FULL_POSITION → HALF_POSITION transition:
    it moves from the original invalidation stop up to the entry price (break-even).
    """

    AWAITING_FILL = auto()
    FULL_POSITION = auto()   # stop at original stop price
    HALF_POSITION = auto()   # T1 hit: half booked, stop moved to entry


class ScannerPhase(Enum):
    """Phase of the main --auto scan loop in scanner.main.

    WAITING_FOR_PREPARE → READY → SCANNING → END_OF_DAY

    - WAITING_FOR_PREPARE : universe not yet loaded; prepare_session not called
    - READY               : prepare_session succeeded; waiting for first scannable bar
    - SCANNING            : at least one successful scan has completed
    - END_OF_DAY          : session over; end-of-day outcome report in progress

    Transitions:
        WAITING_FOR_PREPARE ──► READY        (prepare_session returns a universe)
        READY               ──► SCANNING     (after the first successful scan)
        SCANNING            ──► END_OF_DAY   (seconds_until_first_scan returns None)
    """

    WAITING_FOR_PREPARE = auto()
    READY = auto()
    SCANNING = auto()
    END_OF_DAY = auto()


class LivePositionStatus(StrEnum):
    """In-flight position status for a live signal (live.LiveSignal.status).

    Transition graph (live._update_status and live._update_active):
        ACTIVE  ──► T1_HIT      (option_ltp >= t1)
        ACTIVE  ──► STOPPED     (option_ltp <= stop)
        ACTIVE  ──► FADED       (miss >= live_drop_polls; signal no longer qualifies the gates)
        T1_HIT  ──► T2_HIT      (option_ltp >= t2)
        T1_HIT  ──► BREAKEVEN   (option_ltp <= entry; T1 booked, remainder stopped at entry)
        T1_HIT  ──► STOPPED     (option_ltp <= stop — conservative, stop wins before breakeven)
        T1_HIT  ──► FADED       (miss >= live_drop_polls while half position still open)
        FADED   ──► ACTIVE      (signal re-qualifies on consecutive polls; original plan kept)

    Terminal states: T2_HIT, STOPPED, BREAKEVEN.
    FADED is semi-terminal: option prices continue to be tracked and the signal can revive.

    Note: the separate `t1_latch: T1Latch` field on LiveSignal latches permanently when T1 is
    first hit.  It stays LATCHED even if the status returns to FADED so that _update_status
    still applies the BREAKEVEN check correctly after a revival.

    String values match the original literals so JSON output and dashboard reads are unchanged.
    """

    ACTIVE = "ACTIVE"
    T1_HIT = "T1 HIT"
    T2_HIT = "T2 HIT"
    STOPPED = "STOPPED"
    FADED = "FADED"
    BREAKEVEN = "BREAKEVEN"


class RegimeState(StrEnum):
    """Intraday market regime from the QuantEdge v0.3 regime detector (signals.analyze).

    Transition rule (priority order; first match wins):
        ATR_ratio < compress_thr                               → COMPRESSION
        ATR_ratio > expand_thr                                 → EXPANSION
        |ZLEMA_slope| > trend_slope_thr AND ER > er_regime_thr → TREND
        otherwise                                               → RANGE

    Effect on signal generation:
        COMPRESSION : signal is blocked entirely (ranging market; most time-stops occur here)
        EXPANSION   : regime-adaptive weights favour momentum + trend engines
        TREND       : weights favour trend engine most strongly
        RANGE       : balanced weights across all 7 engines

    Drives the _REGIME_WEIGHTS lookup and stored in Candidate.feats["regime"] for the
    backtester's gate_fails replay.  String values match the original literals so cached
    .pkl feature files remain valid.
    """

    COMPRESSION = "COMPRESSION"
    EXPANSION = "EXPANSION"
    TREND = "TREND"
    RANGE = "RANGE"


class SignalConfirmationState(Enum):
    """Persistence state of a live signal candidate within LiveEngine.

    Two parallel integer counters — streak[(side, symbol)] and miss[(side, symbol)] —
    drive the transitions on each poll cycle (live.LiveEngine.evaluate_all):

        UNCONFIRMED : streak < live_persist_polls (candidate passes gates but not yet on
                      enough consecutive polls to be promoted)
        CONFIRMED   : streak >= live_persist_polls (passes on N consecutive polls;
                      signal is added to self.active and gets an option plan)
        DROPPED     : miss >= live_drop_polls (failed gates on M consecutive polls;
                      signal is removed from self.active and moved to recent as FADED)

    The state is derived on-demand from the counters via LiveEngine._confirmation_state();
    there is no separate stored state variable.
    """

    UNCONFIRMED = auto()
    CONFIRMED = auto()
    DROPPED = auto()


class OptionOIState(StrEnum):
    """OI dynamics for the specific option contract being traded (option_plan._oi_opt_state).

    This is conceptually distinct from OIState (which describes the underlying future's
    price × OI quadrant).  Here we describe what the option contract's own OI change
    implies about institutional positioning in the derivative itself.

    Transition rule (option_plan._oi_opt_state, based on s = +1 for CE, -1 for PE):
        Buying CE (s > 0):
            oi_chg < 0  → SHORT_COVERING   (option shorts covering; premium should rise) ✓
            oi_chg >= 0 → NEW_SHORT_ENTRY  (new option shorts entering; supply rising)   ⚠
        Buying PE (s < 0):
            oi_chg > 0  → SHORT_BUILDUP    (put writers building; puts in demand)        ✓
            oi_chg <= 0 → LONG_UNWINDING   (put longs exiting; premium should fall)      ⚠

    String values use underscore separators to distinguish from OIState (space-separated).
    NEW_SHORT_ENTRY has no equivalent in OIState; it is option-specific.
    """

    SHORT_COVERING = "SHORT_COVERING"
    NEW_SHORT_ENTRY = "NEW_SHORT_ENTRY"
    SHORT_BUILDUP = "SHORT_BUILDUP"
    LONG_UNWINDING = "LONG_UNWINDING"


class OptionQuality(StrEnum):
    """Real-time quality label for the live option position (live._opt_live_quality).

    Transition rule (evaluated on each poll after the option VWAP quote is received):
        option LTP or VWAP not yet available                                 → UNKNOWN
        option above its session VWAP AND OI unwinding (SHORT_COVERING or
            SHORT_BUILDUP from OptionOIState)                                → SHORT_COVERING_BLAST
        option above its session VWAP (OI not in a covering / buildup state) → ABOVE_VWAP
        option below its session VWAP                                        → BUYER_TRAP

    SHORT_COVERING_BLAST is the highest-conviction entry (Core Value Research / Dhanvaan):
        price breakout + option premium reclaims session VWAP + OI unwinding means
        smart money has stopped selling the option down.
    BUYER_TRAP warns that retail is entering while institutions have already sold.

    UNKNOWN has the empty string value so that `if sig.opt_quality` is falsy before
    the first quote arrives — consistent with the original default of `""`.
    """

    UNKNOWN = ""
    ABOVE_VWAP = "ABOVE_VWAP"
    SHORT_COVERING_BLAST = "SHORT_COVERING_BLAST"
    BUYER_TRAP = "⚠BUYER_TRAP"


class PaperPhase(StrEnum):
    """Trade lifecycle phase shared by PaperPosition (live paper trader) and simulate_paper (backtest).

    Transition:
        ACTIVE  → TRAILING  when the initial profit target is hit while the signal is still strong.
                             The stop is locked at the target level (guaranteed Rs profit) and a
                             ratcheting trail begins.  This transition is one-way within a trade.

    Corresponds to the FULL_POSITION → HALF_POSITION transition in TradePhase (candle backtest),
    but here the target is an absolute Rs amount and the trailing ratchet replaces the fixed T2 exit.

    String values match the internal literals used by both PaperPosition.phase and the
    simulate_paper() local variable, so no CSV / JSON output changes.
    """

    ACTIVE   = "ACTIVE"    # normal trade: tracking initial stop and profit target
    TRAILING = "TRAILING"  # target hit: stop locked, trailing ratchet engaged


class PaperOutcome(StrEnum):
    """Status / terminal result of a paper trade (PaperPosition.status and simulate_paper outcomes).

    Used by both the live PaperPosition and the bar-by-bar simulate_paper() backtest.
    String values match what is written to the paper journal CSV so existing files remain readable.

    Status graph (PaperPosition):
        OPEN ──► STOP_HIT        (option LTP ≤ stop_px)
             ──► TARGET_HIT      (target hit but signal weak; take the profit and exit)
             ──► TRAIL_STOP      (trailing stop level hit after TRAILING phase activated)
             ──► TRAIL_WEAK_EXIT (signal weakened during TRAILING; exit at locked level)
             ──► MARKET_CLOSE    (session end; exit at LTP or trail-stop, whichever is better)

    Backtest-only values (simulate_paper; PaperPosition is never in these states):
        NO_DATA   – not enough candle history to simulate
        NO_FILL   – entry limit not hit within fill_bars bars
    """

    OPEN            = "OPEN"
    NO_DATA         = "NO_DATA"
    NO_FILL         = "NO_FILL"
    STOP_HIT        = "STOP_HIT"
    TARGET_HIT      = "TARGET_HIT"
    TRAIL_STOP      = "TRAIL_STOP"
    TRAIL_WEAK_EXIT = "TRAIL_WEAK_EXIT"
    MARKET_CLOSE    = "MARKET_CLOSE"


class T1Latch(Enum):
    """Permanent latch tracking whether T1 has ever been crossed on a live signal (LiveSignal.t1_latch).

    Unlike LivePositionStatus (which can revert to FADED on signal loss), this latch is
    irreversible within a signal's lifetime.  It is used to activate the BREAKEVEN exit
    check in _update_status() even after a FADED → ACTIVE revival, so a position that
    has already booked half at T1 always moves the stop to entry when the premium falls
    back to the fill price.

    Transition:
        UNSEEN → LATCHED   when option_ltp first reaches or exceeds option["t1"]
        (no return: the latch never resets within a signal's lifetime)
    """

    UNSEEN  = auto()   # T1 price has not been crossed yet this signal
    LATCHED = auto()   # T1 was crossed; permanently set; BREAKEVEN check is now active


class FeedState(Enum):
    """Connection and health state of DhanFeed (ws_feed.py).

    Three internal primitives — _running, _connected, age_s() — combine to produce
    this single observable state.  Callers should use feed_state(stale_s) or the
    convenience method is_usable(stale_s) rather than assembling the condition inline.

    Transition graph:
        NOT_STARTED ──► CONNECTING   (start() called)
        CONNECTING  ──► LIVE         (WebSocket handshake succeeds, packet received within stale_s)
        LIVE        ──► STALE        (age_s() exceeds stale_s; still connected)
        STALE       ──► LIVE         (fresh packet received)
        LIVE/STALE  ──► CONNECTING   (connection dropped; reconnect loop running)
        CONNECTING  ──► STOPPED      (stop() called)
        LIVE/STALE  ──► STOPPED      (stop() called)
    """

    NOT_STARTED = auto()   # before start() is called; _thread is None
    CONNECTING  = auto()   # background thread running, WebSocket not yet established
    LIVE        = auto()   # connected and receiving packets within the stale threshold
    STALE       = auto()   # connected but no packet received within the stale threshold
    STOPPED     = auto()   # after stop() is called; _running is False


class PollMode(StrEnum):
    """Active quote-fetch mode in LiveEngine.poll() (live.py).

    LiveEngine starts in REST_FALLBACK and switches to WS_ACTIVE when the DhanFeed
    is usable (connected and not stale).  The mode is re-evaluated on every poll
    via poll() and stored on self._poll_mode so it can be observed in the status
    JSON and dashboard without reassembling the multi-part condition inline.

    Transition:
        REST_FALLBACK ──► WS_ACTIVE    (feed.is_usable() becomes True)
        WS_ACTIVE     ──► REST_FALLBACK (feed disconnects, stales, or is None)

    String values match the original "websocket" / "rest" literals written to
    live_state.json so existing dashboards and monitoring scripts are unchanged.
    """

    WS_ACTIVE     = "websocket"
    REST_FALLBACK = "rest"


class UTBotState(StrEnum):
    """UT Bot ATR trailing-stop direction (signals.py _ut_trailing_stop).

    The UT Bot computes a ratcheting ATR trailing stop.  Price relative to the stop
    determines whether the instrument is in a bull, bear, or flat (boundary) state.
    Previously encoded as two separate floats (ut_long, ut_short) in cand.feats;
    now a single three-state enum, stored as feats["ut_state"].

    Transition rule (signals.analyze, computed every bar):
        close > ut_xts[-1]  → BULL  (price above trailing stop; long bias)
        close < ut_xts[-1]  → BEAR  (price below trailing stop; short bias)
        close == ut_xts[-1] → FLAT  (exact boundary; rare on floating-point prices)

    gate_fails() checks:
        LONG side: requires BULL (or FLAT with benefit of doubt via legacy fallback)
        SHORT side: requires BEAR (or FLAT)

    Backward compatibility: feats["ut_long"] and feats["ut_state"] coexist in new
    pkl files.  gate_fails() prefers ut_state when present and falls back to the
    legacy ut_long / ut_short floats for pkl files produced before this change.
    """

    BULL = "BULL"   # price above ATR trailing stop → long bias
    BEAR = "BEAR"   # price below ATR trailing stop → short bias
    FLAT = "FLAT"   # price exactly on ATR trailing stop (boundary; rare)


class AuthRetryState(Enum):
    """State of the token-refresh retry loop in scanner.prepare_session.

    prepare_session() loops indefinitely until the Dhan API accepts the token or
    the trading session ends.  An integer counter tracks how many consecutive
    DhanAuthError failures have occurred.  This enum makes the notification policy
    explicit without leaving the semantics implicit in the numeric counter.

    Transition rule (counter → state):
        counter == 0                      → OK                (no failure yet)
        counter == 1                      → FIRST_FAILURE     (notify immediately)
        counter > 1, counter % N != 0    → SILENT_RETRY      (suppress duplicate notifications)
        counter > 1, counter % N == 0    → PERIODIC_REMINDER (re-notify every N failures)

    N = _AUTH_NOTIFY_PERIOD (10).  FIRST_FAILURE and PERIODIC_REMINDER both trigger
    a macOS notification; SILENT_RETRY does not.
    """

    OK                = auto()   # no auth failure yet this session
    FIRST_FAILURE     = auto()   # first failure; notify the user immediately
    SILENT_RETRY      = auto()   # retrying without notification (avoid spam)
    PERIODIC_REMINDER = auto()   # enough retries to send a periodic reminder


class PlanState(Enum):
    """Freshness state of a cached option plan in the scanner's per-(side, symbol) plan memory.

    Transition rule (scanner._plan_state / scanner.scan → attach inner function):
        memory has no entry for (side, symbol)   → EXPIRED  (new plan needed)
        now >= held["until"]                      → EXPIRED  (plan window has elapsed)
        now <  held["until"]                      → HELD     (reuse existing plan)

    When HELD: the original option contract, strike, and trade levels are reused so a
    re-selection of the same stock during the same time-stop window does not stack a
    second trade at a new strike.
    """

    HELD    = auto()   # plan is active; reuse original option and levels
    EXPIRED = auto()   # plan has elapsed or never existed; fetch a fresh one


class ExecutionQuality(StrEnum):
    """Execution quality label for a paper trade's entry or exit fill.

    Assigned at open (entry) and close (exit) time and written to the journal.
    Consumers may filter or flag trades by execution quality.

    States (priority order: best → worst):
        LIVE_BOOK_VALID       – bid/ask snapshot fresh and consistent; fill used ask (entry) or bid (exit)
        LIVE_BOOK_STALE       – quote exists but older than cfg.paper_max_quote_age_s at fill time
        BID_MISSING           – no bid available; exit used LTP as proxy
        ASK_MISSING           – no ask available; entry used LTP * 1.01 as proxy (from option_plan)
        CROSSED_BOOK          – bid > ask at the time of the quote (data error); fill questionable
        INSUFFICIENT_DEPTH    – bid/ask spread > cfg.opt_max_spread_pct (filtered upstream; shouldn't be seen)
        REST_FALLBACK         – quote came from REST poll, not from WebSocket (acceptable latency)
        LTP_ONLY              – only LTP available; bid/ask unknown; fill less reliable
        NO_EXECUTABLE_QUOTE   – could not determine a defensible fill price; trade flagged for review
    """

    LIVE_BOOK_VALID     = "LIVE_BOOK_VALID"
    LIVE_BOOK_STALE     = "LIVE_BOOK_STALE"
    BID_MISSING         = "BID_MISSING"
    ASK_MISSING         = "ASK_MISSING"
    CROSSED_BOOK        = "CROSSED_BOOK"
    INSUFFICIENT_DEPTH  = "INSUFFICIENT_DEPTH"
    REST_FALLBACK       = "REST_FALLBACK"
    LTP_ONLY            = "LTP_ONLY"
    NO_EXECUTABLE_QUOTE = "NO_EXECUTABLE_QUOTE"


class CooldownState(Enum):
    """Stop-cooldown state per (side, symbol) in PaperTrader (see _cooldown_state()).

    After a stop-out or trail-stop, re-entry for the same (side, symbol) is blocked for
    a fixed number of bars to prevent immediately jumping back into an option that just
    gapped through its stop.

    Transition:
        CLEAR   ──► COOLING  (stop-out or trail-stop occurs; cooldown timestamp set)
        COOLING ──► CLEAR    (now >= _stop_cooldown_until[key]; cooldown has expired)
    """

    CLEAR   = auto()   # no active cooldown; position may be re-entered
    COOLING = auto()   # stopped out recently; re-entry blocked until cooldown expires


class EntryState(StrEnum):
    """Lifecycle state of a paper-trade entry transaction (crash-safe entry protocol).

    The entry protocol ensures that signal consumption and position creation are
    recoverable after a process crash at any point in the sequence.

    State graph:
        PENDING  — entry attempt started; viability checks in progress
        RESERVED — entry checkpoint written atomically; signal_id about to be consumed
        COMMITTED — position in self.positions, signal consumed, paper_trades.json written
        REJECTED — entry failed a viability gate; signal NOT consumed; no position created

    After restart:
        RESERVED checkpoints with no matching committed trade → position is reconstructed
        COMMITTED checkpoints → cleaned up (already in state)
    """
    PENDING   = "PENDING"
    RESERVED  = "RESERVED"
    COMMITTED = "COMMITTED"
    REJECTED  = "REJECTED"


class EntryRejectionReason(StrEnum):
    """Explicit rejection reason recorded in the signal-level audit log (papertrader.py).

    Every paper-trade entry attempt is classified with one of these reasons.
    Dashboard / post-session analysis can filter by rejection reason.
    """
    SIGNAL_ALREADY_TRADED   = "SIGNAL_ALREADY_TRADED"    # signal_id already consumed this session
    MISSING_SIGNAL_ID       = "MISSING_SIGNAL_ID"         # signal has no stable signal_id (audit only)
    DUPLICATE_SIGNAL_EVENT  = "DUPLICATE_SIGNAL_EVENT"   # same event delivered twice
    SIGNAL_NOT_CONFIRMED    = "SIGNAL_NOT_CONFIRMED"      # streak < live_persist_polls
    SIGNAL_COOLDOWN         = "SIGNAL_COOLDOWN"           # time-based cooldown still active
    POSITION_ALREADY_OPEN   = "POSITION_ALREADY_OPEN"    # (side, symbol) already in open positions
    DAILY_LOSS_LIMIT        = "DAILY_LOSS_LIMIT"          # daily net P&L breached -Rs 5,000
    INSUFFICIENT_CAPITAL    = "INSUFFICIENT_CAPITAL"      # not enough available capital
    RISK_BUDGET_EXCEEDED    = "RISK_BUDGET_EXCEEDED"      # planned risk > Rs 1,000
    NET_RISK_BUDGET_EXCEEDED = "NET_RISK_BUDGET_EXCEEDED" # planned risk + estimated costs > Rs 1,000
    INVALID_OPTION          = "INVALID_OPTION"            # option below MIN_ENTRY_PX or other viability check
    STALE_QUOTE             = "STALE_QUOTE"               # quote age > paper_max_quote_age_s
    STOP_TOO_TIGHT          = "STOP_TOO_TIGHT"            # stop distance < MIN_STOP_PCT of premium
    ZERO_LOTS_AFFORDABLE    = "ZERO_LOTS_AFFORDABLE"      # index: premium_per_lot > index_position_budget_rs
    AFTER_LAST_ENTRY        = "AFTER_LAST_ENTRY"          # now > cfg.last_entry
    MAX_POSITIONS_REACHED   = "MAX_POSITIONS_REACHED"     # open_count >= max_positions
    AGGREGATE_RISK_CAP      = "AGGREGATE_RISK_CAP"        # would exceed paper_max_aggregate_risk_rs
    NO_OPT_QUALITY          = "NO_OPT_QUALITY"            # option quality UNKNOWN with known VWAP (require ABOVE_VWAP or SC_BLAST)
    ORDER_FLOW_REJECT       = "ORDER_FLOW_REJECT"         # order flow analysis: opposing bid/ask/delta/OI
    SIGNAL_CONSUMED         = "SIGNAL_CONSUMED"           # audit: trade opened, signal now consumed
    CHECKPOINT_RECOVERY     = "CHECKPOINT_RECOVERY"       # audit: position recovered from crash checkpoint


class BarAlignmentState(Enum):
    """Bar-alignment initialisation state of LiveEngine (read via LiveEngine.bar_alignment_state).

    LiveEngine.round_bar starts as None (UNINITIALIZED) and is set to the current 5-minute bar
    floor the first time background_refresh() detects a completed bar (TRACKING).  Once in
    TRACKING state, background_refresh() uses the bar floor to detect new 5-minute boundaries
    and trigger the candle refresh queue.
    """

    UNINITIALIZED = auto()   # round_bar is None; no bar boundary has been seen yet
    TRACKING      = auto()   # round_bar is set to a bar-floor Timestamp; detecting new bars


# ─── Phase 2: Signal Intelligence additions ─────────────────────────────────────


class DetailedRegimeState(StrEnum):
    """10-state detailed market regime (Phase 2 Signal Intelligence).

    Builds on RegimeState (4 states) by adding directional bias, session context,
    and special conditions.  RegimeState remains unchanged for backward compatibility
    with the backtester feature cache.

    Classification priority (first match wins):
        OPENING_RANGE   : n_bars < or_bars × 2  (before the opening range is established)
        COMPRESSION     : ATR_ratio < compress_thr  (maps RegimeState.COMPRESSION)
        HIGH_VOLATILITY : ATR_ratio > expand_thr × 1.5  (extreme volatility, data unreliable)
        EXPANSION       : ATR_ratio > expand_thr  (maps RegimeState.EXPANSION)
        STRONG_BULLISH  : composite > 60, ER > 0.40, ZLEMA_slope > 0
        STRONG_BEARISH  : composite < -60, ER > 0.40, ZLEMA_slope < 0
        WEAK_BULLISH    : composite > 20, 15 < ER ≤ 0.40 or moderate slope
        WEAK_BEARISH    : composite < -20, 0.15 < ER ≤ 0.40 or moderate slope
        SIDEWAYS        : |composite| ≤ 20, ER < 0.25  (range-bound, avoid)
        TREND           : fallback when ER and slope indicate directionality

    Stored in Candidate.feats["detailed_regime"] and LiveSignal.detailed_regime.
    Written to signal JSON output for dashboard display and audit trail.
    """

    STRONG_BULLISH      = "STRONG_BULLISH"       # high conviction uptrend
    STRONG_BEARISH      = "STRONG_BEARISH"       # high conviction downtrend
    WEAK_BULLISH        = "WEAK_BULLISH"         # uptrend losing strength or early
    WEAK_BEARISH        = "WEAK_BEARISH"         # downtrend losing strength or early
    SIDEWAYS            = "SIDEWAYS"             # range-bound, low efficiency
    COMPRESSION         = "COMPRESSION"          # ATR below threshold (from RegimeState.COMPRESSION)
    EXPANSION           = "EXPANSION"            # ATR above threshold (from RegimeState.EXPANSION)
    HIGH_VOLATILITY     = "HIGH_VOLATILITY"      # extreme ATR, unreliable signals
    OPENING_RANGE       = "OPENING_RANGE"        # before opening range established
    FAILED_BREAKOUT     = "FAILED_BREAKOUT"      # breakout rejected within session


class OpportunityType(StrEnum):
    """Type of setup that triggered the signal (Phase 2 Signal Intelligence).

    Each opportunity type has distinct entry characteristics, historical performance
    profiles, and invalidation conditions.  Stored on Candidate and LiveSignal.

    Detection rules (applied after regime classification, using existing feats):
        LIQUIDITY_SWEEP_REVERSAL  : bull/bear sweep in the last bar → strong reversal
        OPENING_RANGE_BREAKOUT    : n_bars ≤ or_bars × 2 and price above/below OR
        VWAP_RECLAIM              : vwap_dist crossed from negative to positive recently
        VWAP_REJECTION            : vwap_dist crossed from positive to negative recently
        VOLATILITY_EXPANSION      : regime == EXPANSION and momentum spike
        TREND_CONTINUATION        : regime == TREND and pullback then resume
        PULLBACK_CONTINUATION     : momentum dip then resumes with VWAP support
        FAILED_BREAKOUT_REVERSAL  : bear_sweep (for LONG) or bull_sweep (for SHORT)
        MOMENTUM_ACCELERATION     : momentum score > 70 and oi_score aligned
        UNCLASSIFIED              : none of the above specifically detected

    Signal reports should always include the opportunity type so a trader knows
    what kind of setup they are trading.
    """

    TREND_CONTINUATION        = "TREND_CONTINUATION"
    OPENING_RANGE_BREAKOUT    = "OPENING_RANGE_BREAKOUT"
    VWAP_RECLAIM              = "VWAP_RECLAIM"
    VWAP_REJECTION            = "VWAP_REJECTION"
    PULLBACK_CONTINUATION     = "PULLBACK_CONTINUATION"
    FAILED_BREAKOUT_REVERSAL  = "FAILED_BREAKOUT_REVERSAL"
    LIQUIDITY_SWEEP_REVERSAL  = "LIQUIDITY_SWEEP_REVERSAL"
    VOLATILITY_EXPANSION      = "VOLATILITY_EXPANSION"
    MOMENTUM_ACCELERATION     = "MOMENTUM_ACCELERATION"
    UNCLASSIFIED              = "UNCLASSIFIED"


class SignalSourceType(StrEnum):
    """Whether a signal uses a closed candle or a forming (incomplete) candle.

    The live engine generates FORMING_CANDLE signals in real time using the
    current incomplete 5-minute bar.  The candle scanner generates CLOSED_CANDLE
    signals after bar close.

    FORMING_CANDLE signals are provisional: the bar's final values may differ
    from intrabar readings.  They are confirmed by streak counters (live_persist_polls)
    but the underlying candle data is not yet final.

    CLOSED_CANDLE signals use bar-close data and are more reliable, but arrive
    5-7 minutes later.

    Stored in Candidate.source (candle scanner) and LiveSignal.source (live engine).
    """

    CLOSED_CANDLE  = "CLOSED_CANDLE"    # 5m closed candle scanner (scanner.py)
    FORMING_CANDLE = "FORMING_CANDLE"   # live engine using the incomplete forming bar


# ─── Infrastructure / operational state machines ────────────────────────────────


class BackoffState(Enum):
    """Reconnect backoff state of DhanFeed._connect_loop (ws_feed.py).

    Three states encoded in the _backoff_s float.  Transitions are driven by
    connection success (resets to INITIAL) and failure (doubles toward MAX_BACKOFF).

    Constants:
        _WS_BACKOFF_INITIAL_S = 2.0  — starting delay, also the reset value on success
        _WS_BACKOFF_MAX_S     = 60.0 — cap; backoff never exceeds this

    Transitions:
        INITIAL     ──► BACKING_OFF  (first connection failure in a session)
        BACKING_OFF ──► BACKING_OFF  (each additional failure doubles the delay, up to cap)
        BACKING_OFF ──► MAX_BACKOFF  (delay reaches _WS_BACKOFF_MAX_S)
        MAX_BACKOFF ──► INITIAL      (session reconnects successfully; delay resets)
        BACKING_OFF ──► INITIAL      (session reconnects successfully; delay resets)
    """

    INITIAL     = auto()   # backoff at 2 s (initial / just recovered)
    BACKING_OFF = auto()   # between initial and max; doubles on each failure
    MAX_BACKOFF = auto()   # at the 60-second cap; failures no longer increase the wait


class QuoteFreshnessState(Enum):
    """Per-instrument quote freshness derived from LiveEngine._last_valid_quote (live.py).

    Computed by LiveEngine._quote_freshness_state(sym, now) on each call.

    Transition:
        NEVER_RECEIVED ──► FRESH           (first valid quote received for the symbol)
        FRESH          ──► STALE           (age_s >= _QUOTE_STALE_S with no new quote)
        STALE          ──► FRESH           (new valid quote received)

    _QUOTE_STALE_S = 20.0 s (module constant in live.py).

    Used in LiveEngine.to_json() to build stale_syms / no_quote_syms for the feed
    health dashboard without repeating the two-part inline condition.
    """

    NEVER_RECEIVED = auto()   # no quote received for this symbol since engine started
    FRESH          = auto()   # quote received within _QUOTE_STALE_S seconds
    STALE          = auto()   # quote exists but is older than _QUOTE_STALE_S


class EmptyScanState(Enum):
    """Consecutive-empty-scan holiday detector in scanner.main (--auto mode).

    Transition:
        SCANNING_NORMALLY ──► HOLIDAY_SUSPECTED  (empty_scans reaches _HOLIDAY_SCAN_THRESHOLD)
        HOLIDAY_SUSPECTED  — scanner logs and exits; no return within the same process run

    The counter resets to 0 on any scan that returns usable data, so the state only
    becomes HOLIDAY_SUSPECTED when _HOLIDAY_SCAN_THRESHOLD (3) consecutive scans all
    return 0 usable instruments (typically an exchange holiday or data outage).

    _empty_scan_state(empty_scans) in scanner.py derives the state from the counter.
    """

    SCANNING_NORMALLY = auto()   # usable data received; counter below threshold
    HOLIDAY_SUSPECTED = auto()   # too many consecutive empty scans; scanner will exit


class PendingSignalState(Enum):
    """Lifecycle state of a qualifying-but-option-less signal in PaperTrader._pending.

    Signals that pass all quality gates but whose option plan has not yet been attached
    are held in _pending: dict[tuple, pd.Timestamp] with the first-seen timestamp.
    PaperTrader._pending_signal_state(key, now, active) derives the state on each
    _update_pending() tick.

    State graph (PaperTrader._update_pending):
        AWAITING_OPTION  — signal still active; option plan not yet delivered; keep waiting
        ENTERED          — option plan arrived; entry attempt made; slot removed
        TIMED_OUT        — waited longer than paper_pending_timeout_s; slot removed
        FADED_BEFORE_OPT — signal left active dict before option arrived; slot removed

    AWAITING_OPTION is the only state where the key stays in _pending.
    The other three states are transient and always result in removal from the dict.
    """

    AWAITING_OPTION   = auto()   # key is in _pending; option not yet attached
    ENTERED           = auto()   # option arrived; entry attempted; key removed
    TIMED_OUT         = auto()   # option never arrived in time; key removed
    FADED_BEFORE_OPT  = auto()   # signal faded before option arrived; key removed


# ─── Live Trading State Machines (Phase 2 — broker execution) ─────────────────


class LiveOrderState(StrEnum):
    """Full lifecycle of a single Dhan broker order.

    Transition graph:
        CREATED       ──► VALIDATING         (validation checks begin)
        VALIDATING    ──► PREPARED            (all pre-flight checks passed)
        VALIDATING    ──► FAILED              (a validation gate rejected the order)
        PREPARED      ──► SUBMITTING          (request being sent to Dhan API)
        SUBMITTING    ──► PENDING             (Dhan accepted; order in exchange queue)
        SUBMITTING    ──► SUBMISSION_UNKNOWN  (network timeout; outcome unknown)
        SUBMISSION_UNKNOWN ──► PENDING        (correlation-ID query confirms pending)
        SUBMISSION_UNKNOWN ──► FILLED         (correlation-ID query confirms filled)
        SUBMISSION_UNKNOWN ──► REJECTED       (correlation-ID query confirms rejected)
        SUBMISSION_UNKNOWN ──► FAILED         (cannot determine status after retries)
        PENDING       ──► PARTIALLY_FILLED    (some qty filled, rest pending)
        PENDING       ──► FILLED              (fully filled)
        PENDING       ──► CANCELLED           (cancel request accepted)
        PENDING       ──► REJECTED            (exchange rejected)
        PENDING       ──► EXPIRED             (validity expired)
        PENDING       ──► MODIFY_PENDING      (modify request submitted)
        PENDING       ──► CANCEL_PENDING      (cancel request submitted)
        MODIFY_PENDING ──► PENDING            (modify confirmed)
        MODIFY_PENDING ──► FILLED             (modified and filled)
        CANCEL_PENDING ──► CANCELLED          (cancel confirmed)
        CANCEL_PENDING ──► FILLED             (filled before cancel arrived)
        PARTIALLY_FILLED ──► FILLED           (remaining qty filled)
        PARTIALLY_FILLED ──► CANCELLED        (remaining qty cancelled)
        PARTIALLY_FILLED ──► CANCEL_PENDING   (cancel submitted for remainder)
        any active    ──► RECONCILIATION_REQUIRED  (state mismatch detected)
    """
    CREATED                 = "CREATED"
    VALIDATING              = "VALIDATING"
    PREPARED                = "PREPARED"
    SUBMITTING              = "SUBMITTING"
    SUBMISSION_UNKNOWN      = "SUBMISSION_UNKNOWN"
    PENDING                 = "PENDING"
    PARTIALLY_FILLED        = "PARTIALLY_FILLED"
    FILLED                  = "FILLED"
    MODIFY_PENDING          = "MODIFY_PENDING"
    CANCEL_PENDING          = "CANCEL_PENDING"
    CANCELLED               = "CANCELLED"
    REJECTED                = "REJECTED"
    EXPIRED                 = "EXPIRED"
    FAILED                  = "FAILED"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


class LiveTradeState(StrEnum):
    """Lifecycle of a live trade (one paper-to-live mirror event).

    Transition graph:
        PENDING_ENTRY    ──► OPEN               (entry order filled, qty > 0)
        PENDING_ENTRY    ──► FAILED             (entry rejected/cancelled/timed out)
        OPEN             ──► PARTIALLY_EXITED   (partial exit fill)
        OPEN             ──► EXIT_PENDING       (exit order submitted)
        PARTIALLY_EXITED ──► EXIT_PENDING       (additional exit order)
        PARTIALLY_EXITED ──► CLOSED             (all qty exited, broker confirms)
        EXIT_PENDING     ──► CLOSED             (exit order fully filled)
        EXIT_PENDING     ──► PARTIALLY_EXITED   (exit partially filled)
        any              ──► MANUAL_INTERVENTION_REQUIRED  (reconciliation failure)

    CLOSED is only set when broker confirms zero remaining net quantity.
    """
    PENDING_ENTRY                  = "PENDING_ENTRY"
    OPEN                           = "OPEN"
    PARTIALLY_EXITED               = "PARTIALLY_EXITED"
    EXIT_PENDING                   = "EXIT_PENDING"
    CLOSED                         = "CLOSED"
    FAILED                         = "FAILED"
    MANUAL_INTERVENTION_REQUIRED   = "MANUAL_INTERVENTION_REQUIRED"


class ReconciliationState(StrEnum):
    """State of a live trade's reconciliation against the broker.

    Transitions (live_reconciliation.py):
        NOT_CHECKED         ──► MATCHED             (broker confirms our records)
        NOT_CHECKED         ──► MISMATCHED          (broker data differs from internal)
        NOT_CHECKED         ──► BROKER_POSITION_UNKNOWN  (cannot fetch positions)
        NOT_CHECKED         ──► ORDER_UNKNOWN        (order not found at broker)
        MISMATCHED          ──► RESOLVED             (mismatch investigated and corrected)
        BROKER_POSITION_UNKNOWN ──► MATCHED          (later fetch succeeds)
        ORDER_UNKNOWN       ──► MATCHED              (order found in later query)
    """
    NOT_CHECKED             = "NOT_CHECKED"
    MATCHED                 = "MATCHED"
    MISMATCHED              = "MISMATCHED"
    BROKER_POSITION_UNKNOWN = "BROKER_POSITION_UNKNOWN"
    ORDER_UNKNOWN           = "ORDER_UNKNOWN"
    RESOLVED                = "RESOLVED"


class ReconciliationGateState(Enum):
    """Auto-resolving entry gate driven by periodic reconciliation in LiveTrader.

    Distinct from ReconciliationState (per-trade verification) and from
    LiveTradingStatus.RECONCILIATION_REQUIRED (a persistent manual-intervention status).
    This gate is an overlay that blocks new entries while keeping the primary status
    unchanged.  It clears automatically when the next reconciliation cycle passes.

    Stored as LiveTrader._recon_gate; replaces the implicit ``_reconciliation_blocked: bool``.

    Transition:
        CLEAR   ──► BLOCKED  (periodic reconciliation finds unresolved mismatches)
        BLOCKED ──► CLEAR    (later reconciliation cycle passes; gate auto-clears)
    """

    CLEAR   = auto()   # no unresolved issues; new live entries are allowed
    BLOCKED = auto()   # active mismatch; new entries blocked pending resolution


class ReconciliationRunState(Enum):
    """Run history of LiveReconciliation — prevents None-check business logic.

    LiveReconciliation._run_state starts as NEVER_RUN and is updated after each
    reconcile() call.  should_block_new_entries() uses this state instead of
    checking ``_last_result is None`` directly, making the startup-allow policy
    explicit.

    Transition:
        NEVER_RUN ──► PASSED  (first reconcile() call completes with result.ok == True)
        NEVER_RUN ──► FAILED  (first reconcile() call finds mismatches)
        PASSED    ──► FAILED  (later run finds mismatches)
        FAILED    ──► PASSED  (later run clears all issues)
    """

    NEVER_RUN = auto()   # reconcile() has never been called this session
    PASSED    = auto()   # last run completed with result.ok == True
    FAILED    = auto()   # last run found unresolved issues (result.ok == False)


class LiveTradingStatus(StrEnum):
    """Master status of the live trading subsystem.

    Transition graph (live_trader.py):
        DISABLED            ──► STARTING           (user enables via dashboard)
        STARTING            ──► ENABLED            (all pre-flight checks pass)
        STARTING            ──► DISABLED           (pre-flight check fails)
        ENABLED             ──► STOPPING           (user disables via dashboard)
        STOPPING            ──► DISABLED           (shutdown complete)
        ENABLED             ──► DEGRADED           (non-critical component failure)
        DEGRADED            ──► ENABLED            (component recovers)
        ENABLED             ──► EMERGENCY_STOP     (user triggers emergency stop)
        DEGRADED            ──► EMERGENCY_STOP     (user triggers emergency stop)
        ENABLED             ──► RECONCILIATION_REQUIRED  (reconciliation mismatch)
        EMERGENCY_STOP      ──► RECONCILIATION_REQUIRED  (after stop action)
        RECONCILIATION_REQUIRED ──► DISABLED       (after manual resolution)

    Default state after any restart: DISABLED.
    """
    DISABLED                 = "DISABLED"
    ENABLED                  = "ENABLED"
    STARTING                 = "STARTING"
    STOPPING                 = "STOPPING"
    DEGRADED                 = "DEGRADED"
    EMERGENCY_STOP           = "EMERGENCY_STOP"
    RECONCILIATION_REQUIRED  = "RECONCILIATION_REQUIRED"


class LiveRejectionReason(StrEnum):
    """Reason a paper trade was not mirrored to live execution.

    Every live trade rejection is logged with one of these reasons.
    Dashboard and audit trails can filter and report by rejection reason.
    """
    LIVE_TRADING_DISABLED          = "LIVE_TRADING_DISABLED"
    AUTH_FAILURE                   = "AUTH_FAILURE"
    MARKET_CLOSED                  = "MARKET_CLOSED"
    AFTER_ENTRY_CUTOFF             = "AFTER_ENTRY_CUTOFF"
    STALE_QUOTE                    = "STALE_QUOTE"
    EXCESSIVE_SPREAD               = "EXCESSIVE_SPREAD"
    INVALID_CONTRACT               = "INVALID_CONTRACT"
    LOT_SIZE_UNVERIFIED            = "LOT_SIZE_UNVERIFIED"
    ZERO_LOTS_AFFORDABLE           = "ZERO_LOTS_AFFORDABLE"
    INSUFFICIENT_CAPITAL           = "INSUFFICIENT_CAPITAL"
    INSUFFICIENT_MARGIN            = "INSUFFICIENT_MARGIN"
    RISK_BUDGET_EXCEEDED           = "RISK_BUDGET_EXCEEDED"
    DAILY_LOSS_LIMIT               = "DAILY_LOSS_LIMIT"
    MAX_POSITIONS_REACHED          = "MAX_POSITIONS_REACHED"
    AGGREGATE_RISK_CAP             = "AGGREGATE_RISK_CAP"
    DUPLICATE_PAPER_TRADE          = "DUPLICATE_PAPER_TRADE"
    POSITION_CONFLICT              = "POSITION_CONFLICT"
    RECONCILIATION_REQUIRED        = "RECONCILIATION_REQUIRED"
    EMERGENCY_STOP                 = "EMERGENCY_STOP"
    ORDER_SUBMISSION_FAILED        = "ORDER_SUBMISSION_FAILED"
    ORDER_REJECTED_BY_BROKER       = "ORDER_REJECTED_BY_BROKER"
    ORDER_TIMEOUT                  = "ORDER_TIMEOUT"
    PARTIAL_FILL_BELOW_MINIMUM     = "PARTIAL_FILL_BELOW_MINIMUM"
    SYSTEM_ERROR                   = "SYSTEM_ERROR"


# ─── Implicit → Explicit migration (Phase 3 infrastructure) ─────────────────────


class RestartRetryState(Enum):
    """State of the live-engine crash-recovery restart loop in scanner._run_live_engine.

    Mirrors AuthRetryState's notification policy (notify on first crash, suppress
    duplicates) but governs engine-level restarts rather than token-refresh retries.

    Transition rule (attempt counter → state):
        attempt == 1          → FIRST_ATTEMPT   (first crash; notify immediately)
        1 < attempt < max     → RETRYING        (subsequent crashes; suppress repeat alerts)
        attempt >= max        → EXHAUSTED       (all retries consumed; notify and give up)

    max_retries = 20 (_run_live_engine constant).
    """

    FIRST_ATTEMPT = auto()   # first crash this session; notify user
    RETRYING      = auto()   # subsequent crashes; exponential backoff, no extra notification
    EXHAUSTED     = auto()   # all retry attempts consumed; final notification then exit


class IndexWatchState(StrEnum):
    """Observable monitoring state of an index instrument in LiveEngine.index_watch.

    Set in evaluate_all() on each poll and stored as the "status" field of the
    index_watch dict (written to live_state.json and read by the dashboard).
    Replaces the five raw string literals previously written inline.

    Transition:
        WARMING_UP       — ctx is None; no candle context loaded yet for this symbol
        DATA_UNAVAILABLE — q is None; no quote received for this instrument this poll
        FILTER_REJECTED  — evaluate() returned fails; momentum / OI / composite gate failed
        NO_VALID_MOMENTUM — evaluate() returned a result with an empty fails list but ok=False
                            (edge case; e.g. activity just below the threshold)
        SIGNAL_ACTIVE    — all gates passed; signal qualifies for confirmation
    """

    WARMING_UP        = "WARMING_UP"
    DATA_UNAVAILABLE  = "DATA_UNAVAILABLE"
    FILTER_REJECTED   = "FILTER_REJECTED"
    NO_VALID_MOMENTUM = "NO_VALID_MOMENTUM"
    SIGNAL_ACTIVE     = "SIGNAL_ACTIVE"


class OptionPlanDropState(StrEnum):
    """Live option plan selection state per symbol in LiveEngine.

    Tracks whether the last option chain lookup for a symbol succeeded or produced
    no selectable strike.  Replaces the implicit presence/absence test on
    LiveEngine.dropped: dict[str, str].

    Transition:
        SELECTABLE → DROPPED    (attach_options(): pick_option returned None or chain failed)
        DROPPED    → SELECTABLE (_update_active(): self.dropped.pop() revives the signal
                                 when it re-enters the active dict after a fade)
    """

    SELECTABLE = "SELECTABLE"   # not in dropped; eligible for option chain lookup
    DROPPED    = "DROPPED"      # last lookup failed; skip until signal is revived


class ExpiryCacheState(Enum):
    """State of a per-underlying option expiry lookup in LiveEngine and scanner.scan.

    Both the live engine (self.expiries) and the candle scanner (local expiries dict)
    cache the nearest-expiry result so pick_expiry() is only called once per session
    per (underlying_id, segment) key.

    Transition:
        NOT_FETCHED → FOUND       (pick_expiry returns a valid expiry string)
        NOT_FETCHED → UNAVAILABLE (pick_expiry returns None; no suitable expiry this session)

    Both FOUND and UNAVAILABLE are permanent within a session — the expiry does not
    change mid-day, and a None result means no expiry qualifies; retrying wastes an
    API call.
    """

    NOT_FETCHED  = auto()   # expiry not yet queried; lookup will run on next access
    FOUND        = auto()   # a valid expiry was found and cached
    UNAVAILABLE  = auto()   # pick_expiry returned None; no suitable expiry; skip chain lookup


class FundDataState(Enum):
    """Freshness of the broker fund balance in LiveTrader._funds / _funds_refreshed_at.

    LiveTrader refreshes the fund balance every 60 s via get_fund_limits().  The
    combination of _funds (None vs FundLimits) and _funds_refreshed_at (None vs
    Timestamp) previously encoded three states implicitly; this enum names them.

    Transition:
        NEVER_LOADED → FRESH    (first successful get_fund_limits() call)
        FRESH        → STALE    (now − _funds_refreshed_at > 60 s)
        STALE        → FRESH    (_refresh_funds() succeeds)
        FRESH/STALE  → NEVER_LOADED  (should not happen in practice; _funds set to None
                                      only on startup)

    LiveTrader._fund_data_state(now) derives the state; on_poll() calls _refresh_funds
    when the state is not FRESH.
    """

    NEVER_LOADED = auto()   # _funds is None; no balance data ever fetched
    FRESH        = auto()   # balance loaded within the last 60 seconds
    STALE        = auto()   # balance data exists but is older than 60 seconds


class LogCooldownState(Enum):
    """Shared cooldown state for log-deduplication and notification gating.

    Used by two independent mechanisms that share the same timestamp-based suppression
    pattern:
      - PaperTrader._skip_suppressed: skip-log dedup per (side, symbol, reason_prefix);
        prevents the same PAPER SKIP message from flooding the log every poll.
      - LiveEngine.notified: macOS notification cooldown per (side, symbol);
        prevents repeat push notifications for the same active signal.

    Both mechanisms keep a dict mapping a composite key to the last-emitted epoch
    float (or Timestamp).  _skip_cooldown_state() / _notification_cooldown_state()
    derive this enum from those dicts.

    Transition:
        NEVER_EMITTED ──► COOLING   (message emitted for the first time)
        COOLING       ──► ELIGIBLE  (cooldown window has elapsed)
        ELIGIBLE      ──► COOLING   (message emitted again; new cooldown window starts)

    Both NEVER_EMITTED and ELIGIBLE permit the message through; COOLING suppresses it.
    """

    NEVER_EMITTED = auto()   # key not yet seen; message may be emitted freely
    ELIGIBLE      = auto()   # cooldown window has elapsed; message may be emitted
    COOLING       = auto()   # emitted recently; message is suppressed until window expires


# ─── TITAN 5m paper trading states ─────────────────────────────────────────────


class TitanMode(StrEnum):
    """TITAN paper trading mode.

    OFF     — TITAN engine is disabled; legacy behavior unchanged.
    REVIEW  — Scanner output only; no positions opened.
    PAPER   — Full paper trading with automatic CE/PE entries.
    """
    OFF    = "off"
    REVIEW = "review"
    PAPER  = "paper"


class TitanSetupStage(Enum):
    """Progress stages for a TITAN setup (maps to integer stage in expected_setups.jsonl).

    -1 = WAITING       — strong signal emitted; no follow-up bar yet
     0 = NO_BREAK      — follow-up bar(s) processed; price has not broken the level
     1 = BREAK_ONLY    — raw price break but initial quality filters failed
     2 = INITIAL_PASS  — initial filters (ATR, DMI, VWAP, 15m) passed
     3 = STATE_OPEN    — original TITAN position still open (stage 2 + titan state)
     4 = FOLLOWUP_QUAL — follow-up RVOL and location passed
     5 = ROOM_OK       — room >= 2R and stop distance OK
     6 = STRICT_PASS   — strict V2 risk estimate passed (highest stage)
    """
    WAITING       = -1
    NO_BREAK      =  0
    BREAK_ONLY    =  1
    INITIAL_PASS  =  2
    STATE_OPEN    =  3
    FOLLOWUP_QUAL =  4
    ROOM_OK       =  5
    STRICT_PASS   =  6


class TitanPaperState(StrEnum):
    """Lifecycle state of a TITAN paper position.

    PENDING      — setup confirmed; waiting for option quote.
    OPEN         — option position is open (paper fill executed).
    CLOSED       — position closed (target, stop, time, or forced).
    REJECTED     — setup passed V2 but option/risk gates blocked entry.
    SIGNAL_ONLY  — replay run without option data; signal-level result only.
    """
    PENDING     = "PENDING"
    OPEN        = "OPEN"
    PAPER_OPEN  = "PAPER_OPEN"   # alias for clarity in TITAN paper adapter
    CLOSED      = "CLOSED"
    REJECTED    = "REJECTED"
    SIGNAL_ONLY = "SIGNAL_ONLY"


class TitanRejectionReason(StrEnum):
    """Why a TITAN setup was not entered."""
    VWAP_DISTANCE     = "VWAP_DISTANCE"      # signal VWAP distance > 2.0 ATR
    RVOL_SIGNAL       = "RVOL_SIGNAL"        # signal RVOL < 1.5
    PRESSURE_SIGNAL   = "PRESSURE_SIGNAL"    # signal |pressure| < 0.3
    ATR_FILTER        = "ATR_FILTER"
    DMI_FILTER        = "DMI_FILTER"
    VWAP_FILTER       = "VWAP_FILTER"
    TREND15_FILTER    = "TREND15_FILTER"
    RVOL_CONFIRM      = "RVOL_CONFIRM"
    LOCATION_FILTER   = "LOCATION_FILTER"
    TITAN_POSITION    = "TITAN_POSITION"     # original TITAN position not open
    ROOM_INSUFFICIENT = "ROOM_INSUFFICIENT"
    STOP_TOO_WIDE     = "STOP_TOO_WIDE"
    REF_RISK_EXCEEDED = "REF_RISK_EXCEEDED"  # reference estimate > ₹1000
    RISK_BUDGET       = "RISK_BUDGET"        # actual net risk > ₹1000
    NO_CHAIN          = "NO_CHAIN"           # option chain unavailable
    NO_EXPIRY         = "NO_EXPIRY"
    NO_LIQUID_STRIKE  = "NO_LIQUID_STRIKE"
    STALE_QUOTE       = "STALE_QUOTE"
    DAILY_LIMIT       = "DAILY_LIMIT"
    MAX_POSITIONS     = "MAX_POSITIONS"
    TIME_GATE         = "TIME_GATE"
    COOLDOWN          = "COOLDOWN"
    WINDOW_EXPIRED    = "WINDOW_EXPIRED"     # T+2 also failed; window closed
    SIGNAL_ALREADY_CONSUMED = "SIGNAL_ALREADY_CONSUMED"  # setup already traded
    NO_OPTION_CHAIN   = "NO_OPTION_CHAIN"    # alias for NO_CHAIN (option chain unavailable)
    PORTFOLIO_LIMIT   = "PORTFOLIO_LIMIT"    # aggregate risk or position count exceeded

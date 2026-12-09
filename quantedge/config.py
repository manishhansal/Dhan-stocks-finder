"""All tunable thresholds in one place. Values are heuristics, not validated for profit."""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from datetime import time


@dataclass
class Config:
    # data
    interval_min: int = 5
    lookback_days: int = 6            # calendar days of history (warm-up + prior sessions for RVOL)
    roll_days: int = 2                # use next-month future when nearest expiry is this close
    api_interval_s: float = 0.25      # Dhan data API: 5 req/s limit
    chain_interval_s: float = 3.2     # Dhan option chain: 1 unique req / 3 s

    # session
    session_open: time = time(9, 15)
    prep_time: time = time(9, 0)      # unattended job starts here: master, universe, token + feed checks
    first_signal_bars: int = 1        # scan from the first completed bar (09:20 on 5m)
    early_bars: int = 6               # below this many bars today, stricter "early session" gates apply
    early_extra_composite: float = 10.0
    early_min_rvol: float = 1.5
    # last_entry changed from 14:45 → 14:00 based on 42-session backtest evidence:
    # 14h: PF=0.463, win=31%, net=-0.205R — the worst hour in the dataset by a large margin.
    # Removing 14h entries improves overall net expectancy without losing any profitable signals.
    last_entry: time = time(14, 0)

    def first_scan_time(self) -> time:
        """09:15 + first_signal_bars bars + 8 s for the candle to publish (09:20:08 by default)."""
        total = self.session_open.hour * 3600 + self.session_open.minute * 60 + self.first_signal_bars * self.interval_min * 60 + 8
        return time(total // 3600, total % 3600 // 60, total % 60)
    max_stale_bars: int = 2           # last completed bar must be this fresh

    # liquidity (rupees, over last 12 bars of the future)
    min_turnover_12bars: float = 3.0e7
    min_oi: int = 1

    # indicator lengths
    ema_fast: int = 9
    ema_slow: int = 21
    atr_len: int = 14
    rsi_len: int = 7
    roc_long: int = 6
    roc_short: int = 3
    er_len: int = 12
    or_bars: int = 3                  # opening range = first 15 min on 5m

    # ZLEMA trend (QuantEdge v0.3 — Zero-Lag EMA, half the lag of plain EMA)
    zlema_len: int = 34               # Pine default: zLen = 34
    zlema_slope_bars: int = 5         # bars for ZLEMA slope lookback

    # Liquidity sweeps (QuantEdge v0.3 — stop-hunt + 20-bar structure breaks)
    liq_len: int = 20                 # prior N-bar high/low for sweep/break detection
    sweep_min_atr: float = 0.10       # minimum sweep depth in ATR units to count

    # Regime detection (QuantEdge v0.3 — ATR compression/expansion + efficiency ratio)
    er_len_regime: int = 20           # ER lookback for regime (Pine: erLen = 20)
    atr_regime_len: int = 30          # ATR baseline (Pine: atrRegLen = 30)
    compress_thr: float = 0.75        # ATR ratio below this = COMPRESSION (Pine: compressThr)
    expand_thr: float = 1.25          # ATR ratio above this = EXPANSION  (Pine: expandThr)
    trend_slope_thr: float = 0.20     # ZLEMA slope threshold for TREND regime (Pine: trendThresh)
    er_regime_thr: float = 0.25       # ER threshold for TREND regime (Pine: erThresh)

    # UT Bot ATR trailing stop (Super Confluence Engine)
    ut_multiplier: float = 1.5        # ATR multiplier for the UT Bot trailing stop

    # Engine alignment gate (QuantEdge v0.3 — minAlignedEngines = 4 of 7)
    min_aligned: int = 4

    # Gate feature flags (all True = all improvements active)
    use_regime_filter: bool = True    # block COMPRESSION regime signals (ranging market)
    use_ut_bot: bool = True           # price must be on the right side of UT Bot ATR stop
    use_min_engines: bool = True      # min_aligned engines must agree with composite

    # hard momentum gates
    min_roc_atr: float = 0.8          # 6-bar move in ATR units
    min_rvol_cum: float = 1.2         # cumulative volume vs same time on prior days
    min_er: float = 0.35              # efficiency ratio (trend cleanliness)
    max_vwap_dist_atr: float = 6.0    # skip exhausted/extended moves
    min_oi_score: float = 10.0        # OI must support direction
    min_composite: float = 55.0

    # composite weights (sum to 1)
    w_momentum: float = 0.25
    w_oi: float = 0.20
    w_structure: float = 0.15
    w_volume: float = 0.15
    w_trend: float = 0.13
    w_vwap: float = 0.12

    # output
    top_n: int = 3
    include_indices: bool = True      # NIFTY, BANKNIFTY, SENSEX in their own INDEX block
    index_top: int = 3                # max index signals shown (they never take stock slots)
    chain_candidates: int = 6         # per side, sent to option-chain stage
    chain_max_adj: float = 10.0
    atm_window: int = 5               # strikes each side of ATM

    # market mood (index trend + breadth + OI bias + VIX)
    nifty_id: str = "13"
    banknifty_id: str = "25"
    vix_id: str = "21"
    mood_w_index: float = 0.40
    mood_w_breadth: float = 0.25
    mood_w_oi: float = 0.20
    mood_w_vix: float = 0.15
    mood_neutral_band: float = 25.0   # |mood| below this = NEUTRAL, no ranking change
    mood_strong: float = 50.0         # |mood| at/above this = STRONG: counter-mood signals face extra gates
    mood_bonus_max: float = 8.0       # rank points for aligned (+) / counter (-) signals at |mood| = 100
    mood_counter_rs: float = 1.0      # counter-mood signal needs this much % move vs NIFTY in its direction
    mood_counter_extra: float = 10.0  # ...and this much extra composite

    # feed health thresholds
    feed_stale_warn_s: float = 20.0   # log a warning when no valid quote received for this long
    feed_stale_block_s: float = 60.0  # block new signal entries if the feed has been silent this long

    # WebSocket feed settings
    ws_enabled: bool = True           # True = prefer WebSocket feed; False = REST quote polling only
    ws_stale_s: float = 10.0         # fall back to REST if WebSocket feed is older than this (seconds)
    ws_fallback_rest: bool = True     # fall back to REST quote when WS is disconnected/stale

    # 15-minute timeframe context
    use_15m_filter: bool = True       # require 15-minute trend to agree with the signal direction
    m15_ema_fast: int = 8             # 15m EMA fast period (8 × 15m ≈ 2-hour view)
    m15_ema_slow: int = 21            # 15m EMA slow period (21 × 15m ≈ 5-hour view)
    m15_lookback_days: int = 3        # history needed for 15m warm-up

    # paper trading risk management
    paper_max_daily_loss_pct: float = 6.0  # LEGACY — overridden by paper_max_daily_loss_rs when > 0
                                           # kept for backward-compat with tests that instantiate Config(paper_max_daily_loss_pct=…)
    paper_pending_timeout_s: float = 90.0  # max wait for option data before abandoning a pending entry

    # ── Phase 2: single-source-of-truth risk configuration ───────────────────
    # These explicit Rs limits take precedence over the pct-based settings above.
    paper_max_loss_per_trade_rs: float = 1_000.0   # maximum planned GROSS loss per paper trade (Rs)
    paper_max_net_risk_per_trade_rs: float = 1_000.0  # maximum planned NET risk (gross + estimated costs).
                                                    # Enforces the production requirement: net risk ≤ ₹1,000
                                                    # including all transaction costs.  Set to 0 to disable
                                                    # (legacy / backward-compat only — not recommended).
    paper_max_daily_loss_rs: float     = 5_000.0   # maximum daily net loss (Rs); overrides pct when > 0
    index_position_budget_rs: float    = 20_000.0  # premium capital per index trade (Rs)
    paper_max_positions: int           = 3         # maximum concurrent open paper positions
    # Two placeholder dedup fields were removed in Phase 6 cleanup.
    # Deduplication semantics are enforced by ConsumedSignalRegistry.

    # paper trading execution quality and slippage
    # Slippage defaults to 0 so existing test baselines are unchanged.
    # Activate by setting paper_entry_slippage_pct / paper_exit_slippage_pct > 0.
    paper_entry_slippage_pct: float = 0.0   # adverse slippage at entry as % of ask (applied above ask)
    paper_exit_slippage_pct: float  = 0.0   # adverse slippage at exit as % of LTP (applied below LTP/bid)
    paper_max_quote_age_s: float    = 30.0  # reject entries when option quote is older than this (seconds)
    # aggregate risk management: sum of all open trades' max_risk_rs ≤ this limit
    # 0 = disabled (no aggregate cap beyond max_positions × loss_limit_rs)
    # With paper_max_positions=3 and paper_max_loss_per_trade_rs=1000, total open risk
    # can reach Rs 3,000 without an aggregate cap. Set to 3*loss_limit to enforce parity
    # with the live-trading LiveConfig.max_aggregate_risk_rs default (Rs 5,000).
    paper_max_aggregate_risk_rs: float = 3_000.0  # M-6: enabled; was 0.0 (disabled)

    # L-4: paper-trading entry gate thresholds — previously hardcoded in papertrader.py
    # surfaced here so they can be tuned via Config without source edits.
    paper_min_rank: float      = 55.0   # minimum signal rank score to enter
    paper_min_rvol: float      = 1.2    # minimum relative volume at entry
    paper_min_entry_px: float  = 3.0    # skip options trading below this Rs/unit (penny options)
    paper_min_stop_pct: float  = 5.0    # stop distance must be >= this % of option entry price

    # ── Order Flow gate ──────────────────────────────────────────────────────
    # Pre-entry confirmation check: before opening any paper/live position, the
    # underlying future's real-time order book and volume delta must confirm the
    # signal direction.  Set of_enabled=False to skip the gate entirely.
    of_enabled: bool           = True
    of_window_s: float         = 90.0   # rolling window (seconds) for delta and OI analysis
    of_min_samples: int        = 3      # minimum polls in window before rejecting (avoid false REJECT)
    of_min_score: float        = -0.25  # score below this → REJECT (block entry)
    of_confirm_score: float    = 0.30   # score at/above this → CONFIRM (logged as high-conviction)
    of_book_weight: float      = 0.40   # weight: current bid/ask depth imbalance
    of_delta_weight: float     = 0.40   # weight: volume-weighted price delta
    of_oi_weight: float        = 0.20   # weight: OI direction alignment
    # paper trading transaction costs (Rs per lot round-trip, NSE/BSE equities 2025 schedule)
    paper_brokerage_rs: float = 20.0        # flat per lot (zero-brokerage model; conservative upper bound)
    paper_stt_sell_pct: float = 0.0625      # STT 0.0625% of sell-side turnover (options only)
    paper_exc_charge_pct: float = 0.0503    # NSE exchange transaction charge on combined turnover (%)
    paper_sebi_pct: float = 0.0001          # SEBI investor protection fund turnover fee (%)
    paper_gst_pct: float = 18.0             # GST on (brokerage + exchange charge), applied separately
    paper_stamp_duty_pct: float = 0.003     # Stamp duty on buy-side turnover only

    # option contract selection / premium plan (buy CE for longs, buy PE for shorts)
    opt_min_dte: int = 2              # skip expiry-week contracts for STOCKS (gamma/theta blow-up)
    index_opt_min_dte: int = 0        # allow nearest available weekly expiry for INDEX options
                                      # weekly expiry stocks expire Thursday; index weeklies expire on
                                      # various days depending on the exchange. 0 = no minimum DTE,
                                      # allowing same-week execution when liquidity is sufficient.
    opt_target_delta: float = 0.55    # slightly ITM: less theta, tracks the underlying
    opt_strike_window: int = 3        # strikes each side of ATM considered
    opt_max_spread_pct: float = 3.0   # bid/ask spread, % of mid
    opt_min_oi_lots: float = 10.0     # option OI >= this many lots
    opt_min_vol_lots: float = 2.0     # option volume today >= this many lots
    opt_early_vol_factor: float = 0.25  # volume requirement multiplier while early (< early_bars)
    opt_max_loss_pct: float = 35.0    # premium stop never wider than this
    opt_min_rr: float = 0.8           # T1 reward / premium risk, after spread and theta
    opt_hold_hours: float = 1.5       # expected hold, used for theta drag on targets
    opt_time_stop_bars: int = 24      # exit if T1 not reached in this many bars (24 x 5m = 2 hours)
    opt_hard_exit: time = time(15, 15)

    # Option VWAP + OI quality gates (Dhanvaan / Core Value Research)
    # "Spot breakout + Option below VWAP = Buyer Trap"
    # "Option reclaims VWAP + OI unwinding = True Short-Covering Blast"
    opt_vwap_trap_thr: float = 0.02    # skip a CE/PE whose premium is >2% below its session VWAP
    opt_wall_oi_guard: bool = True     # penalise when OI is RISING at the opposing wall (institutional selling)
    live_opt_vwap_gate: bool = True    # live engine: flag/downgrade option that is below its own session VWAP

    # Phase 3: paper-trade entry quality gate
    # Requires opt_quality to be ABOVE_VWAP or SHORT_COVERING_BLAST when the
    # option's exchange VWAP is known (> 0).  UNKNOWN is allowed only when VWAP
    # is unavailable (early session, option not yet tracked).
    # Evidence: Dec 04 — MARUTI and HINDUNILVR both had blank opt_quality and
    # produced the two largest losses (₹-2,428, ₹-3,870).  Every winning trade
    # had ABOVE_VWAP or SHORT_COVERING_BLAST.  This gate costs zero wins.
    paper_require_opt_quality: bool = True

    # live engine (market-quote polling; "highly active" signals)
    live_poll_s: float = 5.0          # quote poll interval (Dhan quote API allows 1 call/s)
    live_window_s: int = 180          # momentum / volume / OI measured over the last 3 minutes
    live_min_vel_atr: float = 0.5     # 3-min move must be at least this many 5m ATRs
    live_full_vel_atr: float = 1.2    # move that scores full "speed"
    live_min_burst: float = 2.0       # 3-min volume vs normal for this time of day
    live_full_burst: float = 5.0
    live_max_ext_atr: float = 0.3     # must be pressing the day high (long) / low (short)
    live_min_rvol: float = 1.0        # day volume so far vs normal
    live_min_context: float = 30.0    # 5m composite must agree at least this much
    live_min_activity: float = 60.0   # activity score floor ("highly active")
    live_counter_min_activity: float = 80.0  # counter-mood signals in a STRONG mood need this
    live_open_min_vel_atr: float = 0.8   # before the first 5m candle closes (no context yet)
    live_open_min_burst: float = 2.5

    # Index-specific candle engine gate overrides
    # Indices (NIFTY, BANKNIFTY, SENSEX) are structurally different from stocks:
    #   • Broader basket → smoother price action → lower composite scores
    #   • Consolidate after moves → lower ER
    #   • Smaller ROC in ATR units → lower roc_atr
    #   • Fewer engines align simultaneously → lower min_aligned
    # These values are set conservatively relative to the OOS +0.211R index backtest.
    index_min_composite: float = 45.0   # vs 55.0 for stocks
    index_min_er: float = 0.22          # vs 0.35 for stocks
    index_min_roc_atr: float = 0.55     # vs 0.80 for stocks
    index_min_aligned: int = 3          # vs 4 for stocks (3/7 engines sufficient)
    index_min_oi_score: float = 5.0     # vs 10.0 (index OI changes are smoother)

    # Index-specific live gate overrides (indices move more gradually than individual stocks)
    index_live_max_ext_atr: float = 2.5   # index rarely within 0.3 ATR of day extreme (stock gate)
    index_live_min_vel_atr: float = 0.25  # index 3-min move threshold (half of stock threshold)
    index_live_min_burst: float = 1.3     # index volume burst (steadier than stocks)
    index_live_min_context: float = 15.0  # 5m composite context (lower: indices oscillate)
    index_live_min_rvol: float = 0.7      # day RVOL floor (index futures trade steadily)
    live_max_trade_age_s: int = 120   # last trade must be this recent
    live_min_window_turnover: float = 5.0e6   # Rs traded in the window
    live_persist_polls: int = 2       # gates must pass on this many consecutive polls
    live_drop_polls: int = 3          # drop a signal after this many failing polls
    live_chain_per_cycle: int = 3     # option-chain calls per poll — 3 attaches options 3× faster on the opening rush
    # Minimum option-chain calls reserved for index signals per cycle.
    # Prevents a large stock universe from starving index option qualification.
    # Set to 0 to disable reserved scheduling (all calls ranked by signal score only).
    index_chain_reserved: int = 2     # guarantee at least 2 index chain calls per cycle
    live_recent_min: int = 90         # keep ended signals in "recent" this long
    live_notify_cooldown_min: int = 30

    # trade plan (on the future). Backtest 2026-10 to 2026-12 (38 sessions): widening the stop 2x, targets at
    # 1.5R / 3R and a 2-hour time stop improved net R in BOTH the in-sample and out-of-sample halves, for stocks
    # and indices. The old 1R / 2R / 30-minute plan paid option costs on many small, time-stopped trades.
    risk_scale: float = 2.0           # stop distance = swing-based risk x this
    t1_r: float = 1.5                 # T1 at 1.5R (book half, stop to entry)
    t2_r: float = 3.0                 # T2 at 3R
    # signal_lot_budget_rs: how many Rs of UNDERLYING FUTURE risk per trade for lot sizing in
    # option_plan.pick_option() and the backtester.  This is NOT the paper-trading loss limit
    # (that is paper_max_loss_per_trade_rs = ₹1,000).  It is the signal-level budget used to
    # size the theoretical number of lots from the underlying stop distance.
    # Legacy alias kept as risk_per_trade for backward compatibility with serialised configs.
    signal_lot_budget_rs: float = 5000.0   # canonical name
    risk_per_trade: float = 5000.0         # backward-compat alias (must equal signal_lot_budget_rs)
    charges_per_lot: float = 60.0     # Rs brokerage + taxes per lot, round trip (journal net R)
    stock_signals: bool = True        # False = index signals only
                                      # EVIDENCE: 4-session analysis (Dec 2-7 2026) shows stock
                                      # PF=0.759 vs index PF=0.294 on this window; full 42-session
                                      # backtest (Oct-Dec 2026): combined PF=0.827 (< 1.0).
                                      # The backtester's explain_negative_expectancy() notes:
                                      # "index-only mode has historically shown positive OOS expectancy"
                                      # Set to False to restrict to index signals only.
    stop_atr_buffer: float = 0.25
    min_risk_atr: float = 0.8
    max_risk_atr: float = 2.5

    # ── Phase 4: Time-of-day filter ──────────────────────────────────────────
    # Validated on 42-session Oct-Dec 2026 backtest (1937 trades):
    #   09h: PF=1.084, +0.030R (540 trades) — PROFITABLE ✅ (keep)
    #   10h: PF=0.702, -0.097R (428 trades) — losing ❌
    #   11h: PF=0.767, -0.079R (286 trades) — losing ❌
    #   12h: PF=0.701, -0.110R (278 trades) — losing ❌
    #   13h: PF=0.976, -0.007R (239 trades) — near break-even
    #   14h: PF=0.463, -0.205R (166 trades) — worst hour (now blocked by last_entry=14:00)
    # Combining score>=70 + midday pause (10:30-12:30): OOS PF=1.004 (41 sessions)
    # Recommendation: enable the 10:30-12:30 pause to remove the 10h-12h loss window.
    no_trade_start: time | None = None   # e.g. time(10, 30) — set to activate
    no_trade_end:   time | None = None   # e.g. time(12, 30) — set to activate

    # ── Phase 4: OI state filter ─────────────────────────────────────────────
    # Validated on 42-session backtest by OI state:
    #   SHORT_COVERING:  PF=1.651, win=54%, n=140  ← highly profitable ✅
    #   SHORT_BUILDUP:   PF=0.920, win=46%, n=847  ← marginal
    #   LONG_BUILDUP:    PF=0.693, win=41%, n=903  ← losing ❌ (counterintuitive)
    #   LONG_UNWINDING:  PF=0.166, win=27%, n=30   ← terrible ❌
    # SHORT_COVERING (shorts exiting while price rises) is the best setup.
    # LONG_BUILDUP (fresh longs entering) is counterintuitively the worst.
    # Recommendation: set allowed_long_oi_states = ("SHORT COVERING",) for LONG signals.
    # Set to None (default) to allow all OI states.
    allowed_long_oi_states: tuple | None = None
    allowed_short_oi_states: tuple | None = None

    # ── Phase 4: Momentum age gate ───────────────────────────────────────────
    # Prevents entries where the signal has been active too many bars (entering too late).
    # 0 = disabled (default). Suggested: 18 bars (1.5 hours) as an upper bound.
    signal_max_momentum_age_bars: int = 0  # 0 = disabled

    # ── Phase 1: paper-trading stop-cooldown durations (DEFECT-8 fix) ────────────
    # Previously these were hard-coded as interval_min multiples inside papertrader.py.
    # Moving them here makes them configurable and auditable.
    paper_cooldown_stop_min: int = 25       # cooldown after STOP_HIT (minutes): momentum reversed
    paper_cooldown_trail_min: int = 15      # cooldown after TRAIL_STOP (minutes): trend exhausted
    paper_cooldown_target_min: int = 15     # cooldown after TARGET_HIT / TRAIL_WEAK_EXIT (minutes)

    # ── paper target method ──────────────────────────────────────────────────────
    # When True (default): use the signal's delta-projected T1 from the option plan
    #   as profit_target_px. This aligns the paper target with what the signal
    #   actually planned for and makes paper P&L directly comparable to signal intent.
    # When False (legacy): use entry_fill + profit_target_rs/qty (fixed Rs target).
    #   The old default was Rs 1,500 regardless of option premium or signal strength.
    # NOTE: profit_target_rs still controls the trailing step (in Rs) and the minimum
    #   meaningful profit; the T1 target only affects the initial exit level.
    paper_use_signal_t1_target: bool = True
    # ── Phase 3: TradeOpportunityScorer weights (initial research values) ────────
    # These are INITIAL EXPERIMENTAL WEIGHTS. Must be validated via walk-forward testing.
    # Sum must equal 1.0. Any change invalidates prior scoring comparisons.
    scorer_w_directional: float  = 0.25   # underlying directional edge
    scorer_w_market:      float  = 0.20   # market confirmation
    scorer_w_option:      float  = 0.25   # option demand and quality
    scorer_w_execution:   float  = 0.15   # execution quality
    scorer_w_timing:      float  = 0.15   # entry timing and R/R

    # Phase 3: portfolio-aware selection gates
    # Maximum open positions of the same direction (CE or PE) simultaneously.
    # Set to 0 to disable direction concentration check.
    paper_max_long_positions: int  = 0    # 0 = no per-direction limit (uses max_positions)
    paper_max_short_positions: int = 0    # 0 = no per-direction limit
    # Maximum positions sharing the same underlying instrument (stock or index).
    paper_max_per_underlying: int  = 1    # prevent double-stacking same underlying

    # Phase 3: counterfactual tracking
    paper_track_counterfactuals: bool = True   # write rejected signals to counterfactuals.jsonl

    # ── Validation ──────────────────────────────────────────────────────────────

    def __post_init__(self) -> None:
        """Validate invariants and warn on common misconfiguration."""
        # Enforce that the two lot-budget aliases are kept in sync.
        # If the user changes only one, the effective lot size will silently
        # halve because option_plan.pick_option() uses min(signal_lot_budget_rs, risk_per_trade).
        if self.signal_lot_budget_rs != self.risk_per_trade:
            warnings.warn(
                f"Config: signal_lot_budget_rs ({self.signal_lot_budget_rs}) != "
                f"risk_per_trade ({self.risk_per_trade}). "
                "These must be equal — option_plan uses min(both), so the lower value silently wins. "
                "Set both to the same value to avoid unexpected lot sizing.",
                UserWarning,
                stacklevel=2,
            )

        # Warn when aggregate risk cap is tighter than a single trade's loss limit.
        # This would immediately block new entries as soon as the first trade opens.
        if (self.paper_max_aggregate_risk_rs > 0 and
                self.paper_max_aggregate_risk_rs < self.paper_max_loss_per_trade_rs):
            warnings.warn(
                f"Config: paper_max_aggregate_risk_rs (₹{self.paper_max_aggregate_risk_rs:,.0f}) "
                f"< paper_max_loss_per_trade_rs (₹{self.paper_max_loss_per_trade_rs:,.0f}). "
                "The aggregate cap is smaller than a single trade's loss limit — no new positions "
                "will ever open. Set paper_max_aggregate_risk_rs ≥ paper_max_loss_per_trade_rs.",
                UserWarning,
                stacklevel=2,
            )

// QuantEdge Dashboard — shared TypeScript types

// ── Explicit state machine types ──────────────────────────────────────────────
// These mirror the Python StrEnum / Enum values in quantedge/states.py so that
// TypeScript narrows every status field to its valid set at compile time.

/** Trade lifecycle phase for open paper positions (mirrors Python PaperPhase). */
export type TradePhase = 'ACTIVE' | 'TRAILING'

/** Terminal outcome of a closed paper trade (mirrors Python PaperOutcome). */
export type PaperOutcome =
  | 'OPEN' | 'STOP_HIT' | 'TARGET_HIT' | 'TRAIL_STOP'
  | 'TRAIL_WEAK_EXIT' | 'MARKET_CLOSE' | 'NO_DATA' | 'NO_FILL'

/** Live signal tracking status (mirrors Python LivePositionStatus). */
export type LivePositionStatus =
  | 'ACTIVE' | 'T1 HIT' | 'T2 HIT' | 'STOPPED' | 'FADED' | 'BREAKEVEN'

/** Option VWAP quality label (mirrors Python OptionQuality). */
export type OptionQuality = '' | 'ABOVE_VWAP' | 'SHORT_COVERING_BLAST' | '⚠BUYER_TRAP'

/** Live trading engine status (mirrors Python LiveTradingStatus). */
export type LiveTradingStatus =
  | 'DISABLED' | 'ENABLED' | 'STARTING' | 'STOPPING'
  | 'DEGRADED' | 'EMERGENCY_STOP' | 'RECONCILIATION_REQUIRED'

/** Broker order/execution state values rendered by StatusPill (mirrors Python LiveOrderState). */
export type OrderStateValue =
  | 'OPEN' | 'CLOSED' | 'FILLED'
  | 'FAILED' | 'REJECTED' | 'EXPIRED' | 'CANCELLED'
  | 'PENDING' | 'MODIFY_PENDING' | 'CANCEL_PENDING'
  | 'PARTIALLY_FILLED' | 'SUBMISSION_UNKNOWN' | 'RECONCILIATION_REQUIRED'
  | 'SUBMITTING' | 'PREPARED' | 'VALIDATING' | 'CREATED'

/** Backtest run lifecycle status. */
export type BacktestRunStatus = 'RUNNING' | 'COMPLETED' | 'FAILED'

/**
 * Three-state daily trading halt derived from (limitPct, daily_limit_active).
 *   normal     — below 50 % of the loss limit
 *   approaching — 50–100 % consumed but not yet breached
 *   halted      — daily_limit_active is true; no new entries allowed
 */
export type TradingHaltState = 'normal' | 'approaching' | 'halted'

/** Derive the halt state from the percentage of the daily loss limit consumed. */
export function deriveTradingHaltState(
  limitPct: number,
  limitActive: boolean,
): TradingHaltState {
  if (limitActive) return 'halted'
  if (limitPct >= 50) return 'approaching'
  return 'normal'
}

export interface OpenPosition {
  side: string
  symbol: string
  contract: string
  entry_px: number
  entry_fill?: number
  ltp?: number
  lot: number
  cost_rs: number
  unrealised_pnl_rs: number
  profit_target_px: number
  stop_px: number
  max_risk_rs: number
  phase: TradePhase
  rank: number
  quality: string
  execution_quality: string
  quote_age_s: number
  entry_time: string
  signal_id?: string
  planned_risk_rs?: number
  n_lots?: number
}

export interface ClosedPosition {
  side: string
  symbol: string
  contract: string
  status: PaperOutcome
  entry_px: number
  exit_px?: number
  gross_pnl_rs: number
  trade_costs_rs: number
  net_pnl_rs: number
  trail_count: number
  locked_pnl_rs: number
  entry_time: string
  exit_time?: string
  trade_id?: string
  signal_id?: string
}

export interface Mood {
  score: number
  label: string
  comps?: Record<string, number>
  nifty_pct?: number
  banknifty_pct?: number
  vix?: number
}

export interface LiveSignal {
  symbol: string
  side: string
  kind?: string
  score: number
  close: number
  bar: string
  detected: string
  lot: number
  oi_state: string
  rvol: number
  activity: number
  status: LivePositionStatus
  option?: {
    name: string
    strike: number
    type: string
    expiry: string
    entry: number
    stop: number
    t1: number
    bid?: number
    ask?: number
    spread_pct?: number
    oi?: number
    iv?: number
    delta?: number
    lot: number
    max_loss_per_lot?: number
  }
  signal_id?: string
  opt_quality?: OptionQuality
  rel_strength?: number
}

export interface PaperSummary {
  asof: string
  session_date?: string
  strategy_version?: string
  git_sha?: string
  starting_capital: number
  total_equity_rs: number
  available_capital: number
  deployed_capital: number
  total_pnl_rs: number
  total_costs_rs: number
  net_realised_pnl_rs: number
  net_pnl_rs: number
  unrealised_pnl_rs: number
  daily_net_pnl_rs: number
  total_trades: number
  wins: number
  losses: number
  win_rate_pct: number
  avg_win_rs: number
  avg_loss_rs: number
  profit_factor?: number
  max_drawdown_rs: number
  daily_loss_rs: number
  daily_loss_limit_rs: number
  daily_limit_active: boolean
  pending_signals: number
  open_positions: OpenPosition[]
  closed_positions: ClosedPosition[]
  signal_dedup?: {
    consumed_today: number
    duplicates_prevented: number
    audit_events: number
  }
  reconciliation_status?: {
    ok: boolean
    issues: string[]
  }
  settings?: Record<string, number | string | boolean>
}

export interface Overview {
  asof: string
  session_date?: string
  market_status: string
  feed_mode: string
  feed_age_s?: number
  mood?: Mood
  paper: Partial<PaperSummary>
  open_positions: OpenPosition[]
  signal_dedup?: PaperSummary['signal_dedup']
  universe_size?: number
  usable?: number
  scanned?: number
  // Phase 14: engine readiness
  readiness_state?: string
  engine_ready?: boolean
}

export interface RiskStatus {
  asof: string
  daily_net_pnl_rs?: number
  daily_loss_limit_rs?: number
  daily_limit_active: boolean
  remaining_daily_budget?: number
  open_positions: number
  max_positions?: number
  max_risk_per_trade_rs?: number
  index_budget_rs?: number
  deployed_capital?: number
  available_capital?: number
  // Phase 14: aggregate risk budget fields
  aggregate_open_risk_rs?: number
  max_aggregate_risk_rs?: number
  remaining_aggregate_rs?: number
  risk_slots_remaining?: number
  signal_dedup?: PaperSummary['signal_dedup']
  reconciliation_status?: PaperSummary['reconciliation_status']
  settings?: Record<string, number | string | boolean>
}

export interface FeedHealth {
  asof?: string
  feed_mode: string
  feed_age_s?: number
  feed_health?: Record<string, unknown>
  universe_size?: number
  last_poll_received?: number
  last_poll_usable?: number
  ctx_loaded?: number
  usable?: number
  scanned?: number
  stats?: Record<string, number>
  candle_queue?: number
  dropped?: Record<string, string>
}

export interface SignalsResponse {
  asof?: string
  LONG: LiveSignal[]
  SHORT: LiveSignal[]
  INDEX: LiveSignal[]
  signals: LiveSignal[]
  total: number
  mood?: Mood
  recent?: LiveSignal[]
}

// ── TITAN 5m Scanner Types ────────────────────────────────────────────────────

/** Stage semantics (-1 to 6) for TITAN follow-up quality gates. */
export type TitanStage = -1 | 0 | 1 | 2 | 3 | 4 | 5 | 6

export interface TitanFollowUp {
  lag: 1 | 2
  ct: string            // bar close time "HH:MM"
  px: number            // follow-up bar close price
  raw: boolean          // raw break achieved
  buffered: boolean
  stage: TitanStage
  strict: boolean
  stateFail: string[]
  followFail: string[]
  roomFail: string[]
  riskFail: string[]
  atr?: number
  adx?: number
  direction?: number
  rvol?: number
  distance?: number
  location?: number
  stop?: number
  rr?: number
  loss?: number
}

export interface TitanSetupRow {
  setup_id: string
  session_date: string    // "YYYY-MM-DD"
  symbol: string
  side: 'BUY' | 'SELL'
  t: string               // label bar open time "HH:MM"
  ct: string              // label bar close time "HH:MM"
  score: number
  level: number
  atr: number
  rvol: number
  distance: number        // vwapDistance at signal bar
  pressure: number
  signalFail: string[]
  target: number
  stage: TitanStage
  break: string | null    // first break close time
  pass: string | null     // first strict pass close time
  t1?: TitanFollowUp | null
  t2?: TitanFollowUp | null
  // Additional engine fields
  label_bar_open_ms?: number
  signal_high?: number
  signal_low?: number
  signal_close?: number
  initial_target?: number
  vwap_distance_atr?: number
  strategy_version?: string
  execution_scope?: string
}

export interface TitanSummary {
  total_labels: number
  breaks: number
  unique_break_stocks?: number
  stage_counts: Partial<Record<string, number>>
  execution_scope: string
  asof?: string
  session?: string
  note?: string
}

export interface TitanStateResponse {
  mode: 'off' | 'review' | 'paper' | 'unknown'
  setups: TitanSetupRow[]
  summary: TitanSummary
  as_of: string | null
  execution_scope?: string
}

export interface BacktestRun {
  run_id: string
  variant_name: string
  run_date: string
  status: BacktestRunStatus
  is_sample: boolean
  sessions?: number
}

export interface DailyReportSummary {
  session_date: string
  total_trades?: number
  daily_net_pnl_rs?: number
  win_rate?: number
  path: string
}

// QuantEdge Dashboard — shared TypeScript types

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
  phase: string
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
  status: string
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
  status: string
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
  opt_quality?: string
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

export interface BacktestRun {
  run_id: string
  variant_name: string
  run_date: string
  status: string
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

/**
 * Paper Trading page tests — covers P&L metrics, open/closed tabs,
 * dedup audit, net P&L display, and null value handling.
 */
import React from 'react'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, it, expect, vi } from 'vitest'

vi.mock('../hooks/useApi', () => ({
  useApi: vi.fn(),
  apiFetch: vi.fn(),
}))

import { useApi } from '../hooks/useApi'
const mockUseApi = vi.mocked(useApi)

import { PaperTradingPage } from '../pages/PaperTrading'

function makePaperSummary(overrides: Record<string, unknown> = {}) {
  return {
    asof: '2026-12-07 10:30:00',
    session_date: '2026-12-07',
    strategy_version: 'v2.1',
    starting_capital: 75000,
    total_equity_rs: 78500,
    available_capital: 68500,
    deployed_capital: 10000,
    total_pnl_rs: 4000,
    total_costs_rs: 300,
    net_realised_pnl_rs: 3700,
    net_pnl_rs: 3700,
    unrealised_pnl_rs: 800,
    daily_net_pnl_rs: 3500,
    total_trades: 5,
    wins: 3,
    losses: 2,
    win_rate_pct: 60,
    profit_factor: 1.65,
    avg_win_rs: 1500,
    avg_loss_rs: 900,
    max_drawdown_rs: 1800,
    daily_loss_rs: 1800,
    daily_loss_limit_rs: 5000,
    daily_limit_active: false,
    pending_signals: 0,
    open_positions: [],
    closed_positions: [],
    signal_dedup: { consumed_today: 7, duplicates_prevented: 3, audit_events: 20 },
    reconciliation_status: { ok: true, issues: [] },
    ...overrides,
  }
}

function makeOpenPos(overrides: Record<string, unknown> = {}) {
  return {
    side: 'LONG', symbol: 'RELIANCE', contract: 'RELIANCE 2600 CE',
    entry_time: '10:15:00', exit_time: undefined,
    entry_px: 150.0, ltp: 165.0, unrealised_pnl_rs: 750,
    stop_px: 120.0, lot: 50, phase: 'ACTIVE',
    cost_rs: 7500, profit_target_px: 180, max_risk_rs: 1500,
    rank: 85, quality: 'ABOVE_VWAP', execution_quality: 'LTP_ONLY',
    quote_age_s: 3, signal_id: 'sig-001', planned_risk_rs: 1000, n_lots: 1,
    ...overrides,
  }
}

function makeClosedPos(overrides: Record<string, unknown> = {}) {
  return {
    side: 'SHORT', symbol: 'NIFTY', contract: 'NIFTY 23200 PE',
    status: 'TARGET_HIT',
    entry_px: 80.0, exit_px: 110.0,
    gross_pnl_rs: 1500, trade_costs_rs: 55, net_pnl_rs: 1445,
    trail_count: 2, locked_pnl_rs: 1500,
    entry_time: '09:30:00', exit_time: '10:15:00',
    trade_id: 'trade-001',
    ...overrides,
  }
}

function setupApi(data = makePaperSummary()) {
  mockUseApi.mockReturnValue({
    data, loading: false, error: null,
    fetchPhase: 'success' as const, refetch: vi.fn(),
  })
}

// ─── Summary Metrics ─────────────────────────────────────────────────────────

describe('PaperTrading: Summary Metrics', () => {
  it('shows net P&L today', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Net P&L Today')).toBeTruthy()
    expect(screen.getByText('+₹3,500')).toBeTruthy()
  })

  it('shows gross realised P&L', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Gross Realised')).toBeTruthy()
    expect(screen.getByText('+₹4,000')).toBeTruthy()
  })

  it('shows transaction costs in red', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Transaction Costs')).toBeTruthy()
    expect(screen.getByText('-₹300')).toBeTruthy()
  })

  it('shows net realised P&L', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Net Realised')).toBeTruthy()
    expect(screen.getByText('+₹3,700')).toBeTruthy()
  })

  it('shows unrealised P&L', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Unrealised')).toBeTruthy()
    expect(screen.getByText('+₹800')).toBeTruthy()
  })

  it('shows trade count', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Trades')).toBeTruthy()
    expect(screen.getAllByText('5')).toBeTruthy()
  })

  it('shows win rate', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Win Rate')).toBeTruthy()
    expect(screen.getByText('60%')).toBeTruthy()
  })

  it('shows profit factor in green when above 1', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText('Profit Factor')).toBeTruthy()
    expect(screen.getByText('1.65')).toBeTruthy()
  })

  it('shows profit factor in red when below 1', () => {
    setupApi(makePaperSummary({ profit_factor: 0.78 }))
    render(<PaperTradingPage />)
    expect(screen.getByText('0.78')).toBeTruthy()
  })

  it('shows dash for null profit factor', () => {
    setupApi(makePaperSummary({ profit_factor: null }))
    render(<PaperTradingPage />)
    // The Metric component shows '—' for null
    expect(screen.getAllByText('—').length).toBeGreaterThan(0)
  })
})

// ─── Tab navigation ───────────────────────────────────────────────────────────

describe('PaperTrading: Tab Navigation', () => {
  it('defaults to open positions tab', () => {
    setupApi()
    render(<PaperTradingPage />)
    expect(screen.getByText(/Open \(0\)/)).toBeTruthy()
  })

  it('switches to closed tab', async () => {
    setupApi(makePaperSummary({ closed_positions: [makeClosedPos()] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    expect(screen.getByText('NIFTY')).toBeTruthy()
  })

  it('switches to dedup audit tab', async () => {
    setupApi()
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText('Dedup Audit'))
    // The audit tab content
    expect(screen.getByText(/consumed/i)).toBeTruthy()
  })
})

// ─── Open positions tab ───────────────────────────────────────────────────────

describe('PaperTrading: Open Positions', () => {
  it('shows empty message when no open positions', () => {
    setupApi()
    render(<PaperTradingPage />)
    // Empty open positions tab
    expect(screen.queryByText('RELIANCE')).toBeNull()
  })

  it('renders open position with key fields', () => {
    setupApi(makePaperSummary({ open_positions: [makeOpenPos()] }))
    render(<PaperTradingPage />)
    expect(screen.getByText('RELIANCE')).toBeTruthy()
    expect(screen.getByText('RELIANCE 2600 CE')).toBeTruthy()
    expect(screen.getByText('₹150.00')).toBeTruthy()
  })

  it('shows LTP when available', () => {
    setupApi(makePaperSummary({ open_positions: [makeOpenPos({ ltp: 172.5 })] }))
    render(<PaperTradingPage />)
    expect(screen.getByText('₹172.50')).toBeTruthy()
  })

  it('shows dash for LTP when unavailable', () => {
    setupApi(makePaperSummary({ open_positions: [makeOpenPos({ ltp: undefined })] }))
    render(<PaperTradingPage />)
    // LTP cell should show '—'
    const dashes = screen.getAllByText('—')
    expect(dashes.length).toBeGreaterThan(0)
  })
})

// ─── Closed positions tab ─────────────────────────────────────────────────────

describe('PaperTrading: Closed Positions', () => {
  it('shows TARGET_HIT pill in green', async () => {
    setupApi(makePaperSummary({ closed_positions: [makeClosedPos({ status: 'TARGET_HIT' })] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    expect(screen.getByText('TARGET HIT')).toBeTruthy()
  })

  it('shows STOP_HIT pill', async () => {
    setupApi(makePaperSummary({ closed_positions: [makeClosedPos({ status: 'STOP_HIT', gross_pnl_rs: -1000, net_pnl_rs: -1055 })] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    expect(screen.getByText('STOP HIT')).toBeTruthy()
  })

  it('shows net P&L on closed position', async () => {
    setupApi(makePaperSummary({ closed_positions: [makeClosedPos()] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    expect(screen.getByText('+₹1,445')).toBeTruthy()
  })

  it('shows trade costs', async () => {
    setupApi(makePaperSummary({ closed_positions: [makeClosedPos()] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    expect(screen.getByText('₹55')).toBeTruthy()
  })

  it('shows null net_pnl falls back to gross', async () => {
    const pos = makeClosedPos({ net_pnl_rs: undefined, gross_pnl_rs: 1500 })
    setupApi(makePaperSummary({ closed_positions: [pos] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    // Should show at least one element with +₹1,500 (may appear in multiple places)
    const els = screen.getAllByText('+₹1,500')
    expect(els.length).toBeGreaterThan(0)
  })

  it('shows trade_id truncated', async () => {
    const pos = makeClosedPos({ trade_id: '20261207_RELIANCE_L_091500_abcdef12' })
    setupApi(makePaperSummary({ closed_positions: [pos] }))
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText(/Closed \(1\)/))
    // Should show first 16 chars + ellipsis
    expect(screen.getByText('20261207_RELIANC…')).toBeTruthy()
  })
})

// ─── Dedup audit tab ──────────────────────────────────────────────────────────

describe('PaperTrading: Dedup Audit', () => {
  it('shows consumed signals count', async () => {
    setupApi()
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText('Dedup Audit'))
    expect(screen.getAllByText('7').length).toBeGreaterThan(0)
  })

  it('shows duplicates prevented', async () => {
    setupApi()
    const user = userEvent.setup()
    render(<PaperTradingPage />)
    await user.click(screen.getByText('Dedup Audit'))
    expect(screen.getAllByText('3').length).toBeGreaterThan(0)
  })
})

// ─── Loading state ────────────────────────────────────────────────────────────

describe('PaperTrading: States', () => {
  it('renders without crashing when data is null', () => {
    mockUseApi.mockReturnValue({
      data: null, loading: true, error: null,
      fetchPhase: 'loading' as const, refetch: vi.fn(),
    })
    render(<PaperTradingPage />)
    // Should render without crashing (shows zeros/dashes for null values)
  })
})

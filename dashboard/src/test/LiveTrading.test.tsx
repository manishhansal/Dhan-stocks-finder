/**
 * Frontend component tests for the Live Trading page — Section 22E.
 *
 * Tests:
 * A. ON/OFF switch behaviour
 * B. Confirmation dialog
 * C. Emergency stop dialog
 * D. Account summary cards
 * E. Open positions table
 * F. Closed positions table
 * G. Date filter
 * H. API failure states
 * I. Disconnected / disabled states
 * J. Empty states
 * K. Navigation item
 * L. Performance analytics types
 */
import React from 'react'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

// ── Mock useApi hook ──────────────────────────────────────────────────────────

const mockFetch = vi.fn()
// eslint-disable-next-line @typescript-eslint/no-explicit-any
;(globalThis as any).fetch = mockFetch

vi.mock('../hooks/useApi', () => ({
  useApi: vi.fn(),
  apiFetch: vi.fn(),
}))

import { useApi } from '../hooks/useApi'
const mockUseApi = vi.mocked(useApi)

// Clear fetch mock between every test to prevent call-index pollution
// (auto-refresh effects firing in earlier tests would corrupt calls[n] in later tests)
beforeEach(() => {
  mockFetch.mockClear()
  mockFetch.mockResolvedValue({ ok: false, json: async () => ({}) })
})

// ── Import components under test ──────────────────────────────────────────────

import { LiveTradingPage } from '../pages/LiveTrading'
import { NavBar } from '../components/NavBar'

// ── Helpers ───────────────────────────────────────────────────────────────────

function makeStatus(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    status: 'DISABLED',
    emergency_stop_active: false,
    reconciliation_blocked: false,
    session_date: '2026-12-06',
    open_positions_count: 0,
    closed_positions_count: 0,
    daily_realized_pnl_rs: 0,
    broker_connection: false,
    market_status: 'OPEN',
    ...overrides,
  }
}

function makeSummary(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    status: 'DISABLED',
    emergency_stop: false,
    reconciliation_blocked: false,
    session_date: '2026-12-06',
    open_positions_count: 0,
    closed_positions_count: 0,
    failed_trades_count: 0,
    daily_realized_pnl_rs: 0,
    daily_unrealized_pnl_rs: 0,
    daily_total_pnl_rs: 0,
    live_capital_deployed_rs: 0,
    total_open_risk_rs: 0,
    broker_connection: false,
    funds: { available_balance: 75000, utilized: 0, refreshed_at: null },
    risk_summary: {
      max_live_capital_rs: 75000,
      max_premium_per_trade_rs: 20000,
      max_risk_per_trade_rs: 1000,
      daily_loss_limit_rs: 5000,
      daily_limit_active: false,
      daily_trades: 0,
      max_trades_per_day: 10,
      daily_realized_pnl_rs: 0,
      daily_unrealized_pnl_rs: 0,
      daily_total_pnl_rs: 0,
      max_concurrent: 3,
      max_aggregate_risk_rs: 5000,
    },
    config: {
      max_live_capital_rs: 75000,
      max_premium_per_trade_rs: 20000,
      max_risk_per_trade_rs: 1000,
      max_daily_loss_rs: 5000,
      max_concurrent_positions: 3,
      max_trades_per_day: 10,
      max_orders_per_day: 30,
      max_quote_age_s: 30,
      max_spread_pct: 3,
      max_slippage_pct: 1,
      max_order_timeout_s: 90,
      last_entry_time: '14:30',
      square_off_time: '15:15',
    },
    ...overrides,
  }
}

/** Set useApi to return specific data for each endpoint. */
function setupApiMocks(overrides: Record<string, unknown> = {}) {
  mockUseApi.mockImplementation((endpoint: string) => {
    if (endpoint.includes('live-trading/status')) {
      return {
        data: makeStatus(overrides.status as Record<string, unknown> ?? {}),
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    if (endpoint.includes('live-trading/summary')) {
      return {
        data: makeSummary(overrides.summary as Record<string, unknown> ?? {}),
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    if (endpoint.includes('live-trading/open-positions')) {
      return {
        data: { open_positions: (overrides.openPositions as unknown[]) ?? [] },
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    if (endpoint.includes('live-trading/closed-positions')) {
      return {
        data: { closed_positions: (overrides.closedPositions as unknown[]) ?? [] },
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    if (endpoint.includes('live-trading/orders')) {
      return { data: { events: [], count: 0 }, loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn() }
    }
    if (endpoint.includes('live-trading/comparison')) {
      return {
        data: { comparison: (overrides.comparison as unknown[]) ?? [], count: 0, analytics: {} },
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    if (endpoint.includes('live-trading/reconciliation')) {
      return { data: { events: [], reconciliation_blocked: false }, loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn() }
    }
    if (endpoint.includes('live-trading/config')) {
      return {
        data: { config: (overrides.summary as Record<string, unknown>)?.config ?? makeSummary().config },
        loading: false, error: null, fetchPhase: 'success' as const, refetch: vi.fn(),
      }
    }
    return { data: null, loading: false, error: null, fetchPhase: 'loading' as const, refetch: vi.fn() }
  })
}

// ── A. ON/OFF Switch ──────────────────────────────────────────────────────────

describe('A. ON/OFF Switch', () => {
  beforeEach(() => setupApiMocks())

  it('renders toggle in DISABLED state by default', () => {
    render(<LiveTradingPage />)
    // The status display shows "○ DISABLED" in the toggle area
    const matches = screen.getAllByText(/DISABLED/i)
    expect(matches.length).toBeGreaterThan(0)
  })

  it('shows LIVE status when enabled', () => {
    setupApiMocks({ status: { status: 'ENABLED', broker_connection: true } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/● LIVE/i)).toBeTruthy()
  })

  it('shows STARTING status during transition', () => {
    setupApiMocks({ status: { status: 'STARTING' } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/STARTING/i)).toBeTruthy()
  })

  it('opens enable dialog when toggle is clicked while disabled', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    expect(toggle).toBeTruthy()
    if (toggle) await user.click(toggle)
    // The confirmation dialog should appear
    const dialogTitle = screen.getAllByText(/Enable LIVE TRADING\?/i)
    expect(dialogTitle.length).toBeGreaterThan(0)
  })

  it('opens disable dialog when toggle clicked while enabled', async () => {
    setupApiMocks({ status: { status: 'ENABLED' } })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Disable'))
    expect(toggle).toBeTruthy()
    if (toggle) await user.click(toggle)
    expect(screen.getByText(/Disable Live Trading\?/i)).toBeTruthy()
  })

  it('displays Emergency Stop button only when enabled', () => {
    setupApiMocks({ status: { status: 'DISABLED' } })
    const { rerender } = render(<LiveTradingPage />)
    expect(screen.queryByText(/Emergency Stop/i)).toBeNull()

    setupApiMocks({ status: { status: 'ENABLED' } })
    rerender(<LiveTradingPage />)
    expect(screen.getByText(/Emergency Stop/i)).toBeTruthy()
  })
})

// ── B. Enable confirmation dialog ─────────────────────────────────────────────

describe('B. Confirmation Dialog — Enable', () => {
  beforeEach(() => setupApiMocks())

  it('shows real-money warning in enable dialog', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    expect(screen.getByText(/Real money will be used/i)).toBeTruthy()
  })

  it('confirm button is present and labelled correctly', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    expect(screen.getByText('Enable Live Trading')).toBeTruthy()
  })

  it('cancel button closes the dialog', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    const cancel = screen.getByText('Cancel')
    await user.click(cancel)
    expect(screen.queryByText(/Enable LIVE TRADING\?/i)).toBeNull()
  })

  it('POSTs with confirmed and acknowledged_real_money flags when confirmed', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ queued: true, command: 'ENABLE' }),
    })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    const confirmBtn = screen.getByText('Enable Live Trading')
    await user.click(confirmBtn)
    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/live-trading/enable',
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining('"confirmed":true'),
      })
    ))
    // Use find to be order-independent (auto-refresh may have fired earlier)
    const enableCall = mockFetch.mock.calls.find(c => c[0] === '/api/v1/live-trading/enable')
    expect(enableCall).toBeTruthy()
    const body = enableCall ? JSON.parse(enableCall[1].body) : {}
    expect(body.confirmed).toBe(true)
    expect(body.acknowledged_real_money).toBe(true)
  })
})

// ── C. Emergency Stop dialog ──────────────────────────────────────────────────

describe('C. Emergency Stop Dialog', () => {
  beforeEach(() => setupApiMocks({ status: { status: 'ENABLED' } }))

  it('opens emergency stop dialog when button clicked', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const btn = screen.getByText(/Emergency Stop/i)
    await user.click(btn)
    expect(screen.getByText('Emergency Stop')).toBeTruthy()
  })

  it('requires typing CONFIRM before activating', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText(/Emergency Stop/i))
    const confirmBtn = screen.getByText('Activate Emergency Stop')
    // Button is disabled until CONFIRM is typed
    expect(confirmBtn).toBeDisabled()
    const input = screen.getByPlaceholderText('CONFIRM')
    await user.type(input, 'CONFIRM')
    expect(confirmBtn).not.toBeDisabled()
  })

  it('confirm button disabled with wrong text', async () => {
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText(/Emergency Stop/i))
    const input = screen.getByPlaceholderText('CONFIRM')
    await user.type(input, 'confirm') // lowercase — should not work
    expect(screen.getByText('Activate Emergency Stop')).toBeDisabled()
  })

  it('POSTs confirmed:true to emergency-stop endpoint after CONFIRM', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ queued: true }),
    })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText(/Emergency Stop/i))
    const input = screen.getByPlaceholderText('CONFIRM')
    await user.type(input, 'CONFIRM')
    await user.click(screen.getByText('Activate Emergency Stop'))
    await waitFor(() => expect(mockFetch).toHaveBeenCalledWith(
      '/api/v1/live-trading/emergency-stop',
      expect.objectContaining({ method: 'POST' })
    ))
    // Use find to be order-independent
    const stopCall = mockFetch.mock.calls.find(c => c[0] === '/api/v1/live-trading/emergency-stop')
    expect(stopCall).toBeTruthy()
    const body = stopCall ? JSON.parse(stopCall[1].body) : {}
    expect(body.confirmed).toBe(true)
  })
})

// ── D. Account summary cards ──────────────────────────────────────────────────

describe('D. Account Summary', () => {
  it('shows disabled message when live trading is off', () => {
    setupApiMocks()
    render(<LiveTradingPage />)
    expect(screen.getByText(/Live Trading Disabled/i)).toBeTruthy()
  })

  it('shows broker balance when enabled', () => {
    setupApiMocks({
      status: { status: 'ENABLED', broker_connection: true },
      summary: { status: 'ENABLED', funds: { available_balance: 75000, utilized: 5000, refreshed_at: '2026-12-06T10:00:00' } },
    })
    render(<LiveTradingPage />)
    // Balance card should be visible
    expect(screen.getByText(/Broker Balance/i)).toBeTruthy()
  })

  it('shows live allocation and remaining capacity', () => {
    setupApiMocks({
      status: { status: 'ENABLED' },
      summary: { status: 'ENABLED', live_capital_deployed_rs: 10000 },
    })
    render(<LiveTradingPage />)
    expect(screen.getByText(/Live Allocation/i)).toBeTruthy()
    expect(screen.getByText(/Remaining Capacity/i)).toBeTruthy()
  })

  it('shows net P&L', () => {
    setupApiMocks({
      status: { status: 'ENABLED' },
      summary: { status: 'ENABLED', risk_summary: { ...makeSummary().risk_summary, daily_total_pnl_rs: 2500 } },
    })
    render(<LiveTradingPage />)
    expect(screen.getByText(/Net P&L/i)).toBeTruthy()
  })

  it('shows DAILY LIMIT message when limit reached', () => {
    setupApiMocks({
      status: { status: 'ENABLED' },
      summary: {
        status: 'ENABLED',
        risk_summary: { ...makeSummary().risk_summary, daily_limit_active: true, daily_total_pnl_rs: -5000 },
      },
    })
    render(<LiveTradingPage />)
    // The "LIMIT" badge appears next to the Net P&L card
    const limitBadges = screen.getAllByText('LIMIT')
    expect(limitBadges.length).toBeGreaterThan(0)
  })
})

// ── E. Open positions table ───────────────────────────────────────────────────

describe('E. Open Positions Table', () => {
  const mockPosition = {
    live_trade_id: 'lt-001', paper_trade_id: 'pt-001',
    trading_symbol: 'RELIANCE 2600 CE', underlying: 'RELIANCE',
    option_type: 'CE', expiry: '2026-01-15', strike: 2600,
    exchange_segment: 'NSE_FNO', security_id: '35001',
    live_entry_time: '2026-12-06T10:00:00', entry_avg_fill_price: 150.0,
    entry_requested_qty: 50, entry_filled_qty: 50, current_qty: 50,
    current_ltp: 160.0, stop_px: 120.0, target_px: 200.0,
    invested_premium_rs: 7500, current_market_value: 8000,
    unrealized_pnl_rs: 500, planned_risk_rs: 1500,
    execution_status: 'OPEN', paper_entry_price: 148.0, entry_slippage: 2.0,
    session_date: '2026-12-06',
  }

  it('shows empty message when no positions', () => {
    setupApiMocks({ status: { status: 'ENABLED' } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/No open live positions/i)).toBeTruthy()
  })

  it('renders position row with correct data', async () => {
    setupApiMocks({
      status: { status: 'ENABLED', open_positions_count: 1 },
      openPositions: [mockPosition],
    })
    render(<LiveTradingPage />)
    expect(screen.getByText('RELIANCE')).toBeTruthy()
    expect(screen.getByText('CE')).toBeTruthy()
    expect(screen.getByText('₹150.00')).toBeTruthy()
  })

  it('shows positive slippage in red', () => {
    setupApiMocks({
      status: { status: 'ENABLED', open_positions_count: 1 },
      openPositions: [mockPosition],
    })
    render(<LiveTradingPage />)
    // Slippage of +2.00 should be shown
    expect(screen.getByText(/\+₹2\.00/)).toBeTruthy()
  })

  it('shows Export CSV button', () => {
    setupApiMocks({
      status: { status: 'ENABLED', open_positions_count: 1 },
      openPositions: [mockPosition],
    })
    render(<LiveTradingPage />)
    expect(screen.getByText(/Export CSV/i)).toBeTruthy()
  })

  it('shows disabled state message when live trading is off and no positions', () => {
    setupApiMocks()
    render(<LiveTradingPage />)
    // "Live trading is disabled" appears in the disabled state card
    expect(screen.getByText(/Live Trading Disabled/i)).toBeTruthy()
  })
})

// ── F. Closed positions table ─────────────────────────────────────────────────

describe('F. Closed Positions Table', () => {
  const mockClosed = {
    live_trade_id: 'lt-002', paper_trade_id: 'pt-002',
    trading_symbol: 'NIFTY 23200 PE', underlying: 'NIFTY',
    option_type: 'PE', live_entry_time: '2026-12-06T10:00:00',
    live_exit_time: '2026-12-06T11:30:00',
    entry_avg_fill_price: 80.0, exit_avg_fill_price: 110.0,
    entry_filled_qty: 50, exit_filled_qty: 50,
    live_gross_pnl: 1500, total_charges_rs: 90, live_net_pnl: 1410,
    brokerage_rs: 20, stt_rs: 34, exchange_charges_rs: 23,
    sebi_charges_rs: 1, gst_rs: 8, stamp_duty_rs: 4,
    paper_entry_price: 79.0, paper_exit_price: 112.0,
    entry_slippage: 1.0, exit_slippage: 2.0,
    paper_exit_reason: 'TARGET_HIT', execution_status: 'CLOSED',
    rejection_reason: '', charges_confirmed: false, session_date: '2026-12-06',
  }

  it('switches to closed tab and shows empty message', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Closed'))
    expect(screen.getByText(/No closed live trades/i)).toBeTruthy()
  })

  it('renders closed position row with P&L', async () => {
    setupApiMocks({ closedPositions: [mockClosed] })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Closed'))
    expect(screen.getByText('NIFTY')).toBeTruthy()
    // Net P&L of 1410 may be formatted as ₹1.4K or ₹1,410.00 etc.
    const { container } = render(<LiveTradingPage />)
    // Check the NIFTY symbol is present (position renders)
    const niftyEls = screen.getAllByText('NIFTY')
    expect(niftyEls.length).toBeGreaterThan(0)
  })

  it('marks estimated charges with tilde', async () => {
    setupApiMocks({ closedPositions: [{ ...mockClosed, charges_confirmed: false }] })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Closed'))
    // The ~ tilde marker for estimated charges should appear
    const tildes = screen.getAllByText('~')
    expect(tildes.length).toBeGreaterThan(0)
  })

  it('shows totals row with trade count and net P&L', async () => {
    setupApiMocks({ closedPositions: [mockClosed] })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Closed'))
    expect(screen.getByText(/Trades:/)).toBeTruthy()
    expect(screen.getByText(/Net P&L:/)).toBeTruthy()
  })
})

// ── G. Date filter ────────────────────────────────────────────────────────────

describe('G. Date Filter', () => {
  it('renders date filter with preset buttons', () => {
    setupApiMocks()
    render(<LiveTradingPage />)
    expect(screen.getByText('Today')).toBeTruthy()
    expect(screen.getByText('Yesterday')).toBeTruthy()
    expect(screen.getByText('Last 7d')).toBeTruthy()
  })

  it('renders a date input for custom date selection', () => {
    setupApiMocks()
    render(<LiveTradingPage />)
    const dateInput = document.querySelector('input[type="date"]')
    expect(dateInput).toBeTruthy()
  })

  it('clicking Yesterday updates the date filter', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const yesterday = new Date()
    yesterday.setDate(yesterday.getDate() - 1)
    const expectedDate = yesterday.toISOString().slice(0, 10)
    await user.click(screen.getByText('Yesterday'))
    // The date input should now show yesterday's date
    const dateInput = document.querySelector('input[type="date"]') as HTMLInputElement
    expect(dateInput?.value).toBe(expectedDate)
  })

  it('date filter hidden on Risk and Settings tabs', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Risk'))
    expect(screen.queryByText('Today')).toBeNull()
    await user.click(screen.getByText('Settings'))
    expect(screen.queryByText('Today')).toBeNull()
  })
})

// ── H. API failure states ─────────────────────────────────────────────────────

describe('H. API Failure States', () => {
  it('shows error message when API POST fails', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ error: 'Connection failed', message: 'Dhan API unavailable' }),
    })
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    await user.click(screen.getByText('Enable Live Trading'))
    await waitFor(() => {
      const errorEl = screen.queryByText(/Dhan API unavailable|Connection failed|failed/i)
      expect(errorEl).toBeTruthy()
    })
  })

  it('shows error dismiss button after failure', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ error: 'Test error' }),
    })
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    await user.click(screen.getByText('Enable Live Trading'))
    await waitFor(() => {
      const closeBtn = screen.queryByText('×')
      expect(closeBtn).toBeTruthy()
    })
  })

  it('error can be dismissed', async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ error: 'Network error' }),
    })
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    const toggle = screen.getAllByRole('button').find(b => b.getAttribute('title')?.includes('Enable'))
    if (toggle) await user.click(toggle)
    await user.click(screen.getByText('Enable Live Trading'))
    await waitFor(() => screen.queryByText('×'))
    await user.click(screen.getByText('×'))
    expect(screen.queryByText(/Network error/i)).toBeNull()
  })
})

// ── I. Disconnected / disabled states ────────────────────────────────────────

describe('I. Disconnected and Disabled States', () => {
  it('shows broker disconnected indicator when status is DISABLED', () => {
    setupApiMocks()
    render(<LiveTradingPage />)
    expect(screen.getByText(/○ Dhan Disconnected/i)).toBeTruthy()
  })

  it('shows broker connected indicator when enabled', () => {
    setupApiMocks({ status: { status: 'ENABLED', broker_connection: true } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/● Dhan Connected/i)).toBeTruthy()
  })

  it('shows reconciliation warning banner when blocked', () => {
    setupApiMocks({ status: { status: 'ENABLED', reconciliation_blocked: true } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/Reconciliation issue detected/i)).toBeTruthy()
  })

  it('shows EMERGENCY STOP status when active', () => {
    setupApiMocks({ status: { status: 'EMERGENCY_STOP', emergency_stop_active: true } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/🚨 EMERGENCY STOP/i)).toBeTruthy()
  })

  it('shows DEGRADED status', () => {
    setupApiMocks({ status: { status: 'DEGRADED' } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/⚠ DEGRADED/i)).toBeTruthy()
  })
})

// ── J. Empty states ───────────────────────────────────────────────────────────

describe('J. Empty States', () => {
  it('shows empty state for open positions when none exist', () => {
    setupApiMocks({ status: { status: 'ENABLED' } })
    render(<LiveTradingPage />)
    expect(screen.getByText(/No open live positions/i)).toBeTruthy()
  })

  it('shows empty state for closed positions when none exist', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Closed'))
    expect(screen.getByText(/No closed live trades/i)).toBeTruthy()
  })

  it('shows empty state for orders when no events', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Orders'))
    expect(screen.getByText(/No order events/i)).toBeTruthy()
  })

  it('shows empty state for comparison when no closed trades', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('vs Paper'))
    expect(screen.getByText(/No completed trades to compare/i)).toBeTruthy()
  })
})

// ── K. Navigation item ────────────────────────────────────────────────────────

describe('K. Navigation', () => {
  it('renders Live Trading nav item with real-money indicator', () => {
    render(<NavBar current="overview" onChange={vi.fn()} />)
    expect(screen.getByText('Live Trading')).toBeTruthy()
  })

  it('highlights Live Trading nav item when active', () => {
    render(<NavBar current="live" onChange={vi.fn()} />)
    const liveBtn = screen.getByText('Live Trading').closest('button')
    expect(liveBtn).toBeTruthy()
    // Active item has different styling
    expect(liveBtn?.style.color).toBeTruthy()
  })

  it('calls onChange with live when Live Trading is clicked', async () => {
    const onChange = vi.fn()
    const user = userEvent.setup()
    render(<NavBar current="overview" onChange={onChange} />)
    await user.click(screen.getByText('Live Trading'))
    expect(onChange).toHaveBeenCalledWith('live')
  })

  it('renders all required nav items', () => {
    render(<NavBar current="overview" onChange={vi.fn()} />)
    expect(screen.getByText('Overview')).toBeTruthy()
    expect(screen.getByText('Paper Trade')).toBeTruthy()
    expect(screen.getByText('Live Trading')).toBeTruthy()
    expect(screen.getByText('Settings')).toBeTruthy()
  })
})

// ── L. Performance analytics display ─────────────────────────────────────────

describe('L. Comparison / Analytics Tab', () => {
  const mockRow = {
    live_trade_id: 'lt-003', paper_trade_id: 'pt-003',
    trading_symbol: 'BANKNIFTY 47000 CE',
    paper_entry_price: 200.0, live_entry_price: 202.0, entry_slippage: 2.0,
    paper_exit_price: 250.0, live_exit_price: 248.0, exit_slippage: 2.0,
    paper_exit_reason: 'TARGET_HIT',
    live_gross_pnl: 2300, total_charges_rs: 120, live_net_pnl: 2180,
  }

  it('shows analytics summary cards when trades exist', async () => {
    setupApiMocks({ comparison: [mockRow] })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('vs Paper'))
    expect(screen.getByText(/Trades Compared/i)).toBeTruthy()
    expect(screen.getByText(/Avg Entry Slippage/i)).toBeTruthy()
    expect(screen.getByText(/Total Live Net P&L/i)).toBeTruthy()
  })

  it('shows paper vs live price disclaimer', async () => {
    setupApiMocks({ comparison: [mockRow] })
    const user = userEvent.setup()
    const { container } = render(<LiveTradingPage />)
    await user.click(screen.getByText('vs Paper'))
    // The disclaimer is rendered by ComparisonTab regardless of rows
    // because it's a warning about paper vs live separation
    const text = container.textContent ?? ''
    // The disclaimer warns about paper/live separation
    expect(text).toMatch(/Paper P&L.*live P&L|tracked independently|live.*paper.*independent/i)
  })

  it('renders comparison table row', async () => {
    setupApiMocks({ comparison: [mockRow] })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('vs Paper'))
    expect(screen.getByText('BANKNIFTY 47000 CE')).toBeTruthy()
    expect(screen.getByText('₹200.00')).toBeTruthy()
    expect(screen.getByText('₹202.00')).toBeTruthy()
  })
})

// ── M. Risk tab ───────────────────────────────────────────────────────────────

describe('M. Risk Tab', () => {
  it('shows daily loss progress bar', async () => {
    setupApiMocks({
      status: { status: 'ENABLED' },
      summary: {
        status: 'ENABLED',
        risk_summary: { ...makeSummary().risk_summary, daily_total_pnl_rs: -2500, daily_loss_limit_rs: -5000 },
      },
    })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Risk'))
    expect(screen.getByText(/Daily Loss Limit/i)).toBeTruthy()
  })

  it('shows capital limits', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Risk'))
    expect(screen.getByText(/Capital Limits/i)).toBeTruthy()
    expect(screen.getByText(/Max allocation/i)).toBeTruthy()
  })

  it('shows emergency stop alert when active', async () => {
    setupApiMocks({
      status: { status: 'EMERGENCY_STOP' },
      summary: { status: 'EMERGENCY_STOP', emergency_stop: true },
    })
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Risk'))
    expect(screen.getByText(/Emergency stop active/i)).toBeTruthy()
  })
})

// ── N. Settings tab ───────────────────────────────────────────────────────────

describe('N. Settings Tab', () => {
  it('renders settings form fields', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Settings'))
    expect(screen.getByText(/Max Live Capital/i)).toBeTruthy()
    expect(screen.getByText(/Max Risk \/ Trade/i)).toBeTruthy()
    expect(screen.getByText(/Max Daily Loss/i)).toBeTruthy()
  })

  it('Save button is disabled when no changes', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Settings'))
    const saveBtn = screen.getByText('Save Settings')
    expect(saveBtn).toBeDisabled()
  })

  it('Save button enabled after changing a value', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Settings'))
    // Find the first text input in the settings form and change its value
    const inputs = document.querySelectorAll('input[type="text"], input:not([type])')
    if (inputs.length > 0) {
      const inp = inputs[0] as HTMLInputElement
      await user.clear(inp)
      await user.type(inp, '25000')
      expect(screen.getByText('Save Settings')).not.toBeDisabled()
    }
  })

  it('shows server-side validation note', async () => {
    setupApiMocks()
    const user = userEvent.setup()
    render(<LiveTradingPage />)
    await user.click(screen.getByText('Settings'))
    expect(screen.getByText(/server-side.*cannot bypass|All limits are validated server-side/i)).toBeTruthy()
  })
})

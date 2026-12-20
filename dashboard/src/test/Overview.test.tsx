/**
 * Overview page tests — covers P&L metrics, risk gauge, engine readiness,
 * open positions table, signal dedup stats, and SSE state.
 */
import React from 'react'
import { render, screen } from '@testing-library/react'
import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('../hooks/useApi', () => ({
  useApi: vi.fn(),
  useSSE: vi.fn().mockReturnValue({ sseState: 'polling_fallback' }),
  apiFetch: vi.fn(),
}))

import { useApi, useSSE } from '../hooks/useApi'
const mockUseApi = vi.mocked(useApi)
const mockUseSSE = vi.mocked(useSSE)

import { OverviewPage } from '../pages/Overview'

function makeOverview(overrides: Record<string, unknown> = {}) {
  return {
    asof: '2026-12-07 10:30:00',
    session_date: '2026-12-07',
    market_status: 'OPEN',
    feed_mode: 'websocket',
    feed_age_s: 2.5,
    mood: { score: 35.0, label: 'BULLISH', nifty_pct: 0.42 },
    readiness_state: 'PAPER_READY',
    engine_ready: true,
    paper: {
      starting_capital: 75000,
      total_equity_rs: 78500,
      available_capital: 68500,
      deployed_capital: 10000,
      daily_net_pnl_rs: 3500,
      net_realised_pnl_rs: 3200,
      unrealised_pnl_rs: 300,
      total_trades: 5,
      wins: 3,
      losses: 2,
      win_rate_pct: 60,
      profit_factor: 1.65,
      daily_loss_limit_rs: 5000,
      daily_limit_active: false,
    },
    open_positions: [],
    signal_dedup: { consumed_today: 5, duplicates_prevented: 2, audit_events: 12 },
    universe_size: 221,
    usable: 47,
    ...overrides,
  }
}

beforeEach(() => {
  mockUseSSE.mockReturnValue({ connectionState: 'polling_fallback', connected: false, mode: 'polling' as const })
})

function setupApi(data = makeOverview()) {
  mockUseApi.mockReturnValue({
    data,
    loading: false,
    error: null,
    fetchPhase: 'success' as const,
    refetch: vi.fn(),
  })
}

// ─── Overview metrics ─────────────────────────────────────────────────────────

describe('Overview: Capital Metrics', () => {
  it('shows starting capital', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Starting Capital')).toBeTruthy()
    expect(screen.getByText('₹75,000')).toBeTruthy()
  })

  it('shows total equity', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Total Equity')).toBeTruthy()
    expect(screen.getByText('₹78,500')).toBeTruthy()
  })

  it('shows available capital', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Available Capital')).toBeTruthy()
    expect(screen.getByText('₹68,500')).toBeTruthy()
  })

  it('shows today net P&L positive in green', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText("Today's Net P&L")).toBeTruthy()
    expect(screen.getByText('+₹3,500')).toBeTruthy()
  })

  it('shows negative P&L in red styling', () => {
    setupApi(makeOverview({ paper: { ...makeOverview().paper, daily_net_pnl_rs: -1200 } }))
    render(<OverviewPage />)
    expect(screen.getByText('-₹1,200')).toBeTruthy()
  })

  it('shows trade count with wins and losses', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Trades Today')).toBeTruthy()
    expect(screen.getByText('3W')).toBeTruthy()
    expect(screen.getByText('2L')).toBeTruthy()
  })

  it('shows win rate', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('60.0%')).toBeTruthy()
  })
})

// ─── Engine readiness ────────────────────────────────────────────────────────

describe('Overview: Engine Readiness', () => {
  it('shows PAPER READY badge when engine_ready=true', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('✅ PAPER READY')).toBeTruthy()
  })

  it('shows DATA WARMING when not ready', () => {
    setupApi(makeOverview({ readiness_state: 'DATA_WARMING', engine_ready: false }))
    render(<OverviewPage />)
    expect(screen.getByText('⏳ DATA WARMING')).toBeTruthy()
  })

  it('shows FEED STALE when feed is stale', () => {
    setupApi(makeOverview({ readiness_state: 'FEED_STALE', engine_ready: false }))
    render(<OverviewPage />)
    expect(screen.getByText('⚠ FEED STALE')).toBeTruthy()
  })

  it('shows DAILY LIMIT when limit reached', () => {
    setupApi(makeOverview({ readiness_state: 'DAILY_LIMIT_ACTIVE', engine_ready: false }))
    render(<OverviewPage />)
    expect(screen.getByText('⛔ DAILY LIMIT')).toBeTruthy()
  })

  it('shows last updated timestamp', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText(/Last updated: 2026-12-07/)).toBeTruthy()
  })
})

// ─── Daily loss gauge ─────────────────────────────────────────────────────────

describe('Overview: Daily Loss Gauge', () => {
  it('shows remaining budget when below limit', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText(/Daily Loss Limit/i)).toBeTruthy()
    expect(screen.getByText(/Remaining: ₹8,500/)).toBeTruthy()
  })

  it('shows HALTED state when daily limit active', () => {
    setupApi(makeOverview({
      paper: { ...makeOverview().paper, daily_net_pnl_rs: -5100, daily_limit_active: true }
    }))
    render(<OverviewPage />)
    expect(screen.getByText('⛔ HALTED')).toBeTruthy()
  })

  it('shows approaching warning at 50%+ of limit', () => {
    setupApi(makeOverview({
      paper: { ...makeOverview().paper, daily_net_pnl_rs: -2600, daily_limit_active: false }
    }))
    render(<OverviewPage />)
    expect(screen.getByText(/52% used/i)).toBeTruthy()
  })
})

// ─── Market context ───────────────────────────────────────────────────────────

describe('Overview: Market Context', () => {
  it('shows mood badge', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText(/BULLISH.*\+35\.0/)).toBeTruthy()
  })

  it('shows NIFTY percentage', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText(/NIFTY/)).toBeTruthy()
    expect(screen.getByText(/\+0\.42%/)).toBeTruthy()
  })

  it('shows universe coverage', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText(/47\/221 instruments/)).toBeTruthy()
  })

  it('shows session date', () => {
    setupApi()
    render(<OverviewPage />)
    const dateEls = screen.getAllByText(/2026-12-07/)
    expect(dateEls.length).toBeGreaterThan(0)
  })

  it('shows neutral mood when score is low', () => {
    setupApi(makeOverview({ mood: { score: 10, label: 'NEUTRAL' } }))
    render(<OverviewPage />)
    expect(screen.getByText(/NEUTRAL.*\+10\.0/)).toBeTruthy()
  })

  it('shows dash when no mood data', () => {
    setupApi(makeOverview({ mood: undefined }))
    render(<OverviewPage />)
    expect(screen.getByText('Mood: —')).toBeTruthy()
  })
})

// ─── Signal dedup stats ───────────────────────────────────────────────────────

describe('Overview: Signal Deduplication', () => {
  it('shows consumed signals today', () => {
    setupApi()
    render(<OverviewPage />)
    // Check that the "Consumed" label is present in the dedup section
    expect(screen.getByText('Consumed')).toBeTruthy()
  })

  it('shows duplicates prevented label', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Duplicates Prevented')).toBeTruthy()
  })

  it('shows audit events label', () => {
    setupApi()
    render(<OverviewPage />)
    expect(screen.getByText('Audit Events')).toBeTruthy()
  })
})

// ─── Open positions table ─────────────────────────────────────────────────────

describe('Overview: Open Positions', () => {
  it('shows no positions section when empty', () => {
    setupApi()
    render(<OverviewPage />)
    // No table when no open positions
    expect(screen.queryByText('Open Positions (0)')).toBeNull()
  })

  it('shows positions table when positions exist', () => {
    const positions = [{
      side: 'LONG', symbol: 'RELIANCE', contract: 'RELIANCE 2600 CE',
      entry_px: 150.0, ltp: 165.0, unrealised_pnl_rs: 750,
      stop_px: 120.0, lot: 50, phase: 'ACTIVE' as const,
      cost_rs: 7500, profit_target_px: 180, max_risk_rs: 1500,
      rank: 85, quality: 'ABOVE_VWAP', execution_quality: 'LTP_ONLY',
      quote_age_s: 3, entry_time: '10:15:00',
    }]
    setupApi(makeOverview({ open_positions: positions }))
    render(<OverviewPage />)
    expect(screen.getByText('RELIANCE')).toBeTruthy()
    expect(screen.getByText('₹150.00')).toBeTruthy()
    expect(screen.getByText('₹165.00')).toBeTruthy()
  })

  it('shows trailing phase badge', () => {
    const positions = [{
      side: 'LONG', symbol: 'NIFTY', contract: 'NIFTY 23200 CE',
      entry_px: 100.0, ltp: 130.0, unrealised_pnl_rs: 1500,
      stop_px: 90.0, lot: 50, phase: 'TRAILING' as const,
      cost_rs: 5000, profit_target_px: 130, max_risk_rs: 500,
      rank: 90, quality: 'SHORT_COVERING_BLAST', execution_quality: 'LTP_ONLY',
      quote_age_s: 2, entry_time: '10:00:00',
    }]
    setupApi(makeOverview({ open_positions: positions }))
    render(<OverviewPage />)
    expect(screen.getByText('TRAILING')).toBeTruthy()
  })
})

// ─── Loading and error states ─────────────────────────────────────────────────

describe('Overview: Loading/Error States', () => {
  it('shows loading skeleton when no data', () => {
    mockUseApi.mockReturnValue({
      data: null, loading: true, error: null,
      fetchPhase: 'loading' as const, refetch: vi.fn(),
    })
    render(<OverviewPage />)
    // Loader renders skeleton divs
    const skeletons = document.querySelectorAll('.skeleton')
    expect(skeletons.length).toBeGreaterThan(0)
  })

  it('shows error message on API failure', () => {
    mockUseApi.mockReturnValue({
      data: null, loading: false, error: 'Network error',
      fetchPhase: 'error' as const, refetch: vi.fn(),
    })
    render(<OverviewPage />)
    expect(screen.getByText(/Network error/i)).toBeTruthy()
  })
})

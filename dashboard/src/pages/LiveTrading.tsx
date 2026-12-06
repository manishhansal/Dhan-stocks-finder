/**
 * Live Trading Page — Institutional-grade live execution monitoring.
 *
 * Tabs: Open Positions | Closed Positions | Orders | Comparison | Risk | Settings | Reconciliation
 *
 * Rules:
 * - Never show fabricated data. Explicit disconnected/unavailable states only.
 * - Live trading toggle requires confirmation dialog with real-money acknowledgment.
 * - Emergency stop requires typing "CONFIRM".
 * - Paper and live trading are visually always distinct.
 */
import React, { useState, useCallback } from 'react'
import { useApi } from '../hooks/useApi'
import { fmt, pnlColor } from '../components/Metric'
import type { LiveTradingStatus, OrderStateValue } from '../types'

// ── Shared types ──────────────────────────────────────────────────────────────

interface LiveStatus {
  status: LiveTradingStatus
  emergency_stop_active: boolean
  reconciliation_blocked: boolean
  session_date: string | null
  open_positions_count: number
  closed_positions_count: number
  daily_realized_pnl_rs: number | null
  broker_connection: boolean
  market_status: string
}

interface LiveSummary {
  status: LiveTradingStatus
  emergency_stop: boolean
  reconciliation_blocked: boolean
  session_date: string | null
  open_positions_count: number
  closed_positions_count: number
  failed_trades_count: number
  daily_realized_pnl_rs: number
  daily_unrealized_pnl_rs: number
  daily_total_pnl_rs: number
  live_capital_deployed_rs: number
  total_open_risk_rs: number
  broker_connection: boolean
  funds: { available_balance: number | null; utilized: number | null; refreshed_at: string | null }
  risk_summary: {
    max_live_capital_rs: number; max_premium_per_trade_rs: number
    max_risk_per_trade_rs: number; daily_loss_limit_rs: number
    daily_limit_active: boolean; daily_trades: number; max_trades_per_day: number
    daily_realized_pnl_rs: number; daily_unrealized_pnl_rs: number; daily_total_pnl_rs: number
    max_concurrent: number; max_aggregate_risk_rs: number
  }
  config: Record<string, unknown>
}

interface OpenLiveTrade {
  live_trade_id: string; paper_trade_id: string; trading_symbol: string
  underlying: string; option_type: string; expiry: string; strike: number
  exchange_segment: string; security_id: string; live_entry_time: string
  entry_avg_fill_price: number; entry_requested_qty: number; entry_filled_qty: number
  current_qty: number; current_ltp: number | null; stop_px: number; target_px: number
  invested_premium_rs: number; current_market_value: number | null
  unrealized_pnl_rs: number | null; planned_risk_rs: number; execution_status: string
  paper_entry_price: number; entry_slippage: number; session_date: string
}

interface ClosedLiveTrade {
  live_trade_id: string; paper_trade_id: string; trading_symbol: string
  underlying: string; option_type: string; live_entry_time: string; live_exit_time: string
  entry_avg_fill_price: number; exit_avg_fill_price: number
  entry_filled_qty: number; exit_filled_qty: number
  live_gross_pnl: number; total_charges_rs: number; live_net_pnl: number
  brokerage_rs: number; stt_rs: number; exchange_charges_rs: number
  sebi_charges_rs: number; gst_rs: number; stamp_duty_rs: number
  paper_entry_price: number; paper_exit_price: number
  entry_slippage: number; exit_slippage: number
  paper_exit_reason: string; execution_status: string
  rejection_reason: string; charges_confirmed: boolean; session_date: string
}

interface OrderEvent {
  event_type: string; timestamp_ist: string; broker_order_id: string
  paper_trade_id: string; trading_symbol?: string; transaction_type: string
  requested_qty: number; filled_qty: number; limit_price: number
  avg_fill_price: number; state: string; purpose: string
}

interface ReconciliationEvent {
  run_id: string; timestamp: string; ok: boolean
  issues: string[]; warnings: string[]
  unknown_broker_positions: { security_id: string; trading_symbol: string; net_qty: number }[]
  missing_broker_positions: string[]
  quantity_mismatches: { live_trade_id: string; trading_symbol: string; internal_qty: number; broker_qty: number }[]
}

// ── Helpers ───────────────────────────────────────────────────────────────────

const fmtRs = (n: number | null | undefined): string => {
  if (n == null) return '—'
  const abs = Math.abs(n), sign = n < 0 ? '-' : ''
  if (abs >= 100000) return `${sign}₹${(abs / 100000).toFixed(2)}L`
  if (abs >= 1000)   return `${sign}₹${(abs / 1000).toFixed(1)}K`
  return `${sign}₹${abs.toFixed(2)}`
}
const fmtQty   = (n: number | null | undefined) => n == null ? '—' : n.toFixed(0)
const fmtTime  = (s: string | undefined) => s ? s.slice(11, 19) : '—'
const fmtDate  = (s: string | undefined) => s ? s.slice(0, 10) : '—'

const statusColor = (s: LiveTradingStatus | string): string => {
  switch (s as LiveTradingStatus) {
    case 'ENABLED':                  return '#2ea043'
    case 'EMERGENCY_STOP':           return '#f85149'
    case 'DEGRADED':
    case 'RECONCILIATION_REQUIRED':
    case 'STARTING':
    case 'STOPPING':                 return '#d29922'
    default:                         return '#8b96a5'
  }
}

const statusLabel = (s: LiveTradingStatus | string): string => {
  switch (s as LiveTradingStatus) {
    case 'ENABLED':                  return '● LIVE'
    case 'STARTING':                 return '◌ STARTING'
    case 'STOPPING':                 return '◌ STOPPING'
    case 'DEGRADED':                 return '⚠ DEGRADED'
    case 'EMERGENCY_STOP':           return '🚨 EMERGENCY STOP'
    case 'RECONCILIATION_REQUIRED':  return '⚠ RECONCILE'
    default:                         return '○ DISABLED'
  }
}

function Pill({ label, variant }: { label: string; variant?: 'ok'|'warn'|'bad'|'info'|'' }) {
  return <span className={`pill ${variant ?? ''}`} style={{ fontSize: 10 }}>{label}</span>
}

function StatusPill({ status }: { status: string }) {
  // Exhaustive switch over all known OrderStateValue members so new broker states
  // are caught at review time (they fall through to '' until explicitly classified).
  let v: 'ok' | 'warn' | 'bad' | '' = ''
  switch (status as OrderStateValue) {
    case 'OPEN':
    case 'CLOSED':
    case 'FILLED':
      v = 'ok'; break
    case 'FAILED':
    case 'REJECTED':
    case 'EXPIRED':
      v = 'bad'; break
    case 'PENDING':
    case 'MODIFY_PENDING':
    case 'CANCEL_PENDING':
    case 'PARTIALLY_FILLED':
    case 'SUBMISSION_UNKNOWN':
    case 'CANCELLED':
    case 'RECONCILIATION_REQUIRED':
      v = 'warn'; break
  }
  return <Pill label={status.replace(/_/g, ' ')} variant={v} />
}

// ── Date filter bar ───────────────────────────────────────────────────────────

interface DateFilterProps {
  value: string
  onChange: (d: string) => void
  label?: string
}

function DateFilter({ value, onChange, label = 'Date' }: DateFilterProps) {
  const today = new Date().toISOString().slice(0, 10)
  const presets = [
    { label: 'Today', days: 0 },
    { label: 'Yesterday', days: 1 },
    { label: 'Last 7d', days: 7 },
  ]
  const offset = (d: number) => {
    const dt = new Date(); dt.setDate(dt.getDate() - d)
    return dt.toISOString().slice(0, 10)
  }
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
      <span style={{ color: 'var(--mut)', fontSize: 12 }}>{label}:</span>
      {presets.map(p => (
        <button key={p.label} onClick={() => onChange(offset(p.days))}
          style={{
            background: value === offset(p.days) ? 'var(--b2)' : 'var(--bg3)',
            border: '1px solid var(--line)', borderRadius: 4, padding: '3px 8px',
            color: value === offset(p.days) ? '#fff' : 'var(--mut)', fontSize: 11, cursor: 'pointer',
          }}>
          {p.label}
        </button>
      ))}
      <input type="date" value={value} max={today}
        onChange={e => onChange(e.target.value)}
        style={{
          background: 'var(--bg3)', border: '1px solid var(--line)', borderRadius: 4,
          padding: '3px 8px', color: 'var(--txt)', fontSize: 11,
          colorScheme: 'dark',
        }}
      />
    </div>
  )
}

// ── CSV export ────────────────────────────────────────────────────────────────

function exportCsv(rows: Record<string, unknown>[], filename: string) {
  if (!rows.length) return
  const keys = Object.keys(rows[0])
  const header = keys.join(',')
  const body = rows.map(r => keys.map(k => {
    const v = String(r[k] ?? '')
    return v.includes(',') || v.includes('"') ? `"${v.replace(/"/g, '""')}"` : v
  }).join(',')).join('\n')
  const blob = new Blob([header + '\n' + body], { type: 'text/csv' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = filename
  a.click()
  URL.revokeObjectURL(a.href)
}

// ── Confirmation dialog ───────────────────────────────────────────────────────

function ConfirmDialog({
  title, message, warning, onConfirm, onCancel,
  requireText, confirmLabel = 'Confirm', danger = false,
}: {
  title: string; message: string; warning?: string
  onConfirm: () => void; onCancel: () => void
  requireText?: string; confirmLabel?: string; danger?: boolean
}) {
  const [inputText, setInputText] = React.useState('')
  const canConfirm = !requireText || inputText === requireText
  return (
    <div style={{
      position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.75)',
      display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 1000,
    }}>
      <div style={{
        background: 'var(--bg2)', border: '1px solid var(--line)',
        borderRadius: 12, padding: 28, maxWidth: 500, width: '92%',
      }}>
        <h2 style={{ margin: '0 0 12px', fontSize: 17 }}>{title}</h2>
        <p style={{ color: 'var(--mut)', margin: '0 0 16px', lineHeight: 1.6, fontSize: 14,
                    whiteSpace: 'pre-line' }}>{message}</p>
        {warning && (
          <div style={{
            background: 'rgba(248,81,73,0.08)', border: '1px solid rgba(248,81,73,0.3)',
            borderRadius: 8, padding: '10px 14px', marginBottom: 16, fontSize: 13, color: '#f85149',
          }}>⚠ {warning}</div>
        )}
        {requireText && (
          <div style={{ marginBottom: 16 }}>
            <div style={{ color: 'var(--mut)', fontSize: 12, marginBottom: 6 }}>
              Type <strong style={{ color: 'var(--txt)' }}>{requireText}</strong> to confirm:
            </div>
            <input autoFocus value={inputText} onChange={e => setInputText(e.target.value)}
              style={{
                width: '100%', background: 'var(--bg3)', border: '1px solid var(--line)',
                borderRadius: 6, padding: '8px 12px', color: 'var(--txt)',
                fontSize: 14, fontFamily: 'var(--font-mono)',
              }} placeholder={requireText} />
          </div>
        )}
        <div style={{ display: 'flex', gap: 10, justifyContent: 'flex-end' }}>
          <button onClick={onCancel} style={{
            background: 'transparent', border: '1px solid var(--line)',
            borderRadius: 6, padding: '8px 18px', color: 'var(--txt)', fontSize: 14,
          }}>Cancel</button>
          <button onClick={onConfirm} disabled={!canConfirm} style={{
            background: danger ? '#b91c1c' : '#1f6feb', border: 'none',
            borderRadius: 6, padding: '8px 18px', color: '#fff', fontSize: 14, fontWeight: 600,
            opacity: canConfirm ? 1 : 0.4, cursor: canConfirm ? 'pointer' : 'not-allowed',
          }}>{confirmLabel}</button>
        </div>
      </div>
    </div>
  )
}

// ── Master toggle ─────────────────────────────────────────────────────────────

function LiveMasterToggle({ status, loading, onEnable, onDisable }: {
  status: LiveTradingStatus; loading: boolean; onEnable: () => void; onDisable: () => void
}) {
  // "Active" = user intent is ON (STARTING = mid-enable, ENABLED, DEGRADED)
  const isActive   = (status === 'ENABLED' || status === 'STARTING'
                   || status === 'DEGRADED' || status === 'RECONCILIATION_REQUIRED')
  // "Hard-locked" = cannot toggle at all (STOPPING, EMERGENCY_STOP, action in-flight)
  const isHardLocked = status === 'STOPPING' || status === 'EMERGENCY_STOP' || loading
  // Color: green when fully ENABLED, amber when in-progress, red for emergency, grey for off
  const bgColor = status === 'ENABLED' ? '#2ea043'
    : status === 'STARTING' || status === 'STOPPING' || status === 'DEGRADED' ? '#d29922'
    : status === 'EMERGENCY_STOP' ? '#f85149'
    : '#262d38'

  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
      <div style={{ textAlign: 'right' }}>
        <div style={{ fontSize: 10, color: 'var(--mut)', textTransform: 'uppercase',
                      letterSpacing: 0.6, marginBottom: 2 }}>Live Trading</div>
        <div style={{ fontSize: 13, fontWeight: 700, color: statusColor(status), letterSpacing: 0.5 }}>
          {statusLabel(status)}
        </div>
      </div>
      <button
        onClick={isActive ? onDisable : onEnable}
        disabled={isHardLocked}
        title={isActive ? 'Disable live trading' : 'Enable live trading'}
        style={{
          width: 52, height: 28, borderRadius: 14, border: 'none',
          cursor: isHardLocked ? 'not-allowed' : 'pointer',
          background: bgColor, position: 'relative',
          transition: 'background 0.2s', opacity: isHardLocked ? 0.5 : 1,
        }}>
        {/* Spinner dot when in a transitional state */}
        {(status === 'STARTING' || status === 'STOPPING') ? (
          <div style={{
            width: 14, height: 14, borderRadius: 7,
            border: '2px solid rgba(255,255,255,0.4)',
            borderTopColor: '#fff',
            position: 'absolute', top: 5, left: isActive ? 30 : 4,
            animation: 'spin 0.8s linear infinite',
          }} />
        ) : (
          <div style={{
            width: 20, height: 20, borderRadius: 10, background: '#fff',
            position: 'absolute', top: 2,
            left: isActive ? 26 : 2,
            transition: 'left 0.2s',
          }} />
        )}
      </button>
    </div>
  )
}

// ── Account summary cards ──────────────────────────────────────────────────────

function AccountSummaryCards({ summary }: { summary: LiveSummary | null }) {
  // Show disabled state when: no data yet, explicitly DISABLED, or status missing
  const isDisabled = !summary || !summary.status || summary.status === 'DISABLED'

  if (isDisabled) {
    return (
      <div className="card" style={{ display: 'flex', alignItems: 'center', gap: 14,
                                     marginBottom: 20, padding: '18px 20px' }}>
        <span style={{ fontSize: 24 }}>💤</span>
        <div>
          <div style={{ fontWeight: 600, marginBottom: 4 }}>Live Trading Disabled</div>
          <div style={{ color: 'var(--mut)', fontSize: 13 }}>
            Enable live trading to see account information and broker data.
          </div>
        </div>
      </div>
    )
  }
  const funds  = summary.funds ?? {}
  const risk   = summary.risk_summary ?? {}
  const cfg    = summary.config as Record<string, number>
  const deployed   = summary.live_capital_deployed_rs ?? 0
  const maxCap     = risk?.max_live_capital_rs ?? cfg?.max_live_capital_rs ?? 0
  const remaining  = maxCap - deployed
  const dailyPnl   = risk?.daily_total_pnl_rs ?? 0
  const dailyLimit = risk?.daily_loss_limit_rs ?? 0

  const Card = ({ label, value, sub, color }: { label: string; value: React.ReactNode; sub?: string; color?: string }) => (
    <div className="card">
      <div style={{ fontSize: 10, color: 'var(--mut)', textTransform: 'uppercase', letterSpacing: 0.6, marginBottom: 6 }}>
        {label}
      </div>
      <div style={{ fontSize: 18, fontWeight: 700, fontFamily: 'var(--font-mono)', color: color ?? 'var(--txt)' }}>
        {value}
      </div>
      {sub && <div style={{ fontSize: 11, color: 'var(--mut)', marginTop: 3 }}>{sub}</div>}
    </div>
  )

  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(148px, 1fr))', gap: 10, marginBottom: 20 }}>
      <Card label="Broker Balance"
        value={funds?.available_balance != null
          ? fmtRs(funds.available_balance)
          : <span style={{ color: 'var(--mut)', fontSize: 13 }}>Fetching…</span>}
        sub={funds?.available_balance != null && funds?.utilized != null
          ? `₹${Number(funds.utilized).toLocaleString('en-IN', {maximumFractionDigits:0})} utilized`
          : funds?.refreshed_at ? `Updated ${fmtTime(funds.refreshed_at)}` : 'Connecting to Dhan…'} />
      <Card label="Live Allocation" value={fmtRs(maxCap)} sub="Configured max" />
      <Card label="Deployed Premium" value={fmtRs(deployed)}
        color={deployed > 0 ? '#d29922' : 'var(--txt)'}
        sub={maxCap > 0 ? `${((deployed / maxCap) * 100).toFixed(0)}% of limit` : undefined} />
      <Card label="Remaining Capacity" value={fmtRs(remaining)}
        color={remaining < maxCap * 0.2 ? '#f85149' : '#2ea043'} />
      <Card label="Open Positions" value={String(summary.open_positions_count ?? 0)}
        sub={`of ${(summary.config as Record<string, number>)?.max_concurrent_positions ?? cfg?.max_concurrent_positions ?? 3} max`} />
      <Card label="Today Realized" value={fmt(risk?.daily_realized_pnl_rs)}
        color={pnlColor(risk?.daily_realized_pnl_rs ?? 0)} />
      <Card label="Unrealized" value={fmt(risk?.daily_unrealized_pnl_rs)}
        color={pnlColor(risk?.daily_unrealized_pnl_rs ?? 0)} />
      <Card label="Net P&L"
        value={<>{fmt(dailyPnl)}{risk?.daily_limit_active && <span style={{ fontSize: 10, color: '#f85149', marginLeft: 6 }}>LIMIT</span>}</>}
        color={pnlColor(dailyPnl)} />
    </div>
  )
}

// ── Open positions ─────────────────────────────────────────────────────────────

function OpenPositionsTab({ dateFilter, isEnabled }: { dateFilter: string; isEnabled: boolean }) {
  const { data, loading } = useApi<{ open_positions: OpenLiveTrade[] }>(
    `live-trading/open-positions?date=${dateFilter}`, 6000
  )
  const positions = data?.open_positions ?? []

  if (loading && !positions.length) return <div style={{ color: 'var(--mut)', padding: 24 }}>Loading…</div>
  if (!isEnabled && !positions.length) {
    return (
      <div style={{ color: 'var(--mut)', fontSize: 13, padding: '20px 0' }}>
        Live trading is disabled. No open positions.
      </div>
    )
  }
  if (!positions.length) return <div style={{ color: 'var(--mut)', padding: 24, textAlign: 'center' }}>No open live positions</div>

  return (
    <>
      <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 10 }}>
        <button onClick={() => exportCsv(positions as unknown as Record<string, unknown>[], `live-open-${dateFilter}.csv`)}
          style={{ background: 'var(--bg3)', border: '1px solid var(--line)', borderRadius: 5,
                   padding: '4px 10px', color: 'var(--mut)', fontSize: 11, cursor: 'pointer' }}>
          ↓ Export CSV
        </button>
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table>
          <thead><tr>
            <th>Symbol</th><th>Type</th><th>Strike</th>
            <th>Entry</th><th className="num">Entry Px</th>
            <th className="num">Qty</th><th className="num">LTP</th>
            <th className="num">Stop</th><th className="num">Target</th>
            <th className="num">Premium</th><th className="num">Unrealized</th>
            <th className="num">Slip</th><th>Status</th>
          </tr></thead>
          <tbody>
            {positions.map(p => {
              const pnl = p.unrealized_pnl_rs
              return (
                <tr key={p.live_trade_id}>
                  <td style={{ fontWeight: 600 }}>{p.underlying || p.trading_symbol}</td>
                  <td><span className={p.option_type === 'CE' ? 'g' : 'r'} style={{ fontWeight: 700, fontSize: 12 }}>{p.option_type}</span></td>
                  <td className="num">{p.strike > 0 ? p.strike.toFixed(0) : '—'}</td>
                  <td style={{ color: 'var(--mut)', fontSize: 11 }}>{fmtTime(p.live_entry_time)}</td>
                  <td className="num">₹{p.entry_avg_fill_price.toFixed(2)}</td>
                  <td className="num">{fmtQty(p.current_qty)}</td>
                  <td className="num">
                    {p.current_ltp != null
                      ? <span style={{ color: p.current_ltp > p.entry_avg_fill_price ? '#2ea043' : '#f85149' }}>₹{p.current_ltp.toFixed(2)}</span>
                      : '—'}
                  </td>
                  <td className="num" style={{ color: '#f85149' }}>₹{p.stop_px.toFixed(2)}</td>
                  <td className="num" style={{ color: '#2ea043' }}>₹{p.target_px.toFixed(2)}</td>
                  <td className="num">₹{p.invested_premium_rs.toFixed(0)}</td>
                  <td className="num" style={{ fontWeight: 600, color: pnlColor(pnl ?? 0) }}>
                    {pnl != null ? fmt(pnl) : '—'}
                  </td>
                  <td className="num" style={{ fontSize: 11, color: (p.entry_slippage ?? 0) > 0 ? '#f85149' : 'var(--mut)' }}>
                    {p.entry_slippage != null ? `${p.entry_slippage >= 0 ? '+' : ''}₹${p.entry_slippage.toFixed(2)}` : '—'}
                  </td>
                  <td><StatusPill status={p.execution_status} /></td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </>
  )
}

// ── Closed positions ───────────────────────────────────────────────────────────

function ClosedPositionsTab({ dateFilter }: { dateFilter: string }) {
  const { data, loading } = useApi<{ closed_positions: ClosedLiveTrade[] }>(
    `live-trading/closed-positions?date=${dateFilter}`, 10000
  )
  const positions = data?.closed_positions ?? []

  if (loading && !positions.length) return <div style={{ color: 'var(--mut)', padding: 24 }}>Loading…</div>
  if (!positions.length) return <div style={{ color: 'var(--mut)', padding: 24, textAlign: 'center' }}>No closed live trades for {dateFilter}</div>

  const totalNet = positions.reduce((s, p) => s + (p.live_net_pnl ?? 0), 0)
  const totalChg = positions.reduce((s, p) => s + (p.total_charges_rs ?? 0), 0)
  const wins = positions.filter(p => (p.live_net_pnl ?? 0) > 0).length

  return (
    <>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
        <div style={{ display: 'flex', gap: 20, fontSize: 13 }}>
          <span>Trades: <strong>{positions.length}</strong></span>
          <span>Wins: <strong style={{ color: '#2ea043' }}>{wins}</strong></span>
          <span>Total charges: <strong style={{ color: '#f85149' }}>-₹{totalChg.toFixed(0)}</strong></span>
          <span>Net P&L: <strong style={{ color: pnlColor(totalNet) }}>{fmt(totalNet)}</strong></span>
        </div>
        <button onClick={() => exportCsv(positions as unknown as Record<string, unknown>[], `live-closed-${dateFilter}.csv`)}
          style={{ background: 'var(--bg3)', border: '1px solid var(--line)', borderRadius: 5,
                   padding: '4px 10px', color: 'var(--mut)', fontSize: 11, cursor: 'pointer' }}>
          ↓ Export CSV
        </button>
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table>
          <thead><tr>
            <th>Symbol</th><th>Type</th><th>Entry</th><th>Exit</th>
            <th className="num">Avg Entry</th><th className="num">Avg Exit</th>
            <th className="num">Qty</th><th className="num">Gross</th>
            <th className="num">Charges*</th><th className="num">Net P&L</th>
            <th className="num">Slip In</th><th className="num">Slip Out</th>
            <th>Exit Reason</th><th>Status</th>
          </tr></thead>
          <tbody>
            {positions.map(p => (
              <tr key={p.live_trade_id}>
                <td style={{ fontWeight: 600 }}>{p.underlying || p.trading_symbol}</td>
                <td><span className={p.option_type === 'CE' ? 'g' : 'r'} style={{ fontWeight: 700, fontSize: 12 }}>{p.option_type}</span></td>
                <td style={{ color: 'var(--mut)', fontSize: 11 }}>{fmtTime(p.live_entry_time)}</td>
                <td style={{ color: 'var(--mut)', fontSize: 11 }}>{fmtTime(p.live_exit_time)}</td>
                <td className="num">₹{(p.entry_avg_fill_price ?? 0).toFixed(2)}</td>
                <td className="num">₹{(p.exit_avg_fill_price ?? 0).toFixed(2)}</td>
                <td className="num">{fmtQty(p.exit_filled_qty)}</td>
                <td className="num" style={{ color: pnlColor(p.live_gross_pnl) }}>{fmt(p.live_gross_pnl)}</td>
                <td className="num" style={{ color: '#f85149', fontSize: 11 }}>
                  -₹{(p.total_charges_rs ?? 0).toFixed(0)}
                  {!p.charges_confirmed && <span title="Estimated" style={{ color: '#d29922' }}>~</span>}
                </td>
                <td className="num" style={{ fontWeight: 700, color: pnlColor(p.live_net_pnl) }}>{fmt(p.live_net_pnl)}</td>
                <td className="num" style={{ fontSize: 11, color: (p.entry_slippage ?? 0) > 0 ? '#f85149' : 'var(--mut)' }}>
                  {p.entry_slippage != null ? `${p.entry_slippage >= 0 ? '+' : ''}₹${p.entry_slippage.toFixed(2)}` : '—'}
                </td>
                <td className="num" style={{ fontSize: 11, color: (p.exit_slippage ?? 0) > 0 ? '#f85149' : 'var(--mut)' }}>
                  {p.exit_slippage != null ? `${p.exit_slippage >= 0 ? '+' : ''}₹${p.exit_slippage.toFixed(2)}` : '—'}
                </td>
                <td style={{ fontSize: 11, color: 'var(--mut)' }}>{(p.paper_exit_reason || '—').replace(/_/g, ' ')}</td>
                <td><StatusPill status={p.execution_status} /></td>
              </tr>
            ))}
          </tbody>
        </table>
        <div style={{ fontSize: 10, color: 'var(--mut)', marginTop: 8 }}>
          * Charges marked ~ are estimates. Confirmed charges available from Dhan trade book after settlement.
        </div>
      </div>
    </>
  )
}

// ── Orders tab ─────────────────────────────────────────────────────────────────

function OrdersTab({ dateFilter }: { dateFilter: string }) {
  const { data, loading } = useApi<{ events: OrderEvent[]; count: number }>(
    `live-trading/orders?date=${dateFilter}`, 10000
  )
  const events = data?.events ?? []

  if (loading && !events.length) return <div style={{ color: 'var(--mut)', padding: 24 }}>Loading…</div>
  if (!events.length) return <div style={{ color: 'var(--mut)', padding: 24, textAlign: 'center' }}>No order events for {dateFilter}</div>

  return (
    <>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
        <span style={{ color: 'var(--mut)', fontSize: 12 }}>{events.length} order event(s)</span>
        <button onClick={() => exportCsv(events as unknown as Record<string, unknown>[], `live-orders-${dateFilter}.csv`)}
          style={{ background: 'var(--bg3)', border: '1px solid var(--line)', borderRadius: 5,
                   padding: '4px 10px', color: 'var(--mut)', fontSize: 11, cursor: 'pointer' }}>
          ↓ Export CSV
        </button>
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table>
          <thead><tr>
            <th>Time</th><th>Event</th><th>Symbol</th><th>Side</th>
            <th>Purpose</th><th className="num">Req Qty</th>
            <th className="num">Filled</th><th className="num">Limit Px</th>
            <th className="num">Avg Fill</th><th>Broker ID</th><th>State</th>
          </tr></thead>
          <tbody>
            {events.slice().reverse().map((e, i) => (
              <tr key={i}>
                <td style={{ color: 'var(--mut)', fontSize: 11 }}>{fmtTime(e.timestamp_ist)}</td>
                <td style={{ fontSize: 11 }}>{e.event_type.replace(/_/g, ' ')}</td>
                <td style={{ fontWeight: 600, fontSize: 12 }}>{e.trading_symbol || '—'}</td>
                <td><span className={e.transaction_type === 'BUY' ? 'g' : 'r'}>{e.transaction_type}</span></td>
                <td style={{ fontSize: 11, color: 'var(--mut)' }}>{e.purpose}</td>
                <td className="num">{fmtQty(e.requested_qty)}</td>
                <td className="num">{fmtQty(e.filled_qty)}</td>
                <td className="num">₹{(e.limit_price ?? 0).toFixed(2)}</td>
                <td className="num">{(e.avg_fill_price ?? 0) > 0 ? `₹${e.avg_fill_price.toFixed(2)}` : '—'}</td>
                <td style={{ fontSize: 10, fontFamily: 'var(--font-mono)', color: 'var(--mut)' }}>
                  {e.broker_order_id ? e.broker_order_id.slice(0, 12) : '—'}
                </td>
                <td><StatusPill status={e.state} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}

// ── Paper vs Live comparison ───────────────────────────────────────────────────

function ComparisonTab({ dateFilter }: { dateFilter: string }) {
  const { data, loading } = useApi<{
    comparison: {
      live_trade_id: string; paper_trade_id: string; trading_symbol: string
      paper_entry_price: number; live_entry_price: number; entry_slippage: number
      paper_exit_price: number; live_exit_price: number; exit_slippage: number
      paper_exit_reason: string; live_gross_pnl: number
      total_charges_rs: number; live_net_pnl: number
    }[]
  }>('live-trading/comparison', 15000)

  const rows = (data?.comparison ?? []).filter(r =>
    !dateFilter || r.trading_symbol !== undefined
  )

  if (loading && !rows.length) return <div style={{ color: 'var(--mut)', padding: 24 }}>Loading…</div>
  if (!rows.length) {
    return (
      <div style={{ color: 'var(--mut)', padding: 24, textAlign: 'center' }}>
        No completed trades to compare yet. Comparison is available after live trades close.
      </div>
    )
  }

  const avgEntrySlip = rows.length ? rows.reduce((s, r) => s + (r.entry_slippage ?? 0), 0) / rows.length : 0
  const avgExitSlip  = rows.length ? rows.reduce((s, r) => s + (r.exit_slippage ?? 0), 0) / rows.length : 0
  const totalNet     = rows.reduce((s, r) => s + (r.live_net_pnl ?? 0), 0)

  return (
    <>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))',
                    gap: 10, marginBottom: 16 }}>
        {[
          { label: 'Trades Compared', value: rows.length },
          { label: 'Avg Entry Slippage', value: `${avgEntrySlip >= 0 ? '+' : ''}₹${avgEntrySlip.toFixed(2)}`,
            color: avgEntrySlip > 0 ? '#f85149' : '#2ea043' },
          { label: 'Avg Exit Slippage', value: `${avgExitSlip >= 0 ? '+' : ''}₹${avgExitSlip.toFixed(2)}`,
            color: avgExitSlip > 0 ? '#f85149' : '#2ea043' },
          { label: 'Total Live Net P&L', value: fmt(totalNet), color: pnlColor(totalNet) },
        ].map(c => (
          <div key={c.label} className="card">
            <div style={{ fontSize: 10, color: 'var(--mut)', textTransform: 'uppercase', letterSpacing: 0.6, marginBottom: 6 }}>{c.label}</div>
            <div style={{ fontSize: 18, fontWeight: 700, fontFamily: 'var(--font-mono)', color: (c as { color?: string }).color ?? 'var(--txt)' }}>
              {c.value}
            </div>
          </div>
        ))}
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table>
          <thead><tr>
            <th>Symbol</th>
            <th className="num">Paper Entry</th><th className="num">Live Entry</th><th className="num">Entry Slip</th>
            <th className="num">Paper Exit</th><th className="num">Live Exit</th><th className="num">Exit Slip</th>
            <th className="num">Live Gross</th><th className="num">Charges</th><th className="num">Live Net</th>
            <th>Exit Reason</th>
          </tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.live_trade_id}>
                <td style={{ fontWeight: 600 }}>{r.trading_symbol}</td>
                <td className="num">₹{(r.paper_entry_price ?? 0).toFixed(2)}</td>
                <td className="num">₹{(r.live_entry_price ?? 0).toFixed(2)}</td>
                <td className="num" style={{ color: (r.entry_slippage ?? 0) > 0 ? '#f85149' : '#2ea043', fontSize: 11 }}>
                  {r.entry_slippage != null ? `${r.entry_slippage >= 0 ? '+' : ''}₹${r.entry_slippage.toFixed(2)}` : '—'}
                </td>
                <td className="num">₹{(r.paper_exit_price ?? 0).toFixed(2)}</td>
                <td className="num">₹{(r.live_exit_price ?? 0).toFixed(2)}</td>
                <td className="num" style={{ color: (r.exit_slippage ?? 0) > 0 ? '#f85149' : '#2ea043', fontSize: 11 }}>
                  {r.exit_slippage != null ? `${r.exit_slippage >= 0 ? '+' : ''}₹${r.exit_slippage.toFixed(2)}` : '—'}
                </td>
                <td className="num" style={{ color: pnlColor(r.live_gross_pnl) }}>{fmt(r.live_gross_pnl)}</td>
                <td className="num" style={{ color: '#f85149', fontSize: 11 }}>-₹{(r.total_charges_rs ?? 0).toFixed(0)}</td>
                <td className="num" style={{ fontWeight: 700, color: pnlColor(r.live_net_pnl) }}>{fmt(r.live_net_pnl)}</td>
                <td style={{ fontSize: 11, color: 'var(--mut)' }}>{(r.paper_exit_reason || '—').replace(/_/g, ' ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div style={{ marginTop: 12, padding: '10px 14px', background: 'var(--bg3)',
                    borderRadius: 8, fontSize: 12, color: 'var(--mut)', lineHeight: 1.6 }}>
        ⚠ Paper P&L and live P&L are tracked independently. Paper performance does NOT predict live performance.
        Live performance includes actual slippage, partial fills, brokerage, STT, exchange charges and stamp duty.
      </div>
    </>
  )
}

// ── Risk panel ─────────────────────────────────────────────────────────────────

function RiskTab({ summary }: { summary: LiveSummary | null }) {
  if (!summary) return <div style={{ color: 'var(--mut)', padding: 24 }}>No data</div>
  const risk = summary.risk_summary ?? {}
  const cfg  = (summary.config ?? {}) as Record<string, number>
  const dailyPnl   = risk?.daily_total_pnl_rs ?? 0
  // daily_loss_limit_rs comes from backend as negative number; fallback to config default
  const dailyLimitRaw = risk?.daily_loss_limit_rs ?? -(cfg?.max_daily_loss_rs ?? 5000)
  const dailyLimit = Math.abs(dailyLimitRaw)
  const pct = dailyLimit > 0 ? Math.min(100, (Math.abs(Math.min(0, dailyPnl)) / dailyLimit) * 100) : 0

  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(230px, 1fr))', gap: 10 }}>
      <div className="card">
        <h2>Daily Loss Limit</h2>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8, fontSize: 14 }}>
          <span style={{ color: pnlColor(dailyPnl) }}>{fmt(dailyPnl)}</span>
          <span style={{ color: 'var(--mut)' }}>limit: {fmtRs(dailyLimit)}</span>
        </div>
        <div style={{ height: 4, background: 'var(--bg3)', borderRadius: 2, overflow: 'hidden' }}>
          <div style={{
            height: '100%', borderRadius: 2, transition: 'width 0.3s',
            background: pct > 80 ? '#f85149' : pct > 50 ? '#d29922' : '#2ea043',
            width: `${pct}%`,
          }} />
        </div>
        {risk?.daily_limit_active && (
          <div style={{ color: '#f85149', fontSize: 12, marginTop: 8, fontWeight: 600 }}>
            DAILY LIMIT REACHED — New entries blocked
          </div>
        )}
      </div>

      <div className="card">
        <h2>Positions</h2>
        {[
          ['Open positions', `${summary.open_positions_count ?? 0} / ${risk?.max_concurrent ?? cfg?.max_concurrent_positions ?? 3}`],
          ["Today's trades", `${risk?.daily_trades ?? 0} / ${risk?.max_trades_per_day ?? cfg?.max_trades_per_day ?? 10}`],
          ['Open risk', fmtRs(summary.total_open_risk_rs ?? 0)],
        ].map(([k, v]) => (
          <div key={k} style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6, fontSize: 13 }}>
            <span style={{ color: 'var(--mut)' }}>{k}</span>
            <span>{v}</span>
          </div>
        ))}
      </div>

      <div className="card">
        <h2>Capital Limits</h2>
        {[
          ['Max allocation',     fmtRs(risk?.max_live_capital_rs     ?? cfg?.max_live_capital_rs     ?? 75000)],
          ['Max per trade',      fmtRs(risk?.max_premium_per_trade_rs ?? cfg?.max_premium_per_trade_rs ?? 20000)],
          ['Max risk/trade',     fmtRs(risk?.max_risk_per_trade_rs    ?? cfg?.max_risk_per_trade_rs    ?? 1000)],
          ['Max aggregate risk', fmtRs(risk?.max_aggregate_risk_rs    ?? cfg?.max_aggregate_risk_rs    ?? 5000)],
        ].map(([k, v]) => (
          <div key={k} style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6, fontSize: 13 }}>
            <span style={{ color: 'var(--mut)' }}>{k}</span>
            <span>{v}</span>
          </div>
        ))}
      </div>

      <div className="card">
        <h2>Execution Limits</h2>
        {[
          ['Max quote age',     `${cfg?.max_quote_age_s     ?? 30}s`],
          ['Max spread',        `${cfg?.max_spread_pct       ?? 3}%`],
          ['Max slippage',      `${cfg?.max_slippage_pct     ?? 1}%`],
          ['Order timeout',     `${cfg?.max_order_timeout_s  ?? 90}s`],
          ['Reprice attempts',  `${cfg?.max_reprice_attempts ?? 2}`],
        ].map(([k, v]) => (
          <div key={k} style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 6, fontSize: 13 }}>
            <span style={{ color: 'var(--mut)' }}>{k}</span>
            <span>{v}</span>
          </div>
        ))}
      </div>

      {(summary.emergency_stop || summary.reconciliation_blocked) && (
        <div className="card" style={{ borderColor: '#f85149' }}>
          <h2 style={{ color: '#f85149' }}>⚠ Active Alerts</h2>
          {summary.emergency_stop && (
            <div style={{ color: '#f85149', fontSize: 13, marginBottom: 6 }}>
              🚨 Emergency stop active — all new entries blocked
            </div>
          )}
          {summary.reconciliation_blocked && (
            <div style={{ color: '#d29922', fontSize: 13 }}>
              ⚠ Reconciliation issue — resolve before resuming trading
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── Settings panel ─────────────────────────────────────────────────────────────

function SettingsTab() {
  const { data: cfgData, refetch } = useApi<{ config: Record<string, unknown> }>('live-trading/config', 0)
  const [form, setForm] = React.useState<Record<string, string>>({})
  const [saving, setSaving] = React.useState(false)
  const [saveMsg, setSaveMsg] = React.useState<{ ok: boolean; text: string } | null>(null)

  const cfg = cfgData?.config ?? {}

  const fields: { key: string; label: string; unit?: string; desc?: string }[] = [
    { key: 'max_live_capital_rs',       label: 'Max Live Capital',       unit: '₹', desc: 'Maximum total capital allocated to live trading' },
    { key: 'max_premium_per_trade_rs',  label: 'Max Premium / Trade',    unit: '₹', desc: 'Max option premium per single live trade' },
    { key: 'max_risk_per_trade_rs',     label: 'Max Risk / Trade',       unit: '₹', desc: 'Max planned loss per live trade (stop × qty)' },
    { key: 'max_daily_loss_rs',         label: 'Max Daily Loss',         unit: '₹', desc: 'Daily loss limit — blocks new entries when reached' },
    { key: 'max_aggregate_risk_rs',     label: 'Max Aggregate Risk',     unit: '₹', desc: 'Sum of all open trade planned risks' },
    { key: 'max_concurrent_positions',  label: 'Max Concurrent Trades',  unit: '',  desc: 'Maximum open live positions at once' },
    { key: 'max_trades_per_day',        label: 'Max Trades / Day',       unit: '',  desc: 'Maximum live trades opened per session' },
    { key: 'max_orders_per_day',        label: 'Max Orders / Day',       unit: '',  desc: 'Maximum orders placed (entries + exits + modifications)' },
    { key: 'max_quote_age_s',           label: 'Max Quote Age',          unit: 's', desc: 'Reject entry if option quote is older than this' },
    { key: 'max_spread_pct',            label: 'Max Spread',             unit: '%', desc: 'Reject entry if bid/ask spread exceeds this %' },
    { key: 'max_slippage_pct',          label: 'Max Slippage',           unit: '%', desc: 'Maximum acceptable entry/exit slippage' },
    { key: 'max_order_timeout_s',       label: 'Order Timeout',          unit: 's', desc: 'Cancel unfilled entry order after this many seconds' },
    { key: 'last_entry_time',           label: 'Last Entry Time',        unit: 'IST', desc: 'No new entries after this time' },
    { key: 'square_off_time',           label: 'Square-Off Time',        unit: 'IST', desc: 'Begin session-end exit at this time' },
  ]

  const handleSave = async () => {
    setSaving(true); setSaveMsg(null)
    try {
      const payload: Record<string, unknown> = { ...cfg }
      for (const [k, v] of Object.entries(form)) {
        const num = parseFloat(v)
        payload[k] = isNaN(num) ? v : num
      }
      const r = await fetch('/api/v1/live-trading/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      const res = await r.json()
      if (r.ok) {
        setSaveMsg({ ok: true, text: 'Settings saved successfully.' })
        setForm({})
        refetch()
      } else {
        setSaveMsg({ ok: false, text: res.error ?? (res.details ?? []).join('; ') })
      }
    } catch { setSaveMsg({ ok: false, text: 'Network error' }) }
    finally { setSaving(false) }
  }

  const getVal = (key: string): string => {
    // Return the user's pending edit first, then the loaded config value,
    // then an empty string — never "undefined".
    if (form[key] !== undefined) return form[key]
    const v = cfg[key]
    if (v === undefined || v === null) return ''
    return String(v)
  }

  return (
    <div style={{ maxWidth: 700 }}>
      <div style={{ marginBottom: 16, fontSize: 13, color: 'var(--mut)', lineHeight: 1.6 }}>
        Live trading risk and capital configuration. Defaults match paper trading settings.
        Changes take effect on the next poll cycle.
        All limits are validated server-side — the frontend cannot bypass them.
      </div>
      {saveMsg && (
        <div style={{
          background: saveMsg.ok ? 'rgba(46,160,67,0.1)' : 'rgba(248,81,73,0.1)',
          border: `1px solid ${saveMsg.ok ? '#2ea043' : '#f85149'}`,
          borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13,
          color: saveMsg.ok ? '#2ea043' : '#f85149',
        }}>{saveMsg.ok ? '✓ ' : '✗ '}{saveMsg.text}</div>
      )}
      <div style={{ display: 'grid', gap: 12 }}>
        {fields.map(f => (
          <div key={f.key} style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: 12, alignItems: 'center' }}>
            <div>
              <label style={{ fontSize: 13, fontWeight: 500 }}>{f.label}</label>
              {f.desc && <div style={{ fontSize: 11, color: 'var(--mut)', marginTop: 2 }}>{f.desc}</div>}
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
              {f.unit && f.unit !== 'IST' && <span style={{ color: 'var(--mut)', fontSize: 12 }}>{f.unit}</span>}
              <input value={getVal(f.key)} onChange={e => setForm(p => ({ ...p, [f.key]: e.target.value }))}
                style={{
                  width: f.unit === 'IST' ? 90 : 100, background: 'var(--bg3)',
                  border: form[f.key] !== undefined ? '1px solid var(--b)' : '1px solid var(--line)',
                  borderRadius: 6, padding: '5px 8px', color: 'var(--txt)', fontSize: 13,
                  textAlign: 'right', fontFamily: 'var(--font-mono)',
                }}
              />
            </div>
          </div>
        ))}
      </div>
      <div style={{ marginTop: 20, display: 'flex', gap: 10 }}>
        <button onClick={handleSave} disabled={saving || Object.keys(form).length === 0}
          style={{
            background: '#1f6feb', border: 'none', borderRadius: 6, padding: '9px 20px',
            color: '#fff', fontSize: 14, fontWeight: 600,
            opacity: (saving || Object.keys(form).length === 0) ? 0.4 : 1,
            cursor: (saving || Object.keys(form).length === 0) ? 'not-allowed' : 'pointer',
          }}>
          {saving ? 'Saving…' : 'Save Settings'}
        </button>
        {Object.keys(form).length > 0 && (
          <button onClick={() => setForm({})}
            style={{ background: 'transparent', border: '1px solid var(--line)', borderRadius: 6,
                     padding: '9px 16px', color: 'var(--mut)', fontSize: 14, cursor: 'pointer' }}>
            Reset
          </button>
        )}
      </div>
    </div>
  )
}

// ── Reconciliation panel ───────────────────────────────────────────────────────

function ReconciliationTab({ dateFilter }: { dateFilter: string }) {
  const { data, loading, refetch } = useApi<{ events: ReconciliationEvent[]; reconciliation_blocked?: boolean }>(
    `live-trading/reconciliation?date=${dateFilter}`, 15000
  )
  const [requesting, setRequesting] = React.useState(false)

  const events = (data?.events ?? []).slice(-10).reverse()
  const latest = events[0]

  const handleRequestReconcile = async () => {
    setRequesting(true)
    try {
      await fetch('/api/v1/live-trading/reconcile', { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) })
      setTimeout(refetch, 2000)
    } finally { setRequesting(false) }
  }

  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start',
                    marginBottom: 16 }}>
        <div style={{ fontSize: 13, color: 'var(--mut)', maxWidth: 500, lineHeight: 1.6 }}>
          Reconciliation compares QuantEdge internal records with Dhan broker positions, orders,
          and trade book. Runs on startup, before each entry, and every 60 seconds during market hours.
        </div>
        <button onClick={handleRequestReconcile} disabled={requesting}
          style={{ background: 'var(--bg3)', border: '1px solid var(--line)', borderRadius: 6,
                   padding: '7px 14px', color: 'var(--txt)', fontSize: 13, cursor: 'pointer' }}>
          {requesting ? 'Requesting…' : '↺ Reconcile Now'}
        </button>
      </div>

      {data?.reconciliation_blocked && (
        <div style={{ background: 'rgba(248,81,73,0.08)', border: '1px solid rgba(248,81,73,0.3)',
                      borderRadius: 8, padding: '10px 14px', marginBottom: 14,
                      fontSize: 13, color: '#f85149' }}>
          ⚠ Reconciliation issue — new live entries are blocked. Resolve below.
        </div>
      )}

      {latest && (
        <div className="card" style={{ marginBottom: 14 }}>
          <h2>Latest Reconciliation Run</h2>
          <div style={{ display: 'flex', gap: 12, marginBottom: 12, flexWrap: 'wrap' }}>
            <Pill label={latest.ok ? '✓ MATCHED' : `✗ ${latest.issues?.length} ISSUE(S)`}
              variant={latest.ok ? 'ok' : 'bad'} />
            <span style={{ color: 'var(--mut)', fontSize: 12 }}>{fmtTime(latest.timestamp)} IST</span>
          </div>
          {latest.issues?.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6, color: '#f85149' }}>Issues:</div>
              {latest.issues.map((issue, i) => (
                <div key={i} style={{ fontSize: 12, color: '#f85149', marginBottom: 3 }}>• {issue}</div>
              ))}
            </div>
          )}
          {latest.warnings?.length > 0 && (
            <div style={{ marginBottom: 10 }}>
              <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6, color: '#d29922' }}>Warnings:</div>
              {latest.warnings.map((w, i) => (
                <div key={i} style={{ fontSize: 12, color: '#d29922', marginBottom: 3 }}>• {w}</div>
              ))}
            </div>
          )}
          {latest.unknown_broker_positions?.length > 0 && (
            <div style={{ marginTop: 10 }}>
              <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6, color: '#d29922' }}>
                Unknown broker positions ({latest.unknown_broker_positions.length}):
              </div>
              {latest.unknown_broker_positions.map((p, i) => (
                <div key={i} style={{ fontSize: 12, color: 'var(--mut)', marginBottom: 3,
                                      fontFamily: 'var(--font-mono)' }}>
                  {p.trading_symbol} qty={p.net_qty} sid={p.security_id}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {events.length > 1 && (
        <div className="card">
          <h2>Recent History</h2>
          <table>
            <thead><tr>
              <th>Time</th><th>Result</th><th>Issues</th><th>Warnings</th><th>Unknown Positions</th>
            </tr></thead>
            <tbody>
              {events.map((e, i) => (
                <tr key={i}>
                  <td style={{ fontSize: 11, color: 'var(--mut)' }}>{fmtTime(e.timestamp)}</td>
                  <td><Pill label={e.ok ? 'OK' : 'FAIL'} variant={e.ok ? 'ok' : 'bad'} /></td>
                  <td className="num">{e.issues?.length ?? 0}</td>
                  <td className="num">{e.warnings?.length ?? 0}</td>
                  <td className="num">{e.unknown_broker_positions?.length ?? 0}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {loading && !events.length && <div style={{ color: 'var(--mut)', padding: 24 }}>Loading reconciliation history…</div>}
      {!loading && !events.length && <div style={{ color: 'var(--mut)', padding: 24, textAlign: 'center' }}>No reconciliation records for {dateFilter}</div>}
    </div>
  )
}

// ── Main page ──────────────────────────────────────────────────────────────────

type TabId = 'open' | 'closed' | 'orders' | 'comparison' | 'risk' | 'settings' | 'reconcile'

export function LiveTradingPage() {
  const today = new Date().toISOString().slice(0, 10)
  const [tab, setTab]           = useState<TabId>('open')
  const [dateFilter, setDateFilter] = useState(today)
  const [showEnable, setShowEnable]       = useState(false)
  const [showDisable, setShowDisable]     = useState(false)
  const [showEmergency, setShowEmergency] = useState(false)
  const [actionLoading, setActionLoading] = useState(false)
  const [actionError, setActionError]     = useState<string | null>(null)
  const [actionMessage, setActionMessage] = useState<string | null>(null)

  const { data: status, refetch: refreshStatus } = useApi<LiveStatus>('live-trading/status', 5000)
  const { data: summary, refetch: refreshSummary } = useApi<LiveSummary>('live-trading/summary', 8000)
  const { data: engineData } = useApi<{
    engine_active: boolean; engine_note: string; last_heartbeat_s: number | null
  }>('live-trading/engine-status', 10000)

  const liveStatus   = status?.status ?? 'DISABLED'
  const isEnabled    = liveStatus === 'ENABLED'
  const isStarting   = liveStatus === 'STARTING'
  const engineActive = engineData?.engine_active ?? false

  const refreshAll = useCallback(() => { refreshStatus(); refreshSummary() }, [refreshStatus, refreshSummary])

  // After STARTING, poll quickly (every 3s) until ENABLED or DISABLED
  React.useEffect(() => {
    if (!isStarting) return
    const id = setInterval(() => { refreshStatus() }, 3000)
    // Stop aggressive polling after 30s
    const stop = setTimeout(() => clearInterval(id), 30000)
    return () => { clearInterval(id); clearTimeout(stop) }
  }, [isStarting, refreshStatus])

  const post = async (endpoint: string, body: Record<string, unknown>) => {
    setActionLoading(true); setActionError(null); setActionMessage(null)
    try {
      const r = await fetch(`/api/v1/live-trading/${endpoint}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      })
      const d = await r.json()
      if (!r.ok) {
        setActionError(d.message || d.error || `${endpoint} failed`)
      } else {
        // Show informational or broker message
        const infoMsg = d.broker_message || d.message
        if (infoMsg && d.status !== 'DISABLED') {
          setActionMessage(infoMsg)
        }
        // Refresh immediately — server already wrote new state
        setTimeout(refreshAll, 200)
        // Also refresh at 3s and 8s to catch engine processing
        setTimeout(refreshAll, 3000)
        setTimeout(refreshAll, 8000)
      }
    } catch { setActionError('Network error') }
    finally { setActionLoading(false) }
  }

  // Clear informational message once broker data has arrived
  React.useEffect(() => {
    if (summary?.funds?.available_balance != null && actionMessage) {
      setActionMessage(null)
    }
  }, [summary?.funds?.available_balance])
  React.useEffect(() => {
    if (liveStatus !== 'ENABLED' && liveStatus !== 'STARTING') return
    const refreshAccount = async () => {
      try {
        await fetch('/api/v1/live-trading/refresh-account', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}),
        })
        refreshSummary()
      } catch { /* non-critical */ }
    }
    refreshAccount() // immediate fetch when going active
    const id = setInterval(refreshAccount, 60000)
    return () => clearInterval(id)
  }, [liveStatus, refreshSummary])
  const tabs: { id: TabId; label: string; badge?: number }[] = [
    { id: 'open',        label: 'Open Positions', badge: status?.open_positions_count },
    { id: 'closed',      label: 'Closed',         badge: status?.closed_positions_count },
    { id: 'orders',      label: 'Orders' },
    { id: 'comparison',  label: 'vs Paper' },
    { id: 'risk',        label: 'Risk' },
    { id: 'settings',    label: 'Settings' },
    { id: 'reconcile',   label: 'Reconciliation' },
  ]

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1600, margin: '0 auto' }}>

      {/* ── Header ── */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start',
                    marginBottom: 20, flexWrap: 'wrap', gap: 12 }}>
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 4 }}>
            <h1 style={{ margin: 0, fontSize: 20, fontWeight: 700 }}>Live Trading</h1>
            <span className="pill bad" style={{ fontSize: 11, fontWeight: 700 }}>REAL MONEY</span>
          </div>
          <div style={{ color: 'var(--mut)', fontSize: 13, display: 'flex', gap: 14, flexWrap: 'wrap' }}>
            <span>
              {status?.market_status === 'OPEN'
                ? <span style={{ color: '#2ea043' }}>● Market Open</span>
                : <span>Market: {status?.market_status ?? '—'}</span>}
            </span>
            {status?.session_date && <span>Session: {status.session_date}</span>}
            {status?.broker_connection
              ? <span style={{ color: '#2ea043' }}>● Dhan Connected</span>
              : <span style={{ color: 'var(--mut)' }}>○ Dhan Disconnected</span>}
            {/* Engine status — only show when live trading is active */}
            {(isEnabled || isStarting) && (
              engineActive
                ? <span style={{ color: '#2ea043' }}>⚙ Engine Running</span>
                : <span style={{ color: '#d29922', cursor: 'default' }}
                    title="Start with: python3 -m quantedge --auto">
                    ⚙ Engine Offline
                  </span>
            )}
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }}>
          {(isEnabled || isStarting) && (
            <button onClick={() => setShowEmergency(true)}
              style={{ background: 'rgba(248,81,73,0.1)', border: '1px solid #f85149',
                       borderRadius: 6, padding: '7px 14px', color: '#f85149', fontSize: 13, fontWeight: 600 }}>
              🚨 Emergency Stop
            </button>
          )}
          <LiveMasterToggle status={liveStatus} loading={actionLoading}
            onEnable={() => setShowEnable(true)} onDisable={() => setShowDisable(true)} />
          <button onClick={refreshAll} title="Refresh"
            style={{ background: 'var(--bg2)', border: '1px solid var(--line)', borderRadius: 6,
                     padding: '7px 10px', color: 'var(--mut)', fontSize: 14, cursor: 'pointer' }}>
            ↺
          </button>
        </div>
      </div>

      {/* ── Action error ── */}
      {actionError && (
        <div style={{ background: 'rgba(248,81,73,0.08)', border: '1px solid rgba(248,81,73,0.3)',
                      borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13,
                      color: '#f85149', display: 'flex', justifyContent: 'space-between' }}>
          <span>⚠ {actionError}</span>
          <button onClick={() => setActionError(null)}
            style={{ background: 'none', border: 'none', color: '#f85149', cursor: 'pointer' }}>×</button>
        </div>
      )}

      {/* ── Status banner — only for genuine problems ───────────────────── */}
      {(liveStatus === 'STARTING' || liveStatus === 'ENABLED') && (() => {
        const funds = summary?.funds
        const hasBrokerData = funds?.available_balance != null
        // Only show a banner when credentials are genuinely missing/invalid
        // and broker data hasn't arrived. Engine-offline is shown in the header chip.
        if (!hasBrokerData && liveStatus === 'STARTING') {
          return (
            <div style={{
              background: 'rgba(248,81,73,0.08)', border: '1px solid rgba(248,81,73,0.3)',
              borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13, color: '#f85149',
            }}>
              ⚠ Unable to connect to Dhan. Check credentials in{' '}
              <code style={{ fontFamily: 'var(--font-mono)', background: 'rgba(255,255,255,0.08)',
                             padding: '1px 5px', borderRadius: 3 }}>.env</code>
              {' '}and restart the dashboard.
              <span style={{ display: 'block', marginTop: 5, fontFamily: 'var(--font-mono)',
                             fontSize: 11, color: 'var(--mut)' }}>
                DHAN_CLIENT_ID=your_id &nbsp; DHAN_ACCESS_TOKEN=your_token
              </span>
            </div>
          )
        }
        return null
      })()}

      {/* ── Informational message from server ── */}
      {actionMessage && !actionError && (
        <div style={{ background: 'rgba(88,166,255,0.08)', border: '1px solid rgba(88,166,255,0.3)',
                      borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13,
                      color: 'var(--b)', display: 'flex', justifyContent: 'space-between' }}>
          <span>ℹ {actionMessage}</span>
          <button onClick={() => setActionMessage(null)}
            style={{ background: 'none', border: 'none', color: 'var(--b)', cursor: 'pointer' }}>×</button>
        </div>
      )}

      {/* ── Reconciliation warning ── */}
      {status?.reconciliation_blocked && (
        <div style={{ background: 'rgba(210,153,34,0.08)', border: '1px solid rgba(210,153,34,0.3)',
                      borderRadius: 8, padding: '10px 14px', marginBottom: 14, fontSize: 13, color: '#d29922' }}>
          ⚠ Reconciliation issue detected. New live entries are blocked. Go to the Reconciliation tab.
        </div>
      )}

      {/* ── Account summary ── */}
      <AccountSummaryCards summary={summary ?? null} />

      {/* ── Date filter + tabs ── */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                    marginBottom: 0, flexWrap: 'wrap', gap: 10 }}>
        <div style={{ display: 'flex', gap: 2, overflowX: 'auto', flexShrink: 0 }}>
          {tabs.map(t => (
            <button key={t.id} onClick={() => setTab(t.id)}
              style={{
                background: 'transparent', border: 'none',
                borderBottom: tab === t.id ? '2px solid var(--b)' : '2px solid transparent',
                padding: '8px 14px', color: tab === t.id ? 'var(--b)' : 'var(--mut)',
                fontSize: 13, fontWeight: tab === t.id ? 600 : 400, cursor: 'pointer', whiteSpace: 'nowrap',
              }}>
              {t.label}
              {t.badge !== undefined && t.badge > 0 && (
                <span style={{ marginLeft: 5, background: tab === t.id ? 'rgba(88,166,255,0.15)' : 'var(--bg3)',
                                borderRadius: 10, padding: '1px 7px', fontSize: 10 }}>
                  {t.badge}
                </span>
              )}
            </button>
          ))}
        </div>
        {tab !== 'settings' && tab !== 'risk' && (
          <DateFilter value={dateFilter} onChange={setDateFilter} />
        )}
      </div>
      <div style={{ height: 1, background: 'var(--line)', marginBottom: 16 }} />

      {/* ── Tab content ── */}
      <div className="card">
        {tab === 'open'       && <OpenPositionsTab   dateFilter={dateFilter} isEnabled={isEnabled} />}
        {tab === 'closed'     && <ClosedPositionsTab dateFilter={dateFilter} />}
        {tab === 'orders'     && <OrdersTab          dateFilter={dateFilter} />}
        {tab === 'comparison' && <ComparisonTab      dateFilter={dateFilter} />}
        {tab === 'risk'       && <RiskTab            summary={summary ?? null} />}
        {tab === 'settings'   && <SettingsTab />}
        {tab === 'reconcile'  && <ReconciliationTab  dateFilter={dateFilter} />}
      </div>

      {/* ── Dialogs ── */}
      {showEnable && (
        <ConfirmDialog
          title="Enable LIVE TRADING?"
          message={
            "Real-money orders will be placed through your Dhan account when eligible " +
            "paper trades are opened.\n\n" +
            "Live executions may differ from paper executions due to price movement, " +
            "spreads, liquidity, slippage, partial fills and order rejection.\n\n" +
            "Do you want to enable live trading?"
          }
          warning="Real money will be used. Orders cannot be recalled once submitted to the exchange."
          onConfirm={() => { setShowEnable(false); post('enable', { confirmed: true, acknowledged_real_money: true }) }}
          onCancel={() => setShowEnable(false)}
          confirmLabel="Enable Live Trading"
        />
      )}
      {showDisable && (
        <ConfirmDialog
          title="Disable Live Trading?"
          message={
            "New live entries will be blocked immediately.\n" +
            "Open positions remain monitored — exit orders will be submitted when paper trades exit.\n\n" +
            "Live trading will not abandon open positions."
          }
          onConfirm={() => { setShowDisable(false); post('disable', { reason: 'USER_REQUEST' }) }}
          onCancel={() => setShowDisable(false)}
          confirmLabel="Disable"
        />
      )}
      {showEmergency && (
        <ConfirmDialog
          title="Emergency Stop"
          message={
            "Emergency stop will:\n" +
            "• Block all new live entries immediately\n" +
            "• Cancel pending entry orders\n" +
            "• Continue monitoring open positions\n\n" +
            "This does NOT guarantee positions are closed.\n" +
            "Verify your open positions at the Dhan dashboard."
          }
          warning={
            "EMERGENCY STOP ≠ SQUARE OFF. " +
            "Open positions remain open unless you explicitly request square-off."
          }
          requireText="CONFIRM"
          onConfirm={() => { setShowEmergency(false); post('emergency-stop', { confirmed: true }) }}
          onCancel={() => setShowEmergency(false)}
          confirmLabel="Activate Emergency Stop"
          danger
        />
      )}
    </div>
  )
}

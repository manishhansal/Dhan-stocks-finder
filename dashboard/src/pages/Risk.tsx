import React from 'react'
import { useApi } from '../hooks/useApi'
import { Metric, fmt } from '../components/Metric'
import type { RiskStatus } from '../types'

export function RiskPage() {
  const { data } = useApi<RiskStatus>('risk/status', 5000)

  const dailyPnl = data?.daily_net_pnl_rs ?? 0
  const limit = data?.daily_loss_limit_rs ?? 5000
  const remaining = Math.max(0, limit + dailyPnl)
  const pct = Math.min(100, Math.max(0, (-dailyPnl / limit) * 100))

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1200, margin: '0 auto' }}>
      {/* Daily halt banner */}
      {data?.daily_limit_active && (
        <div style={{
          background: 'rgba(248,81,73,0.1)', border: '1px solid var(--r)',
          borderRadius: 10, padding: '12px 16px', marginBottom: 16,
          display: 'flex', alignItems: 'center', gap: 10,
        }}>
          <span style={{ fontSize: 20 }}>⛔</span>
          <div>
            <div style={{ fontWeight: 700, color: 'var(--r)' }}>DAILY LOSS LIMIT BREACHED</div>
            <div style={{ fontSize: 12, color: 'var(--mut)', marginTop: 2 }}>
              All new entries blocked. Protective liquidation active.
              Daily net P&L: {fmt(dailyPnl)} / Limit: -₹{limit.toLocaleString('en-IN')}
            </div>
          </div>
        </div>
      )}

      {/* Risk metrics */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))',
                    gap: 12, marginBottom: 16 }}>
        <div className="card">
          <Metric label="Daily Net P&L"
            value={fmt(dailyPnl)} large
            color={dailyPnl > 0 ? 'green' : dailyPnl < 0 ? 'red' : 'muted'} />
        </div>
        <div className="card">
          <Metric label="Daily Loss Limit" value={`-₹${limit.toLocaleString('en-IN')}`} color="red" />
        </div>
        <div className="card">
          <Metric label="Remaining Budget"
            value={`₹${remaining.toLocaleString('en-IN')}`}
            color={remaining < limit * 0.2 ? 'red' : remaining < limit * 0.5 ? 'yellow' : 'green'} />
        </div>
        <div className="card">
          <Metric label="Open Positions"
            value={`${data?.open_positions ?? 0} / ${data?.max_positions ?? 3}`} />
        </div>
        <div className="card">
          <Metric label="Max Risk/Trade" value={`₹${(data?.max_risk_per_trade_rs ?? 1000).toLocaleString('en-IN')}`} />
        </div>
        <div className="card">
          <Metric label="Index Budget" value={`₹${(data?.index_budget_rs ?? 20000).toLocaleString('en-IN')}`} />
        </div>
        <div className="card">
          <Metric label="Available Capital"
            value={`₹${(data?.available_capital ?? 0).toLocaleString('en-IN')}`} />
        </div>
        <div className="card">
          <Metric label="Deployed Capital"
            value={`₹${(data?.deployed_capital ?? 0).toLocaleString('en-IN')}`} />
        </div>
      </div>

      {/* Phase 14: Aggregate risk budget gauge */}
      {data?.max_aggregate_risk_rs != null && (
        <div className="card" style={{ marginBottom: 16 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8 }}>
            <span style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.6px',
                            color: 'var(--mut)', fontWeight: 600 }}>
              Aggregate Open Risk Budget
            </span>
            <span style={{ fontSize: 12, color: 'var(--mut)' }}>
              {data.risk_slots_remaining != null
                ? `${data.risk_slots_remaining} slot${data.risk_slots_remaining !== 1 ? 's' : ''} remaining`
                : '—'}
            </span>
          </div>
          <div style={{ height: 8, background: 'var(--bg3)', borderRadius: 4, overflow: 'hidden' }}>
            {(() => {
              const used = data.aggregate_open_risk_rs ?? 0
              const max_ = data.max_aggregate_risk_rs ?? 3000
              const pct_ = Math.min(100, (used / max_) * 100)
              return (
                <div style={{
                  height: '100%', width: `${pct_}%`,
                  background: pct_ > 90 ? 'var(--r)' : pct_ > 60 ? 'var(--y)' : 'var(--g)',
                  borderRadius: 4, transition: 'width 0.3s',
                }} />
              )
            })()}
          </div>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 4,
                         fontSize: 11, color: 'var(--mut)' }}>
            <span>
              Open: ₹{(data.aggregate_open_risk_rs ?? 0).toLocaleString('en-IN')}
              {' '}/ ₹{(data.max_aggregate_risk_rs ?? 3000).toLocaleString('en-IN')} cap
            </span>
            <span style={{ color: (data.remaining_aggregate_rs ?? 0) < 500 ? 'var(--r)' : '' }}>
              Remaining: ₹{(data.remaining_aggregate_rs ?? 0).toLocaleString('en-IN')}
            </span>
          </div>
        </div>
      )}

      {/* Daily loss gauge */}
      <div className="card" style={{ marginBottom: 16 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8 }}>
          <span style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.6px',
                          color: 'var(--mut)', fontWeight: 600 }}>Daily Loss Consumption</span>
          <span style={{ fontSize: 12, color: pct > 80 ? 'var(--r)' : 'var(--mut)' }}>
            {pct.toFixed(1)}% consumed
          </span>
        </div>
        <div style={{ height: 12, background: 'var(--bg3)', borderRadius: 6, overflow: 'hidden' }}>
          <div style={{
            height: '100%',
            width: `${pct}%`,
            background: pct > 80 ? 'var(--r)' : pct > 50 ? 'var(--y)' : 'var(--g)',
            borderRadius: 6, transition: 'width 0.3s',
          }} />
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 4,
                       fontSize: 11, color: 'var(--mut)' }}>
          <span>₹0 (break even)</span>
          <span style={{ color: 'var(--r)' }}>-₹{limit.toLocaleString('en-IN')}</span>
        </div>
      </div>

      {/* Settings table */}
      {data?.settings && (
        <div className="card">
          <h2>Active Risk Configuration (read-only)</h2>
          <table>
            <thead>
              <tr><th>Parameter</th><th className="num">Value</th></tr>
            </thead>
            <tbody>
              {Object.entries(data.settings).map(([k, v]) => (
                <tr key={k}>
                  <td style={{ fontSize: 12, color: 'var(--mut)',
                                fontFamily: 'var(--font-mono)' }}>{k}</td>
                  <td className="num" style={{ fontSize: 12 }}>{String(v)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Signal dedup */}
      {data?.signal_dedup && (
        <div className="card" style={{ marginTop: 12 }}>
          <h2>Signal Deduplication</h2>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 16 }}>
            <Metric label="Signals Consumed" value={data.signal_dedup.consumed_today} />
            <Metric label="Duplicates Prevented"
              value={data.signal_dedup.duplicates_prevented} color="green" />
            <Metric label="Audit Events" value={data.signal_dedup.audit_events} />
          </div>
        </div>
      )}

      <div style={{ marginTop: 12, fontSize: 11, color: 'var(--mut)' }}>
        Last updated: {data?.asof ?? '—'} •
        No live order placement. This is a paper trading system.
      </div>
    </div>
  )
}

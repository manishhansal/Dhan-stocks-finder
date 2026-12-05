import React from 'react'
import { useApi } from '../hooks/useApi'

interface Config {
  strategy_version?: string
  git_sha?: string
  mode: string
  live_orders: boolean
  settings?: Record<string, number | string | boolean>
  note?: string
}

export function SettingsPage() {
  const { data, loading } = useApi<Config>('config', 60000)

  return (
    <div style={{ padding: '16px 20px', maxWidth: 900, margin: '0 auto' }}>
      <div className="card" style={{ marginBottom: 16,
                                      borderColor: 'var(--purple)' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ fontSize: 20 }}>📋</span>
          <div>
            <div style={{ fontWeight: 700, color: 'var(--purple)' }}>
              PAPER TRADING MODE — READ ONLY
            </div>
            <div style={{ fontSize: 12, color: 'var(--mut)', marginTop: 2 }}>
              {data?.note ?? 'No live order placement. This system supports intraday options research and paper trading only.'}
            </div>
          </div>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 16 }}>
        <h2>System Information</h2>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 12 }}>
          {[
            ['Strategy Version', data?.strategy_version ?? '—'],
            ['Git SHA', data?.git_sha ?? '—'],
            ['Mode', data?.mode ?? '—'],
            ['Live Orders', data?.live_orders ? 'YES' : 'NO (paper only)'],
          ].map(([k, v]) => (
            <div key={k}>
              <div style={{ fontSize: 11, color: 'var(--mut)', textTransform: 'uppercase',
                             letterSpacing: '0.6px', marginBottom: 2 }}>{k}</div>
              <div style={{ fontFamily: 'var(--font-mono)', fontSize: 13,
                             color: k === 'Live Orders' ? 'var(--g)' : 'var(--txt)' }}>
                {v}
              </div>
            </div>
          ))}
        </div>
      </div>

      <div className="card">
        <h2>Active Configuration (read-only)</h2>
        {loading ? (
          <div className="mut" style={{ fontSize: 12 }}>Loading…</div>
        ) : !data?.settings ? (
          <div className="mut" style={{ fontSize: 12 }}>No configuration data available</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Parameter</th>
                <th className="num">Value</th>
                <th>Notes</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(data.settings).map(([k, v]) => (
                <tr key={k}>
                  <td style={{ fontFamily: 'var(--font-mono)', fontSize: 12,
                                color: 'var(--mut)' }}>{k}</td>
                  <td className="num" style={{ fontFamily: 'var(--font-mono)',
                                               fontSize: 12 }}>{String(v)}</td>
                  <td style={{ fontSize: 11, color: 'var(--mut)' }}>
                    {_paramNote(k)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p style={{ marginTop: 12, fontSize: 11, color: 'var(--mut)' }}>
          Configuration is read-only from the dashboard.
          Edit quantedge/config.py to change strategy parameters.
        </p>
      </div>
    </div>
  )
}

function _paramNote(key: string): string {
  const notes: Record<string, string> = {
    'max_loss_per_trade_rs':     '₹1,000 per trade max risk',
    'max_daily_loss_rs':         '₹5,000 daily net loss limit',
    'index_position_budget_rs':  '₹20,000 premium budget for index trades',
    'max_positions':             '3 concurrent positions max',
    'profit_target_rs':          'Rs profit target per trade',
    'loss_limit_rs':             'Rs stop loss per trade',
    'trail_step_rs':             'Trailing ratchet step size (Rs)',
    'daily_loss_limit_rs':       'Same as max_daily_loss_rs',
    'stop_model':                'How the stop is calculated',
    'entry_slippage_pct':        'Adverse entry slippage % of ask',
    'exit_slippage_pct':         'Adverse exit slippage % of LTP',
    'max_quote_age_s':           'Max quote age for entry (seconds)',
  }
  return notes[key] ?? ''
}

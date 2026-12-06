import React, { useState } from 'react'
import { useApi } from '../hooks/useApi'
import { Metric, fmt, pnlColor } from '../components/Metric'
import type { PaperSummary, ClosedPosition } from '../types'

function ClosedRow({ p }: { p: ClosedPosition }) {
  const net = p.net_pnl_rs ?? p.gross_pnl_rs
  return (
    <tr>
      <td style={{ color: 'var(--mut)', fontSize: 11 }}>{p.entry_time}</td>
      <td style={{ color: 'var(--mut)', fontSize: 11 }}>{p.exit_time ?? '—'}</td>
      <td><span className={p.side === 'LONG' ? 'g' : 'r'}>{p.side}</span></td>
      <td style={{ fontWeight: 600 }}>{p.symbol}</td>
      <td style={{ fontSize: 12 }} className="mut">{p.contract}</td>
      <td className="num">₹{p.entry_px.toFixed(2)}</td>
      <td className="num">{p.exit_px != null ? `₹${p.exit_px.toFixed(2)}` : '—'}</td>
      <td className="num" style={{ color: pnlColor(p.gross_pnl_rs) }}>
        {fmt(p.gross_pnl_rs)}
      </td>
      <td className="num mut" style={{ fontSize: 11 }}>
        ₹{(p.trade_costs_rs ?? 0).toFixed(0)}
      </td>
      <td className="num" style={{ color: pnlColor(net), fontWeight: 600 }}>
        {fmt(net)}
      </td>
      <td>
        <span className={`pill ${
          p.status === 'TARGET_HIT' || p.status === 'TRAIL_STOP' || p.status === 'TRAIL_WEAK_EXIT' ? 'ok' :
          p.status === 'STOP_HIT' ? 'bad' : ''
        }`} style={{ fontSize: 10 }}>
          {p.status?.replace(/_/g, ' ')}
        </span>
      </td>
      {p.trade_id && (
        <td className="mut" style={{ fontSize: 10, fontFamily: 'var(--font-mono)' }}>
          {p.trade_id.substring(0, 16)}…
        </td>
      )}
    </tr>
  )
}

export function PaperTradingPage() {
  const { data } = useApi<PaperSummary>('paper/summary', 5000)
  const [tab, setTab] = useState<'open' | 'closed' | 'dedup'>('open')

  const open = data?.open_positions ?? []
  const closed = data?.closed_positions ?? []

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
      {/* Summary metrics */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
                    gap: 10, marginBottom: 14 }}>
        <div className="card">
          <Metric label="Net P&L Today" value={fmt(data?.daily_net_pnl_rs)}
            large color={(data?.daily_net_pnl_rs ?? 0) >= 0 ? 'green' : 'red'} />
        </div>
        <div className="card">
          <Metric label="Gross Realised" value={fmt(data?.total_pnl_rs)} />
        </div>
        <div className="card">
          <Metric label="Transaction Costs" value={`-₹${(data?.total_costs_rs ?? 0).toFixed(0)}`}
            color="red" />
        </div>
        <div className="card">
          <Metric label="Net Realised" value={fmt(data?.net_realised_pnl_rs)} />
        </div>
        <div className="card">
          <Metric label="Unrealised" value={fmt(data?.unrealised_pnl_rs)}
            color={(data?.unrealised_pnl_rs ?? 0) >= 0 ? 'green' : 'red'} />
        </div>
        <div className="card">
          <Metric label="Trades" value={data?.total_trades ?? 0}
            sub={`${data?.wins ?? 0}W / ${data?.losses ?? 0}L`} />
        </div>
        <div className="card">
          <Metric label="Win Rate" value={data?.win_rate_pct != null ? `${data.win_rate_pct}%` : '—'} />
        </div>
        <div className="card">
          <Metric label="Profit Factor"
            value={data?.profit_factor != null ? data.profit_factor.toFixed(2) : '—'}
            color={(data?.profit_factor ?? 0) >= 1 ? 'green' : 'red'} />
        </div>
      </div>

      {/* Tabs */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
        {([
          ['open', `Open (${open.length})`],
          ['closed', `Closed (${closed.length})`],
          ['dedup', 'Dedup Audit'],
        ] as const).map(([t, label]) => (
          <button key={t} onClick={() => setTab(t)}
            style={{
              padding: '5px 14px', borderRadius: 6, border: 'none', cursor: 'pointer',
              background: tab === t ? 'var(--b2)' : 'var(--bg2)',
              color: tab === t ? '#fff' : 'var(--mut)', fontSize: 13,
            }}>
            {label}
          </button>
        ))}
      </div>

      {tab === 'open' && (
        <div className="card">
          {open.length === 0 ? (
            <div style={{ padding: '24px 0', textAlign: 'center', color: 'var(--mut)' }}>
              No open positions
            </div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table>
                <thead>
                  <tr>
                    <th>Side</th><th>Symbol</th><th>Contract</th>
                    <th className="num">Entry</th><th className="num">LTP</th>
                    <th className="num">Unrealised</th>
                    <th className="num">Stop</th><th className="num">Target</th>
                    <th className="num">Planned Risk</th>
                    <th>Phase</th><th className="num">Lots</th>
                  </tr>
                </thead>
                <tbody>
                  {open.map((p, i) => (
                    <tr key={i}>
                      <td><span className={p.side === 'LONG' ? 'g' : 'r'}>{p.side}</span></td>
                      <td style={{ fontWeight: 600 }}>{p.symbol}</td>
                      <td style={{ fontSize: 12 }} className="mut">{p.contract}</td>
                      <td className="num">₹{p.entry_px.toFixed(2)}</td>
                      <td className="num">{p.ltp != null ? `₹${p.ltp.toFixed(2)}` : '—'}</td>
                      <td className="num" style={{ color: pnlColor(p.unrealised_pnl_rs) }}>
                        {fmt(p.unrealised_pnl_rs)}
                      </td>
                      <td className="num r">₹{p.stop_px.toFixed(2)}</td>
                      <td className="num g">₹{p.profit_target_px.toFixed(2)}</td>
                      <td className="num mut" style={{ fontSize: 11 }}>
                        ₹{(p.planned_risk_rs ?? p.max_risk_rs ?? 0).toFixed(0)}
                      </td>
                      <td><span className={`pill ${p.phase === 'TRAILING' ? 'ok' : ''}`}>
                        {p.phase}
                      </span></td>
                      <td className="num">{p.n_lots ?? 1}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === 'closed' && (
        <div className="card">
          {closed.length === 0 ? (
            <div style={{ padding: '24px 0', textAlign: 'center', color: 'var(--mut)' }}>
              No closed trades today
            </div>
          ) : (
            <div style={{ overflowX: 'auto' }}>
              <table>
                <thead>
                  <tr>
                    <th>Entry</th><th>Exit</th><th>Side</th><th>Symbol</th>
                    <th>Contract</th>
                    <th className="num">Entry ₹</th><th className="num">Exit ₹</th>
                    <th className="num">Gross P&L</th><th className="num">Costs</th>
                    <th className="num">Net P&L</th>
                    <th>Status</th><th>Trade ID</th>
                  </tr>
                </thead>
                <tbody>
                  {closed.map((p, i) => <ClosedRow key={i} p={p} />)}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {tab === 'dedup' && (
        <div className="card">
          <h2>Signal Deduplication Statistics</h2>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 16,
                         marginBottom: 20 }}>
            <Metric label="Consumed Today" value={data?.signal_dedup?.consumed_today ?? '—'} />
            <Metric label="Duplicates Prevented"
              value={data?.signal_dedup?.duplicates_prevented ?? '—'} color="green" />
            <Metric label="Audit Events" value={data?.signal_dedup?.audit_events ?? '—'} />
          </div>
          <div style={{ color: 'var(--mut)', fontSize: 12 }}>
            <p style={{ margin: 0 }}>
              Each confirmed signal lifecycle can produce at most one paper trade.
              The deduplication registry persists through process restarts.
            </p>
            {data?.signal_dedup?.duplicates_prevented != null &&
             data.signal_dedup.duplicates_prevented > 0 && (
              <p style={{ margin: '8px 0 0', color: 'var(--g)' }}>
                ✓ {data.signal_dedup.duplicates_prevented} duplicate entry attempt(s) blocked.
              </p>
            )}
          </div>
        </div>
      )}

      {/* Reconciliation status */}
      {data?.reconciliation_status && !data.reconciliation_status.ok && (
        <div className="card" style={{ marginTop: 12, borderColor: 'var(--y)' }}>
          <h2 style={{ color: 'var(--y)' }}>⚠️ Reconciliation Alerts</h2>
          {data.reconciliation_status.issues.map((issue, i) => (
            <div key={i} style={{ fontSize: 12, fontFamily: 'var(--font-mono)',
                                   color: 'var(--y)', marginBottom: 4 }}>
              → {issue}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

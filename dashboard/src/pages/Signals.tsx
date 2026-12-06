import React, { useState } from 'react'
import { useApi } from '../hooks/useApi'
import { pnlColor } from '../components/Metric'
import type { SignalsResponse, LiveSignal } from '../types'

function SignalRow({ s, onClick }: { s: LiveSignal; onClick: () => void }) {
  const isLong = s.side === 'LONG'
  const opt = s.option
  return (
    <tr style={{ cursor: 'pointer' }} onClick={onClick}>
      <td style={{ color: 'var(--mut)', fontSize: 11 }}>{s.bar}</td>
      <td style={{ fontWeight: 600 }}>{s.symbol}</td>
      <td><span className={isLong ? 'g' : 'r'}>{s.side}</span></td>
      <td className="num">{s.score.toFixed(1)}</td>
      <td className="num">₹{s.close.toLocaleString('en-IN')}</td>
      {opt ? (
        <>
          <td style={{ fontSize: 12 }}>{opt.name}</td>
          <td className="num">₹{opt.entry.toFixed(2)}</td>
          <td className="num r">₹{opt.stop.toFixed(2)}</td>
          <td className="num g">₹{opt.t1.toFixed(2)}</td>
          {opt.spread_pct != null && (
            <td className="num mut">{opt.spread_pct.toFixed(1)}%</td>
          )}
        </>
      ) : (
        <td colSpan={4} className="mut" style={{ fontSize: 11 }}>Awaiting option chain…</td>
      )}
      <td>
        {s.opt_quality && (
          <span className={`pill ${
            s.opt_quality === 'SHORT_COVERING_BLAST' ? 'ok' :
            s.opt_quality === 'ABOVE_VWAP'           ? 'info' :
            s.opt_quality === '⚠BUYER_TRAP'          ? 'bad' : ''
          }`} style={{ fontSize: 10 }}>
            {s.opt_quality === 'SHORT_COVERING_BLAST' ? '🔥 SC BLAST' :
             s.opt_quality === 'ABOVE_VWAP'           ? '↑VWAP' :
             s.opt_quality === '⚠BUYER_TRAP'          ? '⚠TRAP' :
             s.opt_quality}
          </span>
        )}
      </td>
      <td className="num mut">{s.rvol.toFixed(1)}x</td>
      <td className="num">{s.activity.toFixed(0)}</td>
    </tr>
  )
}

function SignalDetail({ sig, onClose }: { sig: LiveSignal; onClose: () => void }) {
  const opt = sig.option
  return (
    <div style={{
      position: 'fixed', top: 0, right: 0, bottom: 0, width: 400,
      background: 'var(--bg2)', borderLeft: '1px solid var(--line)',
      padding: 20, overflowY: 'auto', zIndex: 200,
    }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 16 }}>
        <h3 style={{ margin: 0, fontSize: 16 }}>
          <span className={sig.side === 'LONG' ? 'g' : 'r'}>{sig.side}</span>
          {' '}{sig.symbol}
        </h3>
        <button onClick={onClose}
          style={{ background: 'none', border: 'none', color: 'var(--mut)',
                   fontSize: 20, cursor: 'pointer' }}>×</button>
      </div>

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12 }}>
        <span className="pill">Score: {sig.score.toFixed(1)}</span>
        <span className="pill">RVOL: {sig.rvol.toFixed(1)}x</span>
        <span className="pill">Activity: {sig.activity.toFixed(0)}</span>
        {sig.signal_id && (
          <span className="pill info" style={{ fontSize: 10 }}>
            ID: {sig.signal_id.substring(0, 12)}…
          </span>
        )}
      </div>

      {opt && (
        <>
          <div className="card" style={{ marginBottom: 12 }}>
            <h2>Option Plan</h2>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10,
                           fontSize: 13 }}>
              <div><span className="mut">Contract: </span>{opt.name}</div>
              <div><span className="mut">Entry: </span>₹{opt.entry.toFixed(2)}</div>
              <div><span className="mut r">Stop: </span>₹{opt.stop.toFixed(2)}</div>
              <div><span className="mut g">T1: </span>₹{opt.t1.toFixed(2)}</div>
              {opt.spread_pct != null && (
                <div><span className="mut">Spread: </span>{opt.spread_pct.toFixed(1)}%</div>
              )}
              {opt.delta != null && (
                <div><span className="mut">Delta: </span>{opt.delta.toFixed(2)}</div>
              )}
              {opt.iv != null && (
                <div><span className="mut">IV: </span>{opt.iv.toFixed(1)}%</div>
              )}
              {opt.oi != null && (
                <div><span className="mut">OI: </span>{opt.oi.toLocaleString('en-IN')}</div>
              )}
            </div>
          </div>
        </>
      )}

      <div className="card">
        <h2>Live Scores</h2>
        <div style={{ fontSize: 12, color: 'var(--mut)' }}>
          {Object.entries(sig).filter(([k]) =>
            ['oi_state', 'rel_strength', 'opt_quality', 'status'].includes(k)
          ).map(([k, v]) => (
            <div key={k} style={{ display: 'flex', justifyContent: 'space-between',
                                   padding: '4px 0', borderBottom: '1px solid var(--line)' }}>
              <span>{k}</span>
              <span style={{ color: 'var(--txt)' }}>{String(v)}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}

export function SignalsPage() {
  const { data, loading } = useApi<SignalsResponse>('signals/live', 5000)
  const [filter, setFilter] = useState<'ALL' | 'LONG' | 'SHORT' | 'INDEX'>('ALL')
  const [selected, setSelected] = useState<LiveSignal | null>(null)

  const allSigs: LiveSignal[] = [
    ...(data?.LONG ?? []),
    ...(data?.SHORT ?? []),
    ...(data?.INDEX ?? []),
  ]
  const filtered = filter === 'ALL' ? allSigs :
    filter === 'LONG' ? (data?.LONG ?? []) :
    filter === 'SHORT' ? (data?.SHORT ?? []) :
    (data?.INDEX ?? [])

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
      {/* Tabs */}
      <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
        {(['ALL', 'LONG', 'SHORT', 'INDEX'] as const).map(f => (
          <button key={f} onClick={() => setFilter(f)}
            style={{
              padding: '5px 14px', borderRadius: 6, border: 'none', cursor: 'pointer',
              background: filter === f ? 'var(--b2)' : 'var(--bg2)',
              color: filter === f ? '#fff' : 'var(--mut)', fontSize: 13,
            }}>
            {f}
            {f === 'ALL' ? ` (${allSigs.length})` :
             f === 'LONG' ? ` (${data?.LONG?.length ?? 0})` :
             f === 'SHORT' ? ` (${data?.SHORT?.length ?? 0})` :
             ` (${data?.INDEX?.length ?? 0})`}
          </button>
        ))}
        <div style={{ marginLeft: 'auto', fontSize: 12, color: 'var(--mut)',
                       display: 'flex', alignItems: 'center' }}>
          {data?.asof ? `Updated: ${data.asof.split(' ')[1]}` : loading ? 'Loading…' : ''}
        </div>
      </div>

      <div className="card">
        {filtered.length === 0 ? (
          <div style={{ padding: '30px 0', textAlign: 'center', color: 'var(--mut)' }}>
            No confirmed signals in this category
          </div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead>
                <tr>
                  <th>Time</th><th>Symbol</th><th>Side</th>
                  <th className="num">Score</th><th className="num">Price</th>
                  <th>Contract</th><th className="num">Entry</th>
                  <th className="num">Stop</th><th className="num">T1</th>
                  <th className="num">Spread</th>
                  <th>Quality</th><th className="num">RVOL</th><th className="num">Activity</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((s, i) => (
                  <SignalRow key={i} s={s} onClick={() => setSelected(s)} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Recent signals */}
      {(data?.recent?.length ?? 0) > 0 && (
        <div className="card" style={{ marginTop: 12 }}>
          <h2>Recently Faded ({data!.recent!.length})</h2>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            {data!.recent!.slice(0, 15).map((s, i) => (
              <span key={i} className="pill" style={{ fontSize: 11 }}>
                <span className={s.side === 'LONG' ? 'g' : 'r'}>{s.side}</span>
                {' '}{s.symbol} ({s.status})
              </span>
            ))}
          </div>
        </div>
      )}

      {selected && (
        <SignalDetail sig={selected} onClose={() => setSelected(null)} />
      )}
    </div>
  )
}

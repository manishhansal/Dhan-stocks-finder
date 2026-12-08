import React, { useState, useCallback } from 'react'
import { useApi, useSSE } from '../hooks/useApi'
import { Metric, fmt, fmtPct, pnlColor } from '../components/Metric'
import type { Overview as OverviewData, OpenPosition } from '../types'
import { deriveTradingHaltState } from '../types'

function MoodBadge({ mood }: { mood?: { score: number; label: string } }) {
  if (!mood) return <span className="pill">Mood: —</span>
  const score = mood.score
  const cls = score > 25 ? 'ok' : score < -25 ? 'bad' : 'info'
  return (
    <span className={`pill ${cls}`}>
      {mood.label} ({score > 0 ? '+' : ''}{score.toFixed(1)})
    </span>
  )
}

function OpenPositionRow({ p }: { p: OpenPosition }) {
  const upnl = p.unrealised_pnl_rs
  return (
    <tr>
      <td><span className={p.side === 'LONG' ? 'g' : 'r'}>{p.side}</span></td>
      <td style={{ fontWeight: 600 }}>{p.symbol}</td>
      <td className="mut" style={{ fontSize: 12 }}>{p.contract}</td>
      <td className="num">₹{p.entry_px.toFixed(2)}</td>
      <td className="num">{p.ltp != null ? `₹${p.ltp.toFixed(2)}` : '—'}</td>
      <td className="num" style={{ color: pnlColor(upnl) }}>{fmt(upnl)}</td>
      <td className="num">₹{p.stop_px.toFixed(2)}</td>
      <td className="num mut">{p.lot}</td>
      <td>
        <span className={`pill ${p.phase === 'TRAILING' ? 'ok' : ''}`}>
          {p.phase}
        </span>
      </td>
      {p.quote_age_s != null && p.quote_age_s >= 0 && (
        <td className="num mut" style={{ fontSize: 11 }}>{p.quote_age_s.toFixed(0)}s</td>
      )}
    </tr>
  )
}

export function OverviewPage() {
  const { data: restData, loading, error } = useApi<OverviewData>('overview', 5000)
  // SSE provides incremental push updates; merge them into REST data
  const [sseOverride, setSseOverride] = useState<Partial<OverviewData>>({})
  const [ssePaper, setSsePaper] = useState<Partial<OverviewData['paper']>>({})

  useSSE(
    useCallback((sse) => {
      setSseOverride({
        asof: sse.asof,
        session_date: sse.session_date,
        market_status: sse.market_status,
        feed_mode: sse.feed_mode,
        feed_age_s: sse.feed_age_s,
        mood: sse.mood as OverviewData['mood'],
        usable: sse.usable,
        universe_size: sse.universe_size,
      })
    }, []),
    useCallback((sse) => {
      setSsePaper({
        daily_net_pnl_rs: sse.daily_net_pnl_rs,
        total_equity_rs: sse.total_equity_rs,
        available_capital: sse.available_capital,
        daily_limit_active: sse.daily_limit_active,
        total_trades: sse.total_trades,
        wins: sse.wins,
        losses: sse.losses,
      })
    }, []),
  )

  // Merge: SSE values override REST when present (they are more recent)
  const data: OverviewData | null = restData
    ? {
        ...restData,
        ...sseOverride,
        paper: { ...restData.paper, ...ssePaper },
        open_positions: (sseOverride as OverviewData).open_positions ?? restData.open_positions,
      }
    : null

  if (loading && !data) return <Loader />
  if (error) return <ErrorMsg msg={error} />

  const p = data?.paper ?? {}
  const dailyPnl = p.daily_net_pnl_rs ?? 0
  const limit = p.daily_loss_limit_rs ?? 5000
  const remaining = Math.max(0, limit + dailyPnl)
  const limitPct = Math.min(100, Math.max(0, (-dailyPnl / limit) * 100))
  const haltState = deriveTradingHaltState(limitPct, p.daily_limit_active ?? false)

  const haltLabel =
    haltState === 'halted'     ? '⛔ HALTED' :
    haltState === 'approaching' ? `⚠ ${limitPct.toFixed(0)}% used` :
    `Remaining: ₹${remaining.toLocaleString('en-IN')}`
  const haltColor =
    haltState === 'halted'      ? 'var(--r)' :
    haltState === 'approaching' ? 'var(--y)' :
    'var(--mut)'

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
      {/* Row 1: Key metrics */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))',
                    gap: 12, marginBottom: 16 }}>
        <div className="card">
          <Metric label="Starting Capital" value={`₹${(p.starting_capital ?? 75000).toLocaleString('en-IN')}`} />
        </div>
        <div className="card">
          <Metric label="Total Equity"
            value={`₹${(p.total_equity_rs ?? 0).toLocaleString('en-IN')}`}
            color={(p.total_equity_rs ?? 0) >= (p.starting_capital ?? 75000) ? 'green' : 'red'}
          />
        </div>
        <div className="card">
          <Metric label="Available Capital"
            value={`₹${(p.available_capital ?? 0).toLocaleString('en-IN')}`}
          />
        </div>
        <div className="card">
          <Metric label="Today's Net P&L"
            value={fmt(dailyPnl)}
            large
            color={dailyPnl > 0 ? 'green' : dailyPnl < 0 ? 'red' : 'muted'}
          />
        </div>
        <div className="card">
          <Metric label="Realised P&L" value={fmt(p.net_realised_pnl_rs)} />
        </div>
        <div className="card">
          <Metric label="Unrealised P&L"
            value={fmt(p.unrealised_pnl_rs)}
            color={(p.unrealised_pnl_rs ?? 0) >= 0 ? 'green' : 'red'}
          />
        </div>
        <div className="card">
          <Metric label="Trades Today" value={p.total_trades ?? 0} />
          <div style={{ display: 'flex', gap: 8, marginTop: 4, fontSize: 12 }}>
            <span className="g">{p.wins ?? 0}W</span>
            <span className="r">{p.losses ?? 0}L</span>
            {(p.total_trades ?? 0) > 0 && (
              <span className="mut">{fmtPct(p.win_rate_pct)}</span>
            )}
          </div>
        </div>
        <div className="card">
          <Metric label="Open Positions"
            value={data?.open_positions?.length ?? 0}
            sub={`/ ${3} max`}
          />
        </div>
      </div>

      {/* Daily loss limit gauge */}
      <div className="card" style={{ marginBottom: 16 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 8 }}>
          <span style={{ fontSize: 11, textTransform: 'uppercase', letterSpacing: '0.6px',
                          color: 'var(--mut)', fontWeight: 600 }}>
            Daily Loss Limit
          </span>
          <span style={{ fontSize: 12, color: haltColor }}>
            {haltLabel}
          </span>
        </div>
        <div style={{ height: 8, background: 'var(--bg3)', borderRadius: 4, overflow: 'hidden' }}>
          <div style={{
            height: '100%',
            width: `${limitPct}%`,
            background: limitPct > 80 ? 'var(--r)' : limitPct > 50 ? 'var(--y)' : 'var(--g)',
            borderRadius: 4, transition: 'width 0.3s',
          }} />
        </div>
        <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 4,
                       fontSize: 11, color: 'var(--mut)' }}>
          <span>₹0</span>
          <span style={{ color: 'var(--r)' }}>Limit: ₹{(p.daily_loss_limit_rs ?? 5000).toLocaleString('en-IN')}</span>
        </div>
      </div>

      {/* Market mood + open positions */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 2fr', gap: 12, marginBottom: 16 }}>
        <div className="card">
          <h2>Market Context</h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <MoodBadge mood={data?.mood ?? undefined} />
            {data?.mood?.nifty_pct != null && (
              <div style={{ fontSize: 12 }}>
                <span className="mut">NIFTY </span>
                <span style={{ color: pnlColor(data.mood.nifty_pct) }}>
                  {data.mood.nifty_pct > 0 ? '+' : ''}{data.mood.nifty_pct.toFixed(2)}%
                </span>
              </div>
            )}
            <div style={{ fontSize: 12 }}>
              <span className="mut">Universe: </span>
              {data?.usable != null
                ? `${data.usable}${data?.universe_size != null ? `/${data.universe_size}` : ''} instruments`
                : '—'}
            </div>
            <div style={{ fontSize: 12 }}>
              <span className="mut">Session: </span>
              {data?.session_date ?? '—'}
            </div>
          </div>
        </div>

        <div className="card">
          <h2>Signal Deduplication</h2>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
            <Metric label="Consumed" value={data?.signal_dedup?.consumed_today ?? '—'} />
            <Metric label="Duplicates Prevented"
              value={data?.signal_dedup?.duplicates_prevented ?? '—'}
              color="green"
            />
            <Metric label="Audit Events" value={data?.signal_dedup?.audit_events ?? '—'} />
          </div>
        </div>
      </div>

      {/* Open positions table */}
      {(data?.open_positions?.length ?? 0) > 0 && (
        <div className="card" style={{ marginBottom: 16 }}>
          <h2>Open Positions ({data!.open_positions.length})</h2>
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead>
                <tr>
                  <th>Side</th><th>Symbol</th><th>Contract</th>
                  <th className="num">Entry</th><th className="num">LTP</th>
                  <th className="num">Unrealised P&L</th>
                  <th className="num">Stop</th><th className="num">Qty</th>
                  <th>Phase</th><th className="num">Quote Age</th>
                </tr>
              </thead>
              <tbody>
                {data!.open_positions.map((pos, i) => (
                  <OpenPositionRow key={i} p={pos} />
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div style={{ fontSize: 11, color: 'var(--mut)', textAlign: 'right', display: 'flex',
                     justifyContent: 'space-between', alignItems: 'center' }}>
        {/* Phase 14: Engine readiness status */}
        {data?.readiness_state && (
          <span style={{
            padding: '3px 10px', borderRadius: 20, fontSize: 11, fontWeight: 600,
            background: data.engine_ready ? 'rgba(63,185,80,0.15)' : 'rgba(248,81,73,0.1)',
            color: data.engine_ready ? 'var(--g)' : data.readiness_state === 'DATA_WARMING' ? 'var(--y)' : 'var(--r)',
          }}>
            {data.readiness_state === 'PAPER_READY' ? '✅ PAPER READY' :
             data.readiness_state === 'DATA_WARMING' ? '⏳ DATA WARMING' :
             data.readiness_state === 'FEED_STALE' ? '⚠ FEED STALE' :
             data.readiness_state === 'DAILY_LIMIT_ACTIVE' ? '⛔ DAILY LIMIT' :
             `⚙ ${data.readiness_state}`}
          </span>
        )}
        <span>Last updated: {data?.asof ?? '—'}</span>
      </div>
    </div>
  )
}

function Loader() {
  return (
    <div style={{ padding: '20px', display: 'grid',
                   gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', gap: 12 }}>
      {Array.from({ length: 8 }).map((_, i) => (
        <div key={i} className="card">
          <div className="skeleton" style={{ width: '60%', marginBottom: 8 }} />
          <div className="skeleton" style={{ width: '80%', height: 20 }} />
        </div>
      ))}
    </div>
  )
}

function ErrorMsg({ msg }: { msg: string }) {
  return (
    <div style={{ padding: 20 }}>
      <div className="card" style={{ color: 'var(--r)', borderColor: 'var(--r)' }}>
        <h2>Connection Error</h2>
        <p style={{ margin: 0, fontFamily: 'var(--font-mono)', fontSize: 12 }}>{msg}</p>
        <p style={{ margin: '8px 0 0', color: 'var(--mut)', fontSize: 12 }}>
          Ensure the QuantEdge dashboard server is running: <code>python3 -m quantedge.dashboard</code>
        </p>
      </div>
    </div>
  )
}

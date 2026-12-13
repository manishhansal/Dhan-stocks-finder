import React, { useState } from 'react'
import { useApi } from '../hooks/useApi'

// ── Types ─────────────────────────────────────────────────────────────────────

interface TitanDetails {
  early_bull_trend?: boolean
  zl_slope_up?: boolean
  above_vwap?: boolean
  bull_pressure?: boolean
  cvd_bull?: boolean
  vol_expansion?: boolean
  bull_momentum?: boolean
  bull_acceleration?: boolean
  bull_trigger?: boolean
  rvol?: number
  rsi?: number
  vwap_dist_atr?: number
}

interface MostActiveOption {
  underlying: string
  expiry: string
  strike: number
  option_type: 'CE' | 'PE'
  security_id: number
  spot: number
  ltp: number
  oi: number
  oi_change: number
  oi_change_pct: number
  volume: number
  iv: number
  delta: number
  bid: number
  ask: number
  spread_pct: number | null
  buy_score: number
  titan_signal: string
  titan_bull_score: number
  titan_bear_score: number
  titan_strong_buy: boolean
  titan_early_buy: boolean
  titan_details: TitanDetails
}

interface MostActiveResponse {
  rows: MostActiveOption[]
  asof: string | null
  loading: boolean
  error?: string
}

// ── Helpers ───────────────────────────────────────────────────────────────────

const f = (v: number | null | undefined, d = 2) =>
  v == null || isNaN(v as number) ? '–' : (v as number).toFixed(d)

const fmtVol = (v: number) =>
  v >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : v >= 1e3 ? Math.round(v / 1e3) + 'K' : String(v)

const sgn = (v: number, d = 1) =>
  isNaN(v) ? '–' : (v >= 0 ? '+' : '') + v.toFixed(d)

const SIGNAL_META: Record<string, { cls: string; label: string }> = {
  STRONG_BUY:        { cls: 'ok',   label: '⭐ STRONG BUY' },
  BUY:               { cls: 'ok',   label: 'BUY' },
  EARLY_BUY:         { cls: 'warn', label: 'EARLY BUY' },
  NEUTRAL:           { cls: '',     label: 'NEUTRAL' },
  SELL:              { cls: 'bad',  label: 'SELL' },
  MARKET_CLOSED:     { cls: '',     label: 'MKT CLOSED' },
  INSUFFICIENT_DATA: { cls: '',     label: '<15 bars' },
  OUT_OF_SESSION:    { cls: '',     label: 'CLOSED' },
  NO_DATA:           { cls: '',     label: '–' },
}

function SignalBadge({ signal }: { signal: string }) {
  const meta = SIGNAL_META[signal] ?? { cls: '', label: signal.slice(0, 12) }
  return <span className={`pill ${meta.cls}`}>{meta.label}</span>
}

function BoolCell({ v }: { v?: boolean }) {
  return (
    <td style={{ color: v ? 'var(--g)' : 'var(--mut)', textAlign: 'center' }}>
      {v ? '✓' : '–'}
    </td>
  )
}

// ── Main page ─────────────────────────────────────────────────────────────────

export function MostActiveOptionsPage() {
  const { data, loading, error } = useApi<MostActiveResponse>(
    'options/most-active',
    180_000,   // matches the 180 s backend cache TTL
  )
  const [showDetails, setShowDetails] = useState(false)

  // ── Loading skeleton ──────────────────────────────────────────────────────
  if (loading && !data) {
    return (
      <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
        <div className="card">
          <h2>⚡ Most Active Options · Top 10 Buy Candidates</h2>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10, padding: '12px 0' }}>
            {Array.from({ length: 5 }).map((_, i) => (
              <div key={i} className="skeleton" style={{ height: 24 }} />
            ))}
          </div>
        </div>
      </div>
    )
  }

  if (error) {
    return (
      <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
        <div className="card" style={{ borderColor: 'var(--r)' }}>
          <h2>⚡ Most Active Options</h2>
          <p style={{ color: 'var(--r)', margin: 0 }}>⚠ {error}</p>
        </div>
      </div>
    )
  }

  const rows = data?.rows ?? []
  const isLoading = data?.loading ?? true

  const strongBuys = rows.filter(r => r.titan_signal === 'STRONG_BUY')
  const buys       = rows.filter(r => r.titan_signal === 'BUY')
  const earlyBuys  = rows.filter(r => r.titan_signal === 'EARLY_BUY')
  const marketClosed = rows.length > 0 && rows.every(r => r.titan_signal === 'MARKET_CLOSED')

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto', display: 'flex', flexDirection: 'column', gap: 16 }}>

      {/* ── Summary bar ──────────────────────────────────────────────────── */}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: 'var(--txt)' }}>
          ⚡ Most Active Options · Top 10 Buy Candidates
        </span>
        {data?.asof && (
          <span className="pill">as of {data.asof} IST</span>
        )}
        {isLoading && !data?.asof && (
          <span className="pill warn">Fetching option chains… ~20 s</span>
        )}
        {marketClosed && (
          <span className="pill">Market closed · TITAN unavailable</span>
        )}
        {strongBuys.length > 0 && (
          <span className="pill ok">⭐ {strongBuys.length} Strong Buy</span>
        )}
        {buys.length > 0 && (
          <span className="pill ok">{buys.length} Buy</span>
        )}
        {earlyBuys.length > 0 && (
          <span className="pill warn">{earlyBuys.length} Early Buy</span>
        )}
        <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--mut)' }}>
          refreshes every 90 s
        </span>
      </div>

      {/* ── Scoring legend ───────────────────────────────────────────────── */}
      <div className="card" style={{ padding: '10px 14px' }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 20px', fontSize: 11, color: 'var(--mut)' }}>
          <span><b style={{ color: 'var(--txt)' }}>Buy Score</b> (0–100): spread 30 · OI buildup 25 · delta near ATM 20 · moderate IV 15 · volume 10</span>
          <span><b style={{ color: 'var(--txt)' }}>TITAN Bull</b>: EMA/ZLEMA trend · Session VWAP · Order flow proxy · CVD · RVOL · RSI · breakout triggers</span>
        </div>
      </div>

      {/* ── Main table ───────────────────────────────────────────────────── */}
      {isLoading && rows.length === 0 ? (
        <div className="card">
          <div style={{ color: 'var(--mut)', padding: '20px 0', textAlign: 'center', fontSize: 13 }}>
            Fetching NIFTY + BANKNIFTY option chains and intraday data…
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {Array.from({ length: 5 }).map((_, i) => (
              <div key={i} className="skeleton" style={{ height: 20 }} />
            ))}
          </div>
        </div>
      ) : rows.length === 0 ? (
        <div className="card">
          <p style={{ color: 'var(--mut)', margin: 0 }}>No data yet. Option chains are fetching in the background.</p>
        </div>
      ) : (
        <div className="card" style={{ padding: '14px 0' }}>
          <div style={{ overflowX: 'auto' }}>
            <table>
              <thead>
                <tr>
                  <th>#</th>
                  <th>Index</th>
                  <th>Strike</th>
                  <th>Type</th>
                  <th className="num">LTP</th>
                  <th className="num">OI Chg%</th>
                  <th className="num">Volume</th>
                  <th className="num">Spread%</th>
                  <th className="num">Delta</th>
                  <th className="num">IV%</th>
                  <th className="num">Buy Score</th>
                  <th>TITAN Signal</th>
                  <th className="num">TITAN Bull</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row, i) => {
                  const isStrong = row.titan_signal === 'STRONG_BUY'
                  const isBuy    = row.titan_signal === 'BUY'
                  const oip = row.oi_change_pct
                  const sp  = row.spread_pct
                  const sc  = row.buy_score
                  const tb  = row.titan_bull_score

                  return (
                    <tr
                      key={i}
                      style={{
                        background: isStrong
                          ? 'rgba(46,160,67,0.11)'
                          : isBuy
                          ? 'rgba(46,160,67,0.05)'
                          : undefined,
                      }}
                    >
                      <td className="mut" style={{ fontSize: 11 }}>{i + 1}</td>
                      <td style={{ fontWeight: 600 }}>{row.underlying}</td>
                      <td>
                        <span style={{ fontFamily: 'var(--font-mono)', fontSize: 12 }}>
                          {row.strike.toFixed(0)}
                        </span>
                        <span className="mut" style={{ fontSize: 11, marginLeft: 4 }}>
                          {row.expiry.slice(5)}
                        </span>
                      </td>
                      <td style={{ color: row.option_type === 'CE' ? 'var(--g)' : 'var(--r)', fontWeight: 600 }}>
                        {row.option_type}
                      </td>
                      <td className="num">{f(row.ltp)}</td>
                      <td
                        className="num"
                        style={{ color: oip > 0 ? 'var(--g)' : oip < 0 ? 'var(--r)' : 'var(--mut)' }}
                      >
                        {sgn(oip)}%
                      </td>
                      <td className="num">{fmtVol(row.volume)}</td>
                      <td
                        className="num"
                        style={{
                          color: sp == null ? 'var(--mut)'
                            : sp <= 1.0 ? 'var(--g)'
                            : sp <= 2.5 ? 'var(--y)'
                            : 'var(--r)',
                        }}
                      >
                        {sp != null ? f(sp, 1) + '%' : '–'}
                      </td>
                      <td className="num">{f(row.delta, 2)}</td>
                      <td className="num">{f(row.iv, 1)}%</td>
                      <td className="num">
                        <span
                          className={`pill ${sc >= 70 ? 'ok' : sc >= 50 ? 'warn' : 'bad'}`}
                        >
                          {sc}
                        </span>
                      </td>
                      <td><SignalBadge signal={row.titan_signal} /></td>
                      <td
                        className="num"
                        style={{
                          color: tb >= 75 ? 'var(--g)' : tb >= 55 ? 'var(--y)' : 'var(--mut)',
                        }}
                      >
                        {tb > 0 ? tb : '–'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* ── TITAN component details (expandable) ─────────────────────────── */}
      {rows.some(r => r.titan_details && Object.keys(r.titan_details).length > 0) && (
        <div className="card">
          <button
            onClick={() => setShowDetails(v => !v)}
            style={{
              background: 'none', border: 'none', color: 'var(--mut)',
              fontSize: 12, cursor: 'pointer', padding: 0, display: 'flex',
              alignItems: 'center', gap: 6,
            }}
          >
            <span style={{ transform: showDetails ? 'rotate(90deg)' : 'none', display: 'inline-block', transition: 'transform 0.15s' }}>▶</span>
            TITAN component breakdown (last bar per contract)
          </button>

          {showDetails && (
            <div style={{ marginTop: 12, overflowX: 'auto' }}>
              <table>
                <thead>
                  <tr>
                    <th>Contract</th>
                    <th>Signal</th>
                    <th style={{ textAlign: 'center' }}>EarlyTrend</th>
                    <th style={{ textAlign: 'center' }}>AbvVWAP</th>
                    <th style={{ textAlign: 'center' }}>BullPres</th>
                    <th style={{ textAlign: 'center' }}>CVD Bull</th>
                    <th className="num">RVOL</th>
                    <th className="num">RSI</th>
                    <th className="num">Bull Score</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, i) => {
                    const det = row.titan_details
                    if (!det || Object.keys(det).length === 0) return null
                    return (
                      <tr key={i}>
                        <td style={{ fontFamily: 'var(--font-mono)', fontSize: 12 }}>
                          {row.underlying} {row.strike.toFixed(0)} {row.option_type}
                        </td>
                        <td>
                          <SignalBadge signal={row.titan_signal} />
                        </td>
                        <BoolCell v={det.early_bull_trend} />
                        <BoolCell v={det.above_vwap} />
                        <BoolCell v={det.bull_pressure} />
                        <BoolCell v={det.cvd_bull} />
                        <td
                          className="num"
                          style={{ color: (det.rvol ?? 0) >= 1.2 ? 'var(--g)' : 'var(--mut)' }}
                        >
                          {f(det.rvol, 1)}x
                        </td>
                        <td
                          className="num"
                          style={{
                            color: (det.rsi ?? 50) > 52 ? 'var(--g)'
                              : (det.rsi ?? 50) < 48 ? 'var(--r)'
                              : 'var(--mut)',
                          }}
                        >
                          {f(det.rsi, 0)}
                        </td>
                        <td
                          className="num"
                          style={{ color: row.titan_bull_score >= 75 ? 'var(--g)' : 'var(--mut)' }}
                        >
                          {row.titan_bull_score || '–'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

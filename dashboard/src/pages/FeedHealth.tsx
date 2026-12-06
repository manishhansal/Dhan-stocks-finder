import React from 'react'
import { useApi } from '../hooks/useApi'
import { Metric } from '../components/Metric'
import type { FeedHealth } from '../types'

/**
 * Three-way feed display state derived from (feedMode, ageS).
 *   ws_live  — WebSocket connected, fresh packets
 *   ws_stale — WebSocket connected but no packet within 15 s
 *   rest     — REST polling mode (WebSocket unavailable or disconnected)
 *
 * Note: REST+stale is treated as plain REST because REST polls are periodic by design;
 * staleness is only meaningful when packets should arrive continuously (WS mode).
 */
type FeedDisplayState = 'ws_live' | 'ws_stale' | 'rest'

function getFeedDisplayState(feedMode?: string, ageS?: number): FeedDisplayState {
  if (feedMode !== 'websocket') return 'rest'
  if (ageS != null && ageS > 15) return 'ws_stale'
  return 'ws_live'
}

export function FeedHealthPage() {
  const { data, loading } = useApi<FeedHealth>('feed/health', 5000)

  const feedState = getFeedDisplayState(data?.feed_mode, data?.feed_age_s)
  const age = data?.feed_age_s

  const borderColor =
    feedState === 'ws_stale' ? 'var(--r)' :
    feedState === 'ws_live'  ? 'var(--g)' : 'var(--b)'
  const dotColor = borderColor
  const statusHeading =
    loading ? 'Loading…' :
    feedState === 'ws_live'  ? '⚡ WebSocket Feed Active' :
    feedState === 'ws_stale' ? '⚡ WebSocket Feed (Stale)' :
    '🔄 REST Polling Mode'
  const ageNote =
    feedState === 'ws_stale'
      ? `⚠️ Feed stale — last packet ${age?.toFixed(0)}s ago`
      : age != null
        ? `Last packet: ${age.toFixed(1)}s ago`
        : 'Feed age unknown'

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1200, margin: '0 auto' }}>
      {/* Connection status */}
      <div className="card" style={{
        marginBottom: 16,
        borderColor,
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <div style={{ width: 12, height: 12, borderRadius: '50%', background: dotColor }} />
          <div>
            <div style={{ fontWeight: 700, fontSize: 16 }}>{statusHeading}</div>
            <div style={{ fontSize: 12, color: 'var(--mut)', marginTop: 2 }}>{ageNote}</div>
          </div>
        </div>
      </div>

      {/* Coverage metrics */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))',
                    gap: 12, marginBottom: 16 }}>
        <div className="card">
          <Metric label="Universe Size" value={data?.universe_size ?? '—'}
            sub={data?.universe_size == null ? 'Engine not running' : undefined} />
        </div>
        <div className="card">
          {/* Guard against universe_size=0 to prevent Infinity% display */}
          <Metric label="Usable Instruments" value={data?.usable ?? '—'}
            color={data?.usable != null && data?.universe_size != null && data.universe_size > 0 && ((data.usable / data.universe_size) > 0.9) ? 'green' : 'yellow'}
            sub={data?.usable != null && data?.universe_size != null && data.universe_size > 0
              ? `${((data.usable / data.universe_size) * 100).toFixed(0)}% coverage`
              : undefined} />
        </div>
        <div className="card">
          <Metric label="Scanned" value={data?.scanned ?? '—'} />
        </div>
        <div className="card">
          <Metric label="Context Loaded" value={data?.ctx_loaded ?? '—'} />
        </div>
        <div className="card">
          <Metric label="Last Poll Received" value={data?.last_poll_received ?? '—'} />
        </div>
        <div className="card">
          <Metric label="Last Poll Usable" value={data?.last_poll_usable ?? '—'} />
        </div>
        <div className="card">
          <Metric label="Candle Queue" value={data?.candle_queue ?? '—'} />
        </div>
      </div>

      {/* Stats */}
      {data?.stats && (
        <div className="card" style={{ marginBottom: 16 }}>
          <h2>Poll Statistics</h2>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
                         gap: 12 }}>
            {Object.entries(data.stats).map(([k, v]) => (
              <Metric key={k} label={k.replace(/_/g, ' ')} value={String(v)} />
            ))}
          </div>
        </div>
      )}

      {/* Dropped instruments */}
      {data?.dropped && Object.keys(data.dropped).length > 0 && (
        <div className="card">
          <h2>Dropped Instruments ({Object.keys(data.dropped).length})</h2>
          <table>
            <thead>
              <tr><th>Symbol</th><th>Reason</th></tr>
            </thead>
            <tbody>
              {Object.entries(data.dropped).map(([sym, reason]) => (
                <tr key={sym}>
                  <td style={{ fontWeight: 600 }}>{sym}</td>
                  <td style={{ color: 'var(--mut)', fontSize: 12 }}>{String(reason)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

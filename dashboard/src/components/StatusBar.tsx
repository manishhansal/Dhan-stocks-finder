import React, { useEffect, useState } from 'react'
import { useApi, useSSE } from '../hooks/useApi'
import type { FeedHealth } from '../types'

function ISTClock() {
  const [t, setT] = useState('')
  useEffect(() => {
    const update = () => {
      setT(new Date().toLocaleTimeString('en-IN', {
        timeZone: 'Asia/Kolkata', hour12: false,
        hour: '2-digit', minute: '2-digit', second: '2-digit',
      }))
    }
    update()
    const id = setInterval(update, 1000)
    return () => clearInterval(id)
  }, [])
  return <span style={{ fontFamily: 'var(--font-mono)', fontWeight: 600 }}>{t} IST</span>
}

function FeedPill({ feed, sseMode }: { feed: FeedHealth | null; sseMode?: 'sse' | 'polling' }) {
  if (!feed) return <span className="pill">Feed: —</span>
  const isWs = feed.feed_mode === 'websocket'
  const age = feed.feed_age_s
  const stale = age != null && age > 15
  const cls = stale ? 'bad' : isWs ? 'ok' : 'info'
  return (
    <>
      <span className={`pill ${cls}`}>
        {isWs ? '⚡ WS' : '🔄 REST'}
        {age != null ? ` ${Math.round(age)}s` : ''}
      </span>
      {sseMode && (
        <span className={`pill ${sseMode === 'sse' ? 'ok' : ''}`} style={{ fontSize: 10 }}>
          {sseMode === 'sse' ? '📡 SSE' : '⏱ poll'}
        </span>
      )}
    </>
  )
}

export function StatusBar() {
  const { data: feed } = useApi<FeedHealth>('feed/health', 10000)
  const { mode: sseMode } = useSSE(() => {}, () => {})

  const marketStatus = (() => {
    const now = new Date()
    const ist = new Date(now.toLocaleString('en-US', { timeZone: 'Asia/Kolkata' }))
    const h = ist.getHours(), m = ist.getMinutes()
    const mins = h * 60 + m
    const day = ist.getDay()
    if (day === 0 || day === 6) return { label: 'CLOSED', cls: 'warn' }
    if (mins < 9 * 60 + 15) return { label: 'PRE-OPEN', cls: 'info' }
    if (mins <= 15 * 60 + 30) return { label: 'MARKET OPEN', cls: 'ok' }
    return { label: 'CLOSED', cls: 'warn' }
  })()

  return (
    <header style={{
      display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center',
      padding: '10px 20px', borderBottom: '1px solid var(--line)',
      background: 'var(--bg2)', position: 'sticky', top: 0, zIndex: 100,
    }}>
      {/* Logo */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginRight: 8 }}>
        <span style={{ width: 8, height: 8, borderRadius: '50%',
                        background: 'var(--g)', display: 'inline-block' }} />
        <span style={{ fontWeight: 700, fontSize: 16, letterSpacing: 0.3 }}>QuantEdge</span>
      </div>

      {/* Paper mode badge — always visible */}
      <span className="pill paper">📋 PAPER MODE — READ ONLY</span>

      {/* Market status */}
      <span className={`pill ${marketStatus.cls}`}>{marketStatus.label}</span>

      {/* IST clock */}
      <span className="pill info"><ISTClock /></span>

      {/* Feed health + SSE mode */}
      <FeedPill feed={feed} sseMode={sseMode} />

      {/* Universe coverage — only show when engine is running and data is from today */}
      {feed?.usable != null ? (
        <span className="pill">
          {feed.usable}
          {feed.universe_size != null ? `/${feed.universe_size}` : ''}
          {' '}instruments
        </span>
      ) : (
        <span className="pill" style={{ color: 'var(--mut)' }}>
          ⚙ Engine offline
        </span>
      )}

      {/* No live orders indicator */}
      <span className="pill" style={{ marginLeft: 'auto', color: 'var(--mut)' }}>
        No live orders
      </span>
    </header>
  )
}

import { useState, useEffect, useCallback, useRef } from 'react'

const BASE = '/api/v1'
const SSE_URL = '/api/events'

/**
 * Named phase of the useApi async lifecycle.
 *   loading   — first load, no data available yet
 *   success   — data fetched successfully (shown even during background interval refetch)
 *   error     — last fetch failed; data may be null or stale
 *
 * Note: on interval refetch, the phase stays 'success' (previous data is kept) so the
 * UI never flickers back to a loading skeleton between refreshes.
 */
export type FetchPhase = 'loading' | 'success' | 'error'

/** Fetch JSON from a backend API endpoint with auto-refresh and stale protection.
 *  Uses REST polling at the given interval. */
export function useApi<T>(
  endpoint: string,
  intervalMs: number = 5000,
): { data: T | null; loading: boolean; error: string | null; fetchPhase: FetchPhase; refetch: () => void } {
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const mountedRef = useRef(true)

  const fetchData = useCallback(async () => {
    if (abortRef.current) abortRef.current.abort()
    abortRef.current = new AbortController()
    // Clear any previous error before each attempt so loading and error are
    // never simultaneously true (prevents the implicit loading+error state).
    setError(null)
    try {
      const res = await fetch(`${BASE}/${endpoint}`, {
        signal: abortRef.current.signal,
        headers: { Accept: 'application/json' },
      })
      if (!mountedRef.current) return
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const json = await res.json()
      if (!mountedRef.current) return
      setData(json)
      setError(null)
    } catch (e: unknown) {
      if (!mountedRef.current) return
      if (e instanceof Error && e.name === 'AbortError') return
      setError(e instanceof Error ? e.message : 'Network error')
    } finally {
      if (mountedRef.current) setLoading(false)
    }
  }, [endpoint])

  useEffect(() => {
    mountedRef.current = true
    setLoading(true)
    fetchData()
    if (intervalMs > 0) {
      const id = setInterval(fetchData, intervalMs)
      return () => { clearInterval(id); mountedRef.current = false }
    }
    return () => { mountedRef.current = false }
  }, [fetchData, intervalMs])

  return { data, loading, error, fetchPhase: error ? 'error' : !data ? 'loading' : 'success', refetch: fetchData }
}

/** One-off fetch (no polling). */
export async function apiFetch<T>(endpoint: string): Promise<T> {
  const res = await fetch(`${BASE}/${endpoint}`, { headers: { Accept: 'application/json' } })
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`)
  return res.json()
}

/** Discrete state of the SSE connection managed by useSSE.
 *
 *  Transitions:
 *    polling_fallback ──► connecting     (EventSource created on first mount)
 *    connecting       ──► connected      (onopen fires)
 *    connected        ──► retrying       (onerror fires; count < SSE_MAX_RETRIES; browser auto-reconnects)
 *    retrying         ──► connected      (browser reconnects; onopen fires again; count resets)
 *    retrying         ──► polling_fallback (onerror fires; count reaches SSE_MAX_RETRIES)
 *    connected        ──► polling_fallback (3rd consecutive error without an intervening success)
 *
 *  polling_fallback is also the initial state when EventSource is unavailable in the environment.
 */
export type SseConnectionState = 'polling_fallback' | 'connecting' | 'connected' | 'retrying'

/** Number of consecutive SSE errors before the hook gives up and falls back to REST polling. */
const SSE_MAX_RETRIES = 3

/** SSE event types emitted by /api/events */
export interface SSEOverview {
  asof?: string
  session_date?: string
  market_status?: string
  feed_mode?: string
  feed_age_s?: number
  mood?: { score: number; label: string; nifty_pct?: number }
  LONG?: unknown[]
  SHORT?: unknown[]
  INDEX?: unknown[]
  usable?: number
  universe_size?: number
  stats?: Record<string, number>
}

export interface SSEPaper {
  asof?: string
  daily_net_pnl_rs?: number
  total_equity_rs?: number
  available_capital?: number
  daily_limit_active?: boolean
  open_positions?: unknown[]
  total_trades?: number
  wins?: number
  losses?: number
  signal_dedup?: { consumed_today: number; duplicates_prevented: number; audit_events: number }
  reconciliation_status?: { ok: boolean; issues: string[] }
}

/** Subscribe to Server-Sent Events from /api/events.
 *
 *  Calls onOverview when signal/feed state changes, onPaper when paper state changes.
 *  Automatically falls back to REST polling if EventSource is unavailable or the SSE
 *  connection fails after SSE_MAX_RETRIES consecutive errors.
 *
 *  Returns:
 *    connectionState — the named SseConnectionState (use this for new code)
 *    connected       — true only when connectionState === 'connected' (backward compat)
 *    mode            — 'sse' when connected or retrying, 'polling' otherwise (backward compat)
 */
export function useSSE(
  onOverview: (data: SSEOverview) => void,
  onPaper: (data: SSEPaper) => void,
): { connectionState: SseConnectionState; connected: boolean; mode: 'sse' | 'polling' } {
  const [connectionState, setConnectionState] = useState<SseConnectionState>('polling_fallback')
  const errorCountRef = useRef(0)
  const esRef = useRef<EventSource | null>(null)

  useEffect(() => {
    if (typeof EventSource === 'undefined') {
      // connectionState already 'polling_fallback' (the initial state); nothing to do
      return
    }

    const connect = () => {
      if (esRef.current) {
        esRef.current.close()
      }
      setConnectionState('connecting')
      const es = new EventSource(SSE_URL)
      esRef.current = es

      es.onopen = () => {
        setConnectionState('connected')
        errorCountRef.current = 0
      }

      es.addEventListener('overview', (e: MessageEvent) => {
        try { onOverview(JSON.parse(e.data)) } catch { /* ignore parse errors */ }
      })

      es.addEventListener('paper', (e: MessageEvent) => {
        try { onPaper(JSON.parse(e.data)) } catch { /* ignore parse errors */ }
      })

      es.addEventListener('ping', () => {
        // Keep-alive — no action needed
      })

      es.onerror = () => {
        errorCountRef.current += 1
        if (errorCountRef.current >= SSE_MAX_RETRIES) {
          // Too many consecutive errors — close and fall back to REST polling permanently
          es.close()
          setConnectionState('polling_fallback')
        } else {
          // Browser will auto-reconnect; reflect the in-progress retry
          setConnectionState('retrying')
        }
      }
    }

    connect()

    return () => {
      esRef.current?.close()
      esRef.current = null
    }
  // useSSE intentionally omits onOverview/onPaper from deps to avoid re-connecting on
  // every parent render. The callbacks are wrapped in refs in the caller when needed.
  // (eslint-plugin-react-hooks not installed in this project)
  }, [])  // eslint-disable-line

  return {
    connectionState,
    // Backward-compatible derived fields so existing callers need no changes:
    connected: connectionState === 'connected',
    mode: (connectionState === 'connected' || connectionState === 'retrying') ? 'sse' : 'polling',
  }
}

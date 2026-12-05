import { useState, useEffect, useCallback, useRef } from 'react'

const BASE = '/api/v1'

/** Fetch JSON from a backend API endpoint with auto-refresh and stale protection. */
export function useApi<T>(
  endpoint: string,
  intervalMs: number = 5000,
): { data: T | null; loading: boolean; error: string | null; refetch: () => void } {
  const [data, setData] = useState<T | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const mountedRef = useRef(true)

  const fetchData = useCallback(async () => {
    if (abortRef.current) abortRef.current.abort()
    abortRef.current = new AbortController()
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

  return { data, loading, error, refetch: fetchData }
}

/** One-off fetch (no polling). */
export async function apiFetch<T>(endpoint: string): Promise<T> {
  const res = await fetch(`${BASE}/${endpoint}`, { headers: { Accept: 'application/json' } })
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`)
  return res.json()
}

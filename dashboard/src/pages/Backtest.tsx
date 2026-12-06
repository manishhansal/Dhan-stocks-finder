import React, { useState } from 'react'
import { useApi, apiFetch } from '../hooks/useApi'
import { Metric } from '../components/Metric'

interface Catalog {
  runs: Array<{
    run_id: string; variant_name: string; run_date: string
    status: string; is_sample: boolean; sessions?: number
  }>
}

interface RunDetail {
  manifest: {
    run_id: string; variant_name: string; strategy_version: string
    is_sample: boolean; sample_warning?: string
    data_range: { start_date: string; end_date: string; sessions: number }
    data_quality: Record<string, string>
  }
  metrics?: Record<string, unknown>
}

/** Discriminated union for the async run-detail fetch lifecycle.
 *
 *  Replaces three independent booleans (selected, loading, detail) that left
 *  the error and never-loaded cases indistinguishable.
 *
 *  idle    — no run selected yet
 *  loading — fetch in flight for selectedId
 *  loaded  — fetch succeeded; detail is available
 *  error   — fetch failed; no detail available
 */
type RunDetailState =
  | { status: 'idle' }
  | { status: 'loading' }
  | { status: 'loaded'; detail: RunDetail }
  | { status: 'error' }

export function BacktestPage() {
  const { data: catalog } = useApi<Catalog>('backtest/catalog', 60000)
  const [selected, setSelected] = useState<string | null>(null)
  const [runState, setRunState] = useState<RunDetailState>({ status: 'idle' })

  const loadRun = async (runId: string) => {
    setSelected(runId)
    setRunState({ status: 'loading' })
    try {
      const d = await apiFetch<RunDetail>(`backtest/runs/${runId}`)
      setRunState({ status: 'loaded', detail: d })
    } catch {
      setRunState({ status: 'error' })
    }
  }

  const runs = catalog?.runs ?? []

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto' }}>
      {/* Warning banner */}
      <div style={{
        background: 'rgba(210,153,34,0.1)', border: '1px solid var(--y)',
        borderRadius: 8, padding: '10px 14px', marginBottom: 16, fontSize: 12,
        color: 'var(--y)',
      }}>
        ⚠️ <strong>Backtesting Limitations:</strong> This backtester uses underlying future candles
        with an estimated option cost model. <strong>Real option OHLC data is not available from the Dhan API.</strong>{' '}
        Results are in R-multiples on the underlying future; actual premium P&L will differ due to
        gamma, theta, liquidity and execution slippage.
        Only <strong>out-of-sample (OOS)</strong> performance should inform forward estimates.
        A minimum of <strong>100+ trades</strong> across varied market conditions is needed before
        assessing strategy viability. <strong>Do not make trading decisions based on in-sample results.</strong>
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '340px 1fr', gap: 16, alignItems: 'start' }}>
        {/* Run catalog sidebar */}
        <div className="card">
          <h2>Completed Runs ({runs.length})</h2>
          {runs.length === 0 ? (
            <div style={{ color: 'var(--mut)', fontSize: 12 }}>
              <p>No runs yet. Run backtests with:</p>
              <code style={{ fontSize: 11 }}>python -m quantedge.backtest --save-run</code>
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              {runs.map(r => (
                <button key={r.run_id} onClick={() => loadRun(r.run_id)}
                  style={{
                    display: 'flex', flexDirection: 'column', gap: 4,
                    padding: '8px 10px', borderRadius: 6, border: 'none',
                    background: selected === r.run_id ? 'var(--b2)' : 'var(--bg3)',
                    color: selected === r.run_id ? '#fff' : 'var(--txt)',
                    cursor: 'pointer', textAlign: 'left',
                  }}>
                  <div style={{ fontSize: 12, fontWeight: 600 }}>
                    {r.variant_name.substring(0, 40)}
                  </div>
                  <div style={{ display: 'flex', gap: 8, fontSize: 11 }}>
                    <span className={selected === r.run_id ? '' : 'mut'}>{r.run_date}</span>
                    {r.sessions != null && <span>{r.sessions} sessions</span>}
                    {r.is_sample && <span style={{ color: 'var(--y)' }}>⚠ small sample</span>}
                  </div>
                </button>
              ))}
            </div>
          )}
        </div>

        {/* Run detail */}
        <div>
          {runState.status === 'idle' ? (
            <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
              Select a run to view results
            </div>
          ) : runState.status === 'loading' ? (
            <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
              Loading…
            </div>
          ) : runState.status === 'error' ? (
            <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
              Could not load run details
            </div>
          ) : (
            <>
              {runState.detail.manifest.is_sample && (
                <div style={{
                  background: 'rgba(210,153,34,0.1)', border: '1px solid var(--y)',
                  borderRadius: 8, padding: '8px 12px', marginBottom: 12,
                  fontSize: 12, color: 'var(--y)',
                }}>
                  ⚠️ {runState.detail.manifest.sample_warning}
                </div>
              )}

              <div className="card" style={{ marginBottom: 12 }}>
                <h2>{runState.detail.manifest.variant_name}</h2>
                <div style={{ fontSize: 12, color: 'var(--mut)', marginBottom: 12 }}>
                  Run ID: <span style={{ fontFamily: 'var(--font-mono)', color: 'var(--b)' }}>
                    {runState.detail.manifest.run_id.substring(0, 32)}…
                  </span>
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
                  <Metric label="Strategy" value={runState.detail.manifest.strategy_version} />
                  <Metric label="Data Start" value={runState.detail.manifest.data_range.start_date} />
                  <Metric label="Data End" value={runState.detail.manifest.data_range.end_date} />
                  <Metric label="Sessions" value={runState.detail.manifest.data_range.sessions} />
                </div>
              </div>

              {runState.detail.metrics && (
                <div className="card" style={{ marginBottom: 12 }}>
                  <h2>Metrics</h2>
                  {(['IS', 'OOS'] as const).map(period => {
                    const m = (runState.detail.metrics as Record<string, Record<string, unknown>>)[period]
                    if (!m) return null
                    return (
                      <div key={period} style={{ marginBottom: 16 }}>
                        <div style={{ fontSize: 12, fontWeight: 700, color: period === 'OOS' ? 'var(--b)' : 'var(--mut)',
                                       marginBottom: 8, textTransform: 'uppercase', letterSpacing: 1 }}>
                          {period === 'OOS' ? '📊 Out-of-Sample (OOS) ← trust this' : 'In-Sample (IS)'}
                        </div>
                        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(100px, 1fr))',
                                       gap: 8 }}>
                          {Object.entries(m).filter(([k]) =>
                            ['n', 'win_rate', 'net', 'profit_factor', 'max_dd'].includes(k)
                          ).map(([k, v]) => (
                            <Metric key={k} label={k} value={typeof v === 'number' ? v.toFixed(3) : String(v)} />
                          ))}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}

              <div className="card">
                <h2>Data Quality</h2>
                {Object.entries(runState.detail.manifest.data_quality).map(([k, v]) => (
                  <div key={k} style={{ fontSize: 12, padding: '4px 0',
                                         borderBottom: '1px solid var(--line)' }}>
                    <span className="mut">{k}: </span>{v}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

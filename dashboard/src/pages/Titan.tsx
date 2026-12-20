import React, { useState } from 'react'
import { useApi } from '../hooks/useApi'
import type { TitanStateResponse, TitanSetupRow, TitanStage } from '../types'

const POLL_MS = 10_000  // refresh every 10 s while page is open

// ── Stage colour and label ────────────────────────────────────────────────────

function stageBg(stage: TitanStage): string {
  if (stage < 0)   return '#1a1a2e'          // waiting — dark
  if (stage === 0) return '#0d1117'           // no break
  if (stage === 1) return '#1c2027'           // break only
  if (stage === 2) return '#1a2535'           // initial pass
  if (stage === 3) return '#1a3040'           // state open
  if (stage === 4) return '#1a3818'           // follow qual (green tint)
  if (stage === 5) return '#223311'           // room ok (brighter green)
  return '#0a2a0a'                            // stage 6 strict (deep green)
}

function stageLabel(stage: TitanStage): string {
  const labels: Record<number, string> = {
    '-1': 'Waiting',
     0:   'No break',
     1:   'Break',
     2:   'Initial ✓',
     3:   'Open ✓',
     4:   'Quality ✓',
     5:   'Room ✓',
     6:   'STRICT ✓',
  }
  return labels[stage] ?? `Stage ${stage}`
}

function stageColor(stage: TitanStage): string {
  if (stage >= 6) return '#43e2b2'   // mint
  if (stage >= 4) return '#7ec87e'   // soft green
  if (stage >= 2) return '#6ea8d8'   // blue
  if (stage === 1) return '#ffd17a'  // amber
  return 'var(--mut)'
}

// ── Side badge ────────────────────────────────────────────────────────────────

function SideBadge({ side }: { side: 'BUY' | 'SELL' }) {
  const color = side === 'BUY' ? '#43e2b2' : '#ff8291'
  return (
    <span style={{
      background: `${color}20`,
      color,
      border: `1px solid ${color}50`,
      borderRadius: 4,
      padding: '1px 7px',
      fontSize: 11,
      fontWeight: 700,
    }}>
      {side === 'BUY' ? '▲ CE' : '▼ PE'}
    </span>
  )
}

// ── Fail pill list ────────────────────────────────────────────────────────────

function FailList({ items, label }: { items: string[]; label: string }) {
  if (!items?.length) return null
  return (
    <span style={{ fontSize: 10, color: '#ff8291' }} title={label}>
      {items.join(', ')}
    </span>
  )
}

// ── Follow-up cell ────────────────────────────────────────────────────────────

interface FollowUpSummary {
  raw: boolean
  stage: number
  strict: boolean
  ct: string
  followFail?: string[]
  rr?: number | null
}

function FollowUp({ fu, lag }: { fu?: FollowUpSummary | null; lag: number }) {
  if (fu === undefined || fu === null) {
    return <span style={{ color: 'var(--mut)', fontSize: 11 }}>T+{lag}: –</span>
  }
  const icon = fu.strict ? '✅' : fu.raw ? '🔶' : '🔴'
  const rr = fu.rr != null ? ` ${fu.rr.toFixed(1)}R` : ''
  const ff = fu.followFail?.slice(0, 2).join(', ') ?? ''
  return (
    <span style={{ fontSize: 11, color: fu.strict ? '#43e2b2' : fu.raw ? '#ffd17a' : 'var(--mut)' }}>
      {icon} T+{lag}@{fu.ct}{rr}
      {ff ? <span style={{ color: '#ff8291', marginLeft: 3 }}>[{ff}]</span> : null}
    </span>
  )
}

// ── Setup row ─────────────────────────────────────────────────────────────────

function SetupCard({ s }: { s: TitanSetupRow }) {
  const [expanded, setExpanded] = useState(false)
  const bg = stageBg(s.stage as TitanStage)
  const sc = stageColor(s.stage as TitanStage)

  return (
    <div
      style={{
        background: bg,
        border: '1px solid #2a3a4a',
        borderRadius: 6,
        padding: '8px 12px',
        marginBottom: 6,
        cursor: 'pointer',
        userSelect: 'none',
      }}
      onClick={() => setExpanded(e => !e)}
    >
      <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
        {/* Side + symbol */}
        <SideBadge side={s.side as 'BUY' | 'SELL'} />
        <span style={{ fontWeight: 700, minWidth: 110 }}>{s.symbol}</span>

        {/* Signal bar time */}
        <span style={{ color: 'var(--mut)', fontSize: 12 }}>
          {s.t}→{s.ct}
        </span>

        {/* Score */}
        <span style={{ fontSize: 12, color: s.score >= 90 ? '#43e2b2' : 'var(--txt)' }}>
          {s.score}pts
        </span>

        {/* Level */}
        <span style={{ fontSize: 12 }}>
          ₹{s.level?.toFixed ? s.level.toFixed(2) : s.level}
        </span>

        {/* ATR */}
        <span style={{ fontSize: 11, color: 'var(--mut)' }}>
          ATR {s.atr?.toFixed ? s.atr.toFixed(2) : '–'}
        </span>

        {/* RVOL */}
        <span style={{ fontSize: 11, color: s.rvol >= 1.5 ? '#7ec87e' : 'var(--mut)' }}>
          {s.rvol?.toFixed ? s.rvol.toFixed(2) : '–'}×
        </span>

        {/* Stage */}
        <span style={{ fontSize: 11, color: sc, fontWeight: 700 }}>
          {stageLabel(s.stage as TitanStage)}
        </span>

        {/* Break time */}
        {s.break && (
          <span style={{ fontSize: 11, color: '#ffd17a' }}>
            Break@{s.break}
          </span>
        )}
        {s.pass && (
          <span style={{ fontSize: 11, color: '#43e2b2' }}>
            Strict@{s.pass}
          </span>
        )}

        {/* SignalFail */}
        {s.signalFail?.length > 0 && (
          <span style={{ fontSize: 10, color: '#ff829180' }}>
            ⚠ {s.signalFail.join(', ')}
          </span>
        )}
      </div>

      {/* Follow-up row */}
      <div style={{ display: 'flex', gap: 16, marginTop: 4, paddingLeft: 2 }}>
        <FollowUp fu={s.t1 as FollowUpSummary | null | undefined} lag={1} />
        <FollowUp fu={s.t2 as FollowUpSummary | null | undefined} lag={2} />
      </div>

      {/* Expanded detail */}
      {expanded && (
        <div style={{ marginTop: 8, paddingTop: 8, borderTop: '1px solid #2a3a4a', fontSize: 11, color: 'var(--mut)' }}>
          <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }}>
            <span>Target: ₹{s.target?.toFixed ? s.target.toFixed(2) : '–'}</span>
            <span>VWAP dist: {s.distance?.toFixed ? s.distance.toFixed(2) : '–'} ATR</span>
            <span>Pressure: {s.pressure?.toFixed ? s.pressure.toFixed(3) : '–'}</span>
            <span>Scope: {s.execution_scope ?? 'PAPER_ONLY'}</span>
          </div>
          {/* T+1 detail */}
          {s.t1 && (s.t1.followFail?.length > 0 || s.t1.stateFail?.length > 0 || s.t1.roomFail?.length > 0) && (
            <div style={{ marginTop: 4 }}>
              T+1 fails:&nbsp;
              <FailList items={s.t1.stateFail ?? []} label="State" />
              <FailList items={s.t1.followFail ?? []} label="Follow" />
              <FailList items={s.t1.roomFail ?? []} label="Room" />
              <FailList items={s.t1.riskFail ?? []} label="Risk" />
            </div>
          )}
          {/* T+2 detail */}
          {s.t2 && (s.t2.followFail?.length > 0 || s.t2.stateFail?.length > 0 || s.t2.roomFail?.length > 0) && (
            <div style={{ marginTop: 4 }}>
              T+2 fails:&nbsp;
              <FailList items={s.t2.stateFail ?? []} label="State" />
              <FailList items={s.t2.followFail ?? []} label="Follow" />
              <FailList items={s.t2.roomFail ?? []} label="Room" />
              <FailList items={s.t2.riskFail ?? []} label="Risk" />
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ── Summary bar ───────────────────────────────────────────────────────────────

function SummaryBar({ summary, asOf, mode }: {
  summary: TitanStateResponse['summary'] | undefined
  asOf: string | null
  mode: string
}) {
  const counts = summary?.stage_counts ?? {}
  const cumul = [1, 2, 3, 4, 5, 6].map(k => {
    let total = 0
    for (const [sk, v] of Object.entries(counts)) {
      if (parseInt(sk) >= k) total += (v as number)
    }
    return total
  })

  return (
    <div className="card" style={{ marginBottom: 12 }}>
      <div style={{ display: 'flex', gap: 16, alignItems: 'center', flexWrap: 'wrap' }}>
        <span style={{ color: 'var(--mut)', fontSize: 12 }}>
          Mode: <b style={{ color: mode === 'paper' ? '#43e2b2' : mode === 'review' ? '#ffd17a' : 'var(--mut)' }}>
            {mode.toUpperCase()}
          </b>
        </span>
        <span style={{ fontSize: 12 }}>
          Labels: <b>{summary?.total_labels ?? '–'}</b>
        </span>
        <span style={{ fontSize: 12 }}>
          Breaks: <b>{summary?.breaks ?? '–'}</b>
        </span>
        <span style={{ color: '#6ea8d8', fontSize: 12 }}>
          Stage≥2: <b>{cumul[1] ?? '–'}</b>
        </span>
        <span style={{ color: '#7ec87e', fontSize: 12 }}>
          Stage≥4: <b>{cumul[3] ?? '–'}</b>
        </span>
        <span style={{ color: '#43e2b2', fontSize: 12 }}>
          Strict: <b>{cumul[5] ?? '–'}</b>
        </span>
        {asOf && (
          <span style={{ color: 'var(--mut)', fontSize: 11 }}>
            as-of {asOf}
          </span>
        )}
        <span style={{ color: 'var(--mut)', fontSize: 11 }}>
          PAPER_ONLY
        </span>
      </div>
    </div>
  )
}

// ── Filter bar ────────────────────────────────────────────────────────────────

function FilterBar({
  sideFilter, setSideFilter,
  stageFilter, setStageFilter,
  total,
}: {
  sideFilter: string; setSideFilter: (s: string) => void
  stageFilter: number; setStageFilter: (n: number) => void
  total: number
}) {
  return (
    <div style={{ display: 'flex', gap: 10, marginBottom: 10, flexWrap: 'wrap', alignItems: 'center' }}>
      <span style={{ color: 'var(--mut)', fontSize: 12 }}>{total} setup{total !== 1 ? 's' : ''}</span>
      <select
        value={sideFilter}
        onChange={e => setSideFilter(e.target.value)}
        style={{ fontSize: 12, padding: '2px 8px', background: '#1e2a3a', color: 'var(--txt)', border: '1px solid #2a3a4a', borderRadius: 4 }}
      >
        <option value="">Both sides</option>
        <option value="BUY">BUY (CE)</option>
        <option value="SELL">SELL (PE)</option>
      </select>
      <select
        value={stageFilter}
        onChange={e => setStageFilter(parseInt(e.target.value))}
        style={{ fontSize: 12, padding: '2px 8px', background: '#1e2a3a', color: 'var(--txt)', border: '1px solid #2a3a4a', borderRadius: 4 }}
      >
        <option value={-1}>All stages</option>
        <option value={1}>Stage ≥ 1 (Break)</option>
        <option value={2}>Stage ≥ 2 (Initial ✓)</option>
        <option value={3}>Stage ≥ 3 (Open ✓)</option>
        <option value={4}>Stage ≥ 4 (Quality ✓)</option>
        <option value={5}>Stage ≥ 5 (Room ✓)</option>
        <option value={6}>Stage 6 (Strict)</option>
      </select>
    </div>
  )
}

// ── Main page ─────────────────────────────────────────────────────────────────

export function TitanPage() {
  const { data, loading, error } = useApi<TitanStateResponse>('titan', POLL_MS)
  const [sideFilter, setSideFilter] = useState<string>('')
  const [stageFilter, setStageFilter] = useState<number>(-1)

  if (loading && !data) {
    return <div className="card"><p style={{ color: 'var(--mut)' }}>Loading TITAN data…</p></div>
  }

  if (error && !data) {
    return <div className="card"><p style={{ color: '#ff8291' }}>Error: {error}</p></div>
  }

  const setups = data?.setups ?? []
  const mode = data?.mode ?? 'off'

  if (mode === 'off' || setups.length === 0) {
    return (
      <div style={{ padding: '12px 16px' }}>
        <h2 style={{ marginBottom: 10 }}>TITAN 5m Scanner</h2>
        <SummaryBar summary={data?.summary} asOf={data?.as_of ?? null} mode={mode} />
        <div className="card" style={{ color: 'var(--mut)', fontSize: 14 }}>
          {mode === 'off'
            ? 'TITAN engine is not running. Start with --titan-mode paper or review.'
            : 'No TITAN setups in the current session yet.'}
        </div>
      </div>
    )
  }

  // Apply client-side filters
  let filtered = setups
  if (sideFilter) {
    filtered = filtered.filter(s => s.side === sideFilter)
  }
  if (stageFilter > -1) {
    filtered = filtered.filter(s => s.stage >= stageFilter)
  }

  // Sort by stage descending, then by time
  filtered = [...filtered].sort((a, b) => {
    if (b.stage !== a.stage) return b.stage - a.stage
    return a.t.localeCompare(b.t)
  })

  return (
    <div style={{ padding: '12px 16px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 10 }}>
        <h2 style={{ margin: 0 }}>TITAN 5m Scanner</h2>
        {error && (
          <span style={{ color: '#ff8291', fontSize: 12 }}>⚠ {error}</span>
        )}
      </div>

      <SummaryBar summary={data?.summary} asOf={data?.as_of ?? null} mode={mode} />

      <FilterBar
        sideFilter={sideFilter} setSideFilter={setSideFilter}
        stageFilter={stageFilter} setStageFilter={setStageFilter}
        total={filtered.length}
      />

      {filtered.length === 0 ? (
        <div className="card" style={{ color: 'var(--mut)', fontSize: 13 }}>
          No setups match the current filters.
        </div>
      ) : (
        <div>
          {filtered.map(s => (
            <SetupCard key={s.setup_id ?? `${s.symbol}-${s.side}-${s.t}`} s={s} />
          ))}
        </div>
      )}

      {/* Stage legend */}
      <div className="card" style={{ marginTop: 16 }}>
        <div style={{ fontSize: 11, color: 'var(--mut)', display: 'flex', gap: 16, flexWrap: 'wrap' }}>
          {[-1, 0, 1, 2, 3, 4, 5, 6].map(k => (
            <span key={k} style={{ color: stageColor(k as TitanStage) }}>
              {k}: {stageLabel(k as TitanStage)}
            </span>
          ))}
        </div>
      </div>
    </div>
  )
}

import React, { useState } from 'react'
import { useApi, apiFetch } from '../hooks/useApi'
import { Metric, fmt, fmtPct } from '../components/Metric'

interface ReportList { total: number; reports: Array<{
  session_date: string; total_trades?: number;
  daily_net_pnl_rs?: number; win_rate?: number; path: string
}> }

interface DailyReport {
  session_date: string; strategy_version?: string; git_sha?: string
  starting_capital_rs?: number; total_equity_rs?: number
  daily_net_pnl_rs?: number; daily_gross_pnl_rs?: number
  total_trades?: number; wins?: number; losses?: number
  win_rate?: number; avg_win_rs?: number; avg_loss_rs?: number
  profit_factor?: number; daily_loss_limit_rs?: number
  daily_limit_active?: boolean; signal_dedup?: Record<string, number>
  closed_trades?: unknown[]
}

export function ReportsPage() {
  const { data: list } = useApi<ReportList>('reports/list', 30000)
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const [report, setReport] = useState<DailyReport | null>(null)
  const [loadingReport, setLoadingReport] = useState(false)

  const loadReport = async (date: string) => {
    setSelectedDate(date)
    setLoadingReport(true)
    try {
      const r = await apiFetch<DailyReport>(`reports/daily?date=${date}`)
      setReport(r)
    } catch {
      setReport(null)
    } finally {
      setLoadingReport(false)
    }
  }

  return (
    <div style={{ padding: '16px 20px', maxWidth: 1500, margin: '0 auto',
                   display: 'grid', gridTemplateColumns: '300px 1fr', gap: 16,
                   alignItems: 'start' }}>
      {/* Report list sidebar */}
      <div className="card">
        <h2>Daily Reports ({list?.total ?? 0})</h2>
        {(list?.reports ?? []).length === 0 ? (
          <div style={{ color: 'var(--mut)', fontSize: 12 }}>No reports available yet.</div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            {list!.reports.map(r => (
              <button
                key={r.session_date}
                onClick={() => loadReport(r.session_date)}
                style={{
                  display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                  padding: '8px 10px', borderRadius: 6, border: 'none',
                  background: selectedDate === r.session_date ? 'var(--b2)' : 'var(--bg3)',
                  color: selectedDate === r.session_date ? '#fff' : 'var(--txt)',
                  cursor: 'pointer', textAlign: 'left',
                }}
              >
                <span style={{ fontSize: 13 }}>{r.session_date}</span>
                <div style={{ display: 'flex', gap: 6, fontSize: 11 }}>
                  {r.total_trades != null && (
                    <span className="mut">{r.total_trades}T</span>
                  )}
                  {r.daily_net_pnl_rs != null && (
                    <span style={{ color: (r.daily_net_pnl_rs ?? 0) >= 0 ? 'var(--g)' : 'var(--r)' }}>
                      {fmt(r.daily_net_pnl_rs)}
                    </span>
                  )}
                </div>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Report detail */}
      <div>
        {!selectedDate ? (
          <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
            Select a date from the sidebar to view the daily report
          </div>
        ) : loadingReport ? (
          <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
            Loading…
          </div>
        ) : !report ? (
          <div className="card" style={{ padding: 40, textAlign: 'center', color: 'var(--mut)' }}>
            No daily report found for {selectedDate}
          </div>
        ) : (
          <>
            <div className="card" style={{ marginBottom: 12 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between',
                             alignItems: 'flex-start', marginBottom: 12 }}>
                <div>
                  <h2 style={{ fontSize: 16, margin: 0 }}>{report.session_date}</h2>
                  <div style={{ fontSize: 11, color: 'var(--mut)', marginTop: 2 }}>
                    {report.strategy_version} · {report.git_sha?.substring(0, 7)}
                  </div>
                </div>
                {report.daily_limit_active && (
                  <span className="pill bad">⛔ LIMIT BREACHED</span>
                )}
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(130px, 1fr))',
                             gap: 12 }}>
                <Metric label="Net P&L" value={fmt(report.daily_net_pnl_rs)} large
                  color={(report.daily_net_pnl_rs ?? 0) >= 0 ? 'green' : 'red'} />
                <Metric label="Trades" value={report.total_trades ?? 0}
                  sub={`${report.wins ?? 0}W / ${report.losses ?? 0}L`} />
                <Metric label="Win Rate" value={fmtPct(report.win_rate)} />
                <Metric label="Profit Factor"
                  value={report.profit_factor != null ? report.profit_factor.toFixed(2) : '—'}
                  color={(report.profit_factor ?? 0) >= 1 ? 'green' : 'red'} />
                <Metric label="Avg Win" value={fmt(report.avg_win_rs)} color="green" />
                <Metric label="Avg Loss" value={fmt(report.avg_loss_rs)} color="red" />
              </div>
            </div>

            {report.signal_dedup && (
              <div className="card" style={{ marginBottom: 12 }}>
                <h2>Signal Deduplication</h2>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
                  {Object.entries(report.signal_dedup).map(([k, v]) => (
                    <Metric key={k} label={k.replace(/_/g, ' ')} value={String(v)} />
                  ))}
                </div>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  )
}

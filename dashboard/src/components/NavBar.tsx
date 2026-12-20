import React from 'react'

// TITAN-only navigation — legacy pages (Signals, Backtest, LiveTrading,
// MostActiveOptions) have been removed.
export type Page =
  | 'titan'
  | 'paper'
  | 'risk'
  | 'feed'
  | 'reports'
  | 'overview'
  | 'settings'

const NAV_ITEMS: { id: Page; label: string; icon: string }[] = [
  { id: 'titan',    label: 'TITAN 5m',   icon: '🎯' },
  { id: 'paper',    label: 'Paper Book', icon: '📋' },
  { id: 'risk',     label: 'Risk',       icon: '🛡️' },
  { id: 'feed',     label: 'Feed',       icon: '📡' },
  { id: 'reports',  label: 'Reports',    icon: '📂' },
  { id: 'overview', label: 'Overview',   icon: '📊' },
  { id: 'settings', label: 'Settings',   icon: '⚙️' },
]

interface NavBarProps {
  current: Page
  onChange: (page: Page) => void
}

export function NavBar({ current, onChange }: NavBarProps) {
  return (
    <nav style={{
      display: 'flex',
      gap: '4px',
      padding: '8px 12px',
      background: '#161b22',
      borderBottom: '1px solid #30363d',
      flexWrap: 'wrap',
    }}>
      {NAV_ITEMS.map(item => (
        <button
          key={item.id}
          onClick={() => onChange(item.id)}
          style={{
            padding: '6px 14px',
            background: current === item.id ? '#1f6feb' : 'transparent',
            color: current === item.id ? '#ffffff' : '#8b949e',
            border: `1px solid ${current === item.id ? '#1f6feb' : '#30363d'}`,
            borderRadius: '6px',
            cursor: 'pointer',
            fontSize: '13px',
            fontWeight: current === item.id ? 600 : 400,
            transition: 'all 0.15s',
          }}
        >
          {item.icon} {item.label}
        </button>
      ))}
    </nav>
  )
}

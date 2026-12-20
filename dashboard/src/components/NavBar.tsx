import React from 'react'

export type Page =
  | 'overview'
  | 'options'
  | 'signals'
  | 'titan'
  | 'paper'
  | 'live'
  | 'risk'
  | 'feed'
  | 'reports'
  | 'backtest'
  | 'settings'

const NAV_ITEMS: { id: Page; label: string; icon: string; live?: boolean }[] = [
  { id: 'overview',  label: 'Overview',      icon: '📊' },
  { id: 'options',   label: 'Active Options', icon: '⚡' },
  { id: 'signals',   label: 'Signals',       icon: '🔍' },
  { id: 'titan',     label: 'TITAN 5m',      icon: '🎯' },
  { id: 'paper',     label: 'Paper Trade',   icon: '📋' },
  { id: 'live',      label: 'Live Trading',  icon: '⚡', live: true },
  { id: 'risk',      label: 'Risk',          icon: '🛡️' },
  { id: 'feed',      label: 'Feed Health',   icon: '📡' },
  { id: 'reports',   label: 'Reports',       icon: '📂' },
  { id: 'backtest',  label: 'Backtesting',   icon: '🔬' },
  { id: 'settings',  label: 'Settings',      icon: '⚙️' },
]

interface NavBarProps {
  current: Page
  onChange: (page: Page) => void
}

export function NavBar({ current, onChange }: NavBarProps) {
  return (
    <nav style={{
      display: 'flex', gap: 2, padding: '8px 20px',
      borderBottom: '1px solid var(--line)', overflowX: 'auto',
      background: 'var(--bg)',
    }}>
      {NAV_ITEMS.map(item => (
        <button
          key={item.id}
          onClick={() => onChange(item.id)}
          style={{
            display: 'flex', alignItems: 'center', gap: 5,
            padding: '5px 12px', borderRadius: 6, border: 'none',
            background: current === item.id ? (item.live ? 'rgba(248,81,73,0.2)' : 'var(--b2)') : 'transparent',
            color: current === item.id
              ? (item.live ? '#f85149' : '#fff')
              : 'var(--mut)',
            fontSize: 13, fontWeight: current === item.id ? 600 : 400,
            cursor: 'pointer', whiteSpace: 'nowrap',
            transition: 'all 0.15s',
            outline: item.live && current !== item.id ? '1px solid rgba(248,81,73,0.3)' : 'none',
          }}
        >
          <span style={{ fontSize: 12 }}>{item.icon}</span>
          {item.label}
          {item.live && current !== item.id && (
            <span style={{
              width: 6, height: 6, borderRadius: 3, background: '#f85149',
              marginLeft: 2,
            }} />
          )}
        </button>
      ))}
    </nav>
  )
}

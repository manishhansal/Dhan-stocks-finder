import React from 'react'

interface MetricProps {
  label: string
  value: string | number | null | undefined
  sub?: string
  color?: 'default' | 'green' | 'red' | 'yellow' | 'blue' | 'muted'
  large?: boolean
}

const COLOR_MAP: Record<string, string> = {
  default: 'var(--txt)',
  green:   'var(--g)',
  red:     'var(--r)',
  yellow:  'var(--y)',
  blue:    'var(--b)',
  muted:   'var(--mut)',
}

export function Metric({ label, value, sub, color = 'default', large = false }: MetricProps) {
  const c = COLOR_MAP[color] ?? COLOR_MAP.default
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <span style={{ fontSize: 11, color: 'var(--mut)', textTransform: 'uppercase',
                     letterSpacing: '0.6px', fontWeight: 600 }}>
        {label}
      </span>
      <span style={{ fontSize: large ? 22 : 16, fontWeight: 600, color: c,
                     fontFamily: 'var(--font-mono)', lineHeight: 1.2 }}>
        {value ?? '—'}
      </span>
      {sub && (
        <span style={{ fontSize: 11, color: 'var(--mut)' }}>{sub}</span>
      )}
    </div>
  )
}

/** Formats a rupee value with sign and Indian locale formatting */
export function fmt(v: number | null | undefined, decimals = 0): string {
  if (v == null) return '—'
  const abs = Math.abs(v).toLocaleString('en-IN', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })
  return (v >= 0 ? '+' : '-') + '₹' + abs
}

/** Formats a plain number */
export function fmtN(v: number | null | undefined, decimals = 1): string {
  if (v == null) return '—'
  return v.toLocaleString('en-IN', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })
}

/** Formats a percentage */
export function fmtPct(v: number | null | undefined, decimals = 1): string {
  if (v == null) return '—'
  return `${v.toFixed(decimals)}%`
}

/** PnL color: positive=green, negative=red, zero=muted */
export function pnlColor(v: number | null | undefined): string {
  if (v == null) return 'var(--mut)'
  if (v > 0) return 'var(--g)'
  if (v < 0) return 'var(--r)'
  return 'var(--mut)'
}

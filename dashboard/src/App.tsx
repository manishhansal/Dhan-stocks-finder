import React, { useState } from 'react'
import { StatusBar } from './components/StatusBar'
import { NavBar, type Page } from './components/NavBar'
import { OverviewPage } from './pages/Overview'
import { MostActiveOptionsPage } from './pages/MostActiveOptions'
import { SignalsPage } from './pages/Signals'
import { TitanPage } from './pages/Titan'
import { PaperTradingPage } from './pages/PaperTrading'
import { RiskPage } from './pages/Risk'
import { FeedHealthPage } from './pages/FeedHealth'
import { ReportsPage } from './pages/Reports'
import { BacktestPage } from './pages/Backtest'
import { SettingsPage } from './pages/Settings'
import { LiveTradingPage } from './pages/LiveTrading'

export default function App() {
  const [page, setPage] = useState<Page>('overview')

  const renderPage = () => {
    switch (page) {
      case 'overview':  return <OverviewPage />
      case 'options':   return <MostActiveOptionsPage />
      case 'signals':   return <SignalsPage />
      case 'titan':     return <TitanPage />
      case 'paper':     return <PaperTradingPage />
      case 'live':      return <LiveTradingPage />
      case 'risk':      return <RiskPage />
      case 'feed':      return <FeedHealthPage />
      case 'reports':   return <ReportsPage />
      case 'backtest':  return <BacktestPage />
      case 'settings':  return <SettingsPage />
      default:          return <OverviewPage />
    }
  }

  return (
    <div style={{ minHeight: '100vh', display: 'flex', flexDirection: 'column' }}>
      <StatusBar />
      <NavBar current={page} onChange={setPage} />
      <main style={{ flex: 1, overflowX: 'hidden' }}>
        {renderPage()}
      </main>
    </div>
  )
}

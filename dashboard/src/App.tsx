import React, { useState } from 'react'
import { StatusBar } from './components/StatusBar'
import { NavBar, type Page } from './components/NavBar'
import { OverviewPage } from './pages/Overview'
import { TitanPage } from './pages/Titan'
import { PaperTradingPage } from './pages/PaperTrading'
import { RiskPage } from './pages/Risk'
import { FeedHealthPage } from './pages/FeedHealth'
import { ReportsPage } from './pages/Reports'
import { SettingsPage } from './pages/Settings'

export default function App() {
  const [page, setPage] = useState<Page>('titan')

  const renderPage = () => {
    switch (page) {
      case 'titan':    return <TitanPage />
      case 'paper':    return <PaperTradingPage />
      case 'risk':     return <RiskPage />
      case 'feed':     return <FeedHealthPage />
      case 'reports':  return <ReportsPage />
      case 'settings': return <SettingsPage />
      case 'overview': return <OverviewPage />
      default:         return <TitanPage />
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

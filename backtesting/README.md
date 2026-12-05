# QuantEdge Backtesting

This directory contains all backtesting run artifacts, results, and metadata.

## ⚠️ Important Limitations

The backtester replays the signal engine on **underlying future candles** using
an estimated option cost model. It does **not** use real option OHLC data.
Results are expressed in R-multiples on the underlying; actual premium P&L will
differ due to gamma, theta, liquidity and execution slippage.

Do not make trading decisions based solely on in-sample backtest results.
Only out-of-sample (OOS) performance is indicative of forward expectation.

## Directory Structure

```
backtesting/
├── catalog.json                     — index of all completed runs
├── schemas/                         — JSON schemas for run artifacts
│   ├── run-manifest.schema.json
│   ├── trade.schema.json
│   └── metrics.schema.json
├── runs/
│   └── YYYY/MM/YYYY-MM-DD/
│       └── RUN_ID/
│           ├── manifest.json        — run identity, config, data coverage
│           ├── configuration.json   — full Config snapshot
│           ├── metrics.json         — IS/OOS performance metrics
│           ├── trades.csv           — all trade-level results
│           ├── equity-curve.csv     — running equity by session
│           ├── drawdown-curve.csv   — drawdown series
│           ├── walk-forward.json    — walk-forward results
│           ├── data-quality.json    — missing data report
│           └── report.md            — human-readable run report
├── comparisons/
│   └── COMPARISON_ID/
│       ├── comparison.json
│       └── report.md
└── datasets/
    ├── catalog.json                 — available dataset inventory
    └── manifests/                   — dataset checksums and metadata
```

## Run Immutability

Once a run is marked `COMPLETED`, its artifacts are never modified.
A new configuration or code version must produce a new RUN_ID.

## Data Quality Policy

Every run must report:
- Number of sessions with complete data vs expected
- Instruments with missing candles
- OI data coverage per instrument
- Option data: NOT AVAILABLE (backtester uses estimated cost model)

Missing data is **never silently filled**. Affected results are labelled
`DATA_INCOMPLETE` in the metrics.

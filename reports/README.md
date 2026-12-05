# QuantEdge Reports

This directory contains all operational and trading reports for QuantEdge.

## Directory Structure

```
reports/
├── schemas/               — JSON schemas (versioned)
├── signals/YYYY/MM/YYYY-MM-DD/
│   ├── signals.jsonl      — signal event log (CONFIRMED, FADED, REVIVED, …)
│   ├── signals.csv        — CSV export
│   └── summary.json       — session signal summary
├── paper-trades/YYYY/MM/YYYY-MM-DD/
│   ├── trades.jsonl       — paper trade event log (OPENED, CLOSED, …)
│   ├── trades.csv         — CSV export
│   ├── entry-decisions.jsonl — every entry attempt with reason
│   └── risk-events.jsonl  — risk limit breaches
├── daily/YYYY/MM/YYYY-MM-DD/
│   ├── daily-report.json  — machine-readable daily summary
│   └── daily-report.md    — human-readable Markdown report
└── audit/YYYY/MM/YYYY-MM-DD/
    └── deduplication.jsonl — signal dedup audit events
```

## Notes

- All timestamps are Asia/Kolkata (IST).
- JSONL files are append-only event logs (never overwritten).
- JSON files are atomic-replace summaries.
- Paper trading only — no live orders.

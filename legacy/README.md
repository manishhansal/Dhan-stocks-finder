# QuantEdge v0.4 — Early Signals + Dhan OI companion

## Pine script
`QuantEdge_EarlySignals_v0_4.pine` is an intrabar early-signal prototype. The early markers can change/disappear before candle close. Confirmed markers are candle-close conditions. It does not contain options-chain data.

## Dhan API companion
The API module is a starter dashboard/data service design, not a turnkey production connection. Dhan credentials must be supplied locally, never shared in chat. The option-chain API is snapshot-based; the WebSocket feed supports live instrument updates including OI for subscribed contracts. A proper chain-wide streaming OI tracker requires contract discovery, subscription management, expiry handling, security IDs and OI snapshots/deltas.

### Current data capability
DhanHQ v2 exposes option-chain data (including option prices, OI, Greeks, bid/ask and volume) and WebSocket feed packets including OI for derivative contracts. Data cadence/entitlements and feed interpretation must be verified in the user's account. API authentication tokens should be kept private.

## Use
1. Paste Pine script into the chart editor and compile.
2. Validate early markers in replay/live paper observations; do not assume the markers are non-repainting.
3. The API service is a separate companion project; the Pine chart cannot magically consume its data. Connecting it to a browser/dashboard or alert bridge requires a separate integration.

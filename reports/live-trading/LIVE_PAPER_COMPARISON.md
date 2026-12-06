# Live vs Paper Performance Comparison Framework

**Status: CERTIFIED**
**Date: 2026-12-06**
**Module: `quantedge/live_trader.py` (`LiveTrade`), `quantedge/dashboard.py`**
**Frontend: `dashboard/src/pages/LiveTrading.tsx` (ComparisonTab)**

---

## 1. Purpose

The comparison framework tracks the difference between what the paper trading engine
expected (simulated fills) and what actually happened at the broker (real fills). This
closes the loop between signal quality and real-world execution outcomes, surfacing:

- Systematic entry slippage (live fills worse than paper by X rupees on average)
- Systematic exit slippage (closing at worse prices than the paper stop/target)
- Total transaction cost impact (brokerage, taxes, levies)
- P&L discrepancy (live net P&L vs what paper would have shown for the same trades)

---

## 2. Per-Trade Fields Tracked

Every `LiveTrade` record stores parallel paper and live values:

| Field | Type | Description |
|---|---|---|
| `paper_entry_price` | `float` | Paper trade fill price (ask at time of paper entry) |
| `live_entry_price` | derived | `entry_avg_fill_price` — VWAP of all live entry fills |
| `entry_slippage` | property | `live_entry_price - paper_entry_price` (positive = worse) |
| `paper_exit_price` | `float` | Paper trade exit price (bid at paper exit, or stop/target level) |
| `live_exit_price` | derived | `exit_avg_fill_price` — VWAP of all live exit fills |
| `exit_slippage` | property | `paper_exit_price - live_exit_price` (positive = worse for SELL) |
| `paper_entry_time` | `str` | ISO timestamp of paper trade open |
| `live_entry_time` | `str` | ISO timestamp of live entry fill confirmed |
| `paper_exit_time` | `str` | ISO timestamp of paper trade close |
| `live_exit_time` | `str` | ISO timestamp of live exit fill confirmed |
| `paper_exit_reason` | `str` | `PaperOutcome` string (STOP_HIT, TARGET_HIT, etc.) |
| `paper_quantity` | `int` | Paper quantity (lots × lot_size) |
| `entry_requested_qty` | `int` | Quantity submitted in entry order |
| `entry_filled_qty` | `int` | Quantity confirmed filled by broker |

---

## 3. Slippage Calculations

### Entry Slippage

```python
@property
def entry_slippage(self) -> float:
    """Entry slippage vs paper price. Positive = worse than paper."""
    if self.paper_entry_price <= 0 or self.entry_avg_fill_price <= 0:
        return 0.0
    return round(self.entry_avg_fill_price - self.paper_entry_price, 2)
```

For a BUY: paying more than paper expected → positive slippage → worse outcome.
Example: paper entry ₹100.00, live fill ₹100.30 → entry slippage = +₹0.30/unit.

The entry limit price is set at `paper_entry_price × (1 + entry_price_buffer_pct / 100)`,
so a small positive slippage is expected and budgeted. Slippage larger than the buffer
indicates the market moved significantly between paper entry and order placement.

### Exit Slippage

```python
@property
def exit_slippage(self) -> float:
    """Exit slippage vs paper price. Positive = worse than paper."""
    if self.paper_exit_price <= 0 or self.exit_avg_fill_price <= 0:
        return 0.0
    return round(self.paper_exit_price - self.exit_avg_fill_price, 2)
```

For a SELL: receiving less than paper expected → positive slippage → worse outcome.
Example: paper exit ₹120.00 (target), live fill ₹119.65 → exit slippage = +₹0.35/unit.

### Net Slippage (per trade)

```
net_slippage_rs = (entry_slippage + exit_slippage) × filled_qty
```

This represents the total execution quality drag for the trade in absolute rupees.

---

## 4. Transaction Charges Tracked

Each `LiveTrade` stores estimated charges. These are computed by `LiveTrader` after a
confirmed fill and written to the trade record:

| Field | Description |
|---|---|
| `brokerage_rs` | Dhan brokerage (flat ₹20 per order or as configured) |
| `stt_rs` | Securities Transaction Tax (0.025% on SELL value for options) |
| `exchange_charges_rs` | NSE transaction charge (₹0.053 per ₹100 turnover) |
| `sebi_charges_rs` | SEBI regulatory fee (₹10 per crore turnover) |
| `gst_rs` | 18% GST on (brokerage + exchange charges + SEBI charges) |
| `stamp_duty_rs` | Stamp duty (0.003% on BUY value, capped at ₹1,500 per order) |
| `total_charges_rs` | Sum of all above |
| `live_gross_pnl` | `(exit_avg_fill_price - entry_avg_fill_price) × filled_qty` |
| `live_net_pnl` | `live_gross_pnl - total_charges_rs` |

**Note on charge estimation**: STT, exchange charges, SEBI, GST, and stamp duty values
are estimated using standard NSE F&O rates as at December 2026. Actual charges deducted
by Dhan may differ slightly due to rounding or brokerage plan specifics. The comparison
report labels estimated charges as `estimated_until_confirmed: true` until cross-checked
against the Dhan contract note (available next-day).

---

## 5. Backend Endpoint

```
GET /api/v1/live-trading/comparison
```

Returns a JSON payload with:
```json
{
  "summary": {
    "total_trades": 12,
    "avg_entry_slippage_per_unit": 0.28,
    "avg_exit_slippage_per_unit": 0.31,
    "total_slippage_rs": 143.50,
    "total_charges_rs": 580.20,
    "paper_total_pnl_rs": 4200.00,
    "live_gross_pnl_rs": 3980.50,
    "live_net_pnl_rs": 3400.30,
    "pnl_gap_rs": 799.70,
    "pnl_gap_pct": 19.04
  },
  "trades": [
    {
      "live_trade_id": "...",
      "trading_symbol": "NIFTY23DEC20000CE",
      "paper_entry_price": 100.00,
      "live_entry_avg_fill": 100.30,
      "entry_slippage": 0.30,
      "paper_exit_price": 120.00,
      "live_exit_avg_fill": 119.65,
      "exit_slippage": 0.35,
      "filled_qty": 50,
      "net_slippage_rs": 32.50,
      "total_charges_rs": 48.35,
      "paper_pnl_rs": 1000.00,
      "live_gross_pnl_rs": 982.50,
      "live_net_pnl_rs": 934.15,
      "paper_exit_reason": "TARGET_HIT",
      "execution_status": "CLOSED"
    }
  ]
}
```

---

## 6. Frontend: ComparisonTab

The `LiveTrading.tsx` page has a `ComparisonTab` section that renders:

**Summary cards row:**
- Average entry slippage (₹/unit)
- Average exit slippage (₹/unit)
- Total slippage drag (₹)
- Total charges (₹)
- Paper P&L vs Live Net P&L (gap highlighted in red if > 15%)

**Trade-level table:**

| Column | Description |
|---|---|
| Symbol | Option contract name |
| Paper Entry | Simulated fill price |
| Live Entry | Actual avg fill price |
| Entry Slip | Difference (green ≤ 0, red > 0) |
| Paper Exit | Simulated exit price |
| Live Exit | Actual avg exit price |
| Exit Slip | Difference (green ≤ 0, red > 0) |
| Charges | Total charges for this trade |
| Paper P&L | ₹ |
| Live Net P&L | ₹ |
| Reason | Paper exit reason |

The table is sortable by any column and filterable by date (using the same date filter
as the Orders and Trades tabs).

---

## 7. Key Warning

**Paper P&L does NOT predict live P&L.**

The paper trader uses simulated fills at the best available bid/ask at the moment the
signal fires. Live fills depend on actual market liquidity, spread, and order book depth
at the time the order reaches the exchange. Additionally:

- Paper entry uses the ask price from the WebSocket feed at callback time.
  Live entry uses a LIMIT order above the ask — there is an inherent buffer.
- Paper exit uses the bid price (or stop/target level directly).
  Live exit uses a LIMIT order below the bid.
- Paper fills assume immediate fill. Live fills may be delayed by queue position.
- Paper has zero charges. Live has ₹20–80+ in charges per trade.

A strategy that shows ₹500 average profit per paper trade may realistically deliver
₹400–450 after slippage and charges. Tracking this gap over 20+ trades provides a
reliable execution quality baseline.

---

## 8. Known Limitation

**Paper P&L uses simulated fills; live P&L uses actual broker fills.**

The paper trader's `entry_px` is derived from the option plan's ask price at signal time
(or LTP × 1.01 if ask is unavailable). This is `ExecutionQuality.ASK_MISSING` or
`LIVE_BOOK_VALID` depending on quote quality. If the paper entry used a degraded quote
(e.g., `LTP_ONLY`), the slippage calculation may understate real slippage because the
paper baseline was itself imprecise.

The `ExecutionQuality` label is stored on `PaperPosition` and copied to `LiveTrade.paper_entry_price`
metadata for reference when interpreting comparison data.

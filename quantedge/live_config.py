"""Live trading configuration — completely independent of paper trading Config.

All live trading parameters are here. Changing these does NOT affect paper trading.
Changing paper trading Config does NOT affect live trading (except the instrument
and direction, which are always mirrored from the paper trade signal).

Defaults are CONSERVATIVE. The user must explicitly override to increase limits.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import time
from pathlib import Path

from .dhan_client import IST


@dataclass
class LiveConfig:
    """All configurable parameters for live trading.

    Capital and risk values are in Indian Rupees (INR).
    Times are IST 24-hour format.
    """

    # ── Capital allocation ──────────────────────────────────────────────────────
    # Maximum premium capital allocated to live trading.
    # MUST be set by the user. Never auto-increases.
    max_live_capital_rs: float = 75_000.0

    # Maximum premium per single live trade (absolute Rs limit).
    # Matches paper trading index_position_budget_rs = ₹20,000.
    max_premium_per_trade_rs: float = 20_000.0

    # Minimum lot-size budget: reject if one lot costs more than this.
    min_lot_budget_rs: float = 500.0

    # ── Per-trade risk ──────────────────────────────────────────────────────────
    # Maximum planned loss per live trade (Rs).
    # Matches paper_max_loss_per_trade_rs = ₹1,000.
    max_risk_per_trade_rs: float = 1_000.0

    # ── Daily limits ────────────────────────────────────────────────────────────
    # Maximum net loss per trading day before new live entries are blocked.
    # Matches paper_max_daily_loss_rs = ₹5,000.
    max_daily_loss_rs: float = 5_000.0

    # Maximum total open-position risk (sum of all open trades' planned risk).
    # 5× risk_per_trade = ₹5,000 (matches daily limit).
    max_aggregate_risk_rs: float = 5_000.0

    # ── Position limits ─────────────────────────────────────────────────────────
    # Maximum concurrent live open positions.
    # Matches paper_max_positions = 3.
    max_concurrent_positions: int = 3

    # Maximum live trades per day (new entries, not modifications).
    max_trades_per_day: int = 10

    # Maximum orders placed per day (includes modifications and cancels).
    max_orders_per_day: int = 30

    # Maximum quantity per single order (units, not lots).
    # Respects exchange freeze quantity rules.
    max_quantity_per_order: int = 300

    # ── Quote quality ────────────────────────────────────────────────────────────
    # Maximum age of an option quote before rejecting the trade.
    max_quote_age_s: float = 30.0

    # Maximum bid/ask spread as % of mid-price.
    max_spread_pct: float = 3.0

    # Maximum acceptable slippage as % of LTP (for LIMIT order price protection).
    max_slippage_pct: float = 1.0

    # ── Order execution ──────────────────────────────────────────────────────────
    # Seconds to wait for an entry order to fill before cancelling.
    max_order_timeout_s: float = 90.0

    # Maximum number of times to reprice an unfilled LIMIT order.
    max_reprice_attempts: int = 2

    # Price improvement per reprice as % of current price (increase for buy, decrease for sell).
    reprice_step_pct: float = 0.5

    # Price protection buffer above ask for entry LIMIT orders (% of ask).
    entry_price_buffer_pct: float = 0.3

    # Price protection buffer below bid for exit LIMIT orders (% of bid).
    exit_price_buffer_pct: float = 0.3

    # ── Session time controls ───────────────────────────────────────────────────
    # Last time new live entries are allowed.
    last_entry_time: time = time(14, 30)

    # Time to start square-off process.
    square_off_time: time = time(15, 15)

    # Hard deadline: escalate if any position still open after this.
    hard_exit_deadline: time = time(15, 25)

    # ── Reconciliation ───────────────────────────────────────────────────────────
    # Interval (seconds) between periodic reconciliation checks during market hours.
    reconciliation_interval_s: float = 60.0

    # Maximum number of reconciliation retries before marking MANUAL_INTERVENTION.
    max_reconciliation_retries: int = 3

    # ── Persistence ─────────────────────────────────────────────────────────────
    # Base directory for live trading reports.
    # If empty, uses {repo_root}/reports/live-trading/
    reports_base_dir: str = ""

    # ── Safety gates ────────────────────────────────────────────────────────────
    # Block trading if unrealized daily loss exceeds this fraction of max_daily_loss_rs.
    # 0.0 = check only realized P&L; 1.0 = include full unrealized.
    unrealized_loss_weight: float = 1.0

    # Warn if live allocation > this fraction of broker available balance.
    allocation_warning_threshold: float = 0.5

    # ── Exchange-specific ───────────────────────────────────────────────────────
    # NSE F&O freeze quantity (units). Orders above this need slicing.
    # Default: 2500 (conservative; actual freeze qty is instrument-specific).
    freeze_quantity: int = 2500

    # ── Persistence state ───────────────────────────────────────────────────────
    # Whether live trading is currently enabled. Persisted to disk.
    # Default: ALWAYS False on fresh install. Only set True by explicit user action.
    enabled: bool = False

    # ── Version ─────────────────────────────────────────────────────────────────
    config_version: str = "1.0"

    # ── Validation ──────────────────────────────────────────────────────────────

    def validate(self) -> list[str]:
        """Return a list of validation error strings (empty = valid)."""
        errors: list[str] = []

        if self.max_live_capital_rs <= 0:
            errors.append("max_live_capital_rs must be > 0")
        if self.max_premium_per_trade_rs <= 0:
            errors.append("max_premium_per_trade_rs must be > 0")
        if self.max_premium_per_trade_rs > self.max_live_capital_rs:
            errors.append("max_premium_per_trade_rs must be ≤ max_live_capital_rs")
        if self.max_risk_per_trade_rs <= 0:
            errors.append("max_risk_per_trade_rs must be > 0")
        if self.max_risk_per_trade_rs > self.max_premium_per_trade_rs:
            errors.append("max_risk_per_trade_rs must be ≤ max_premium_per_trade_rs")
        if self.max_daily_loss_rs <= 0:
            errors.append("max_daily_loss_rs must be > 0")
        if self.max_aggregate_risk_rs < self.max_risk_per_trade_rs:
            errors.append("max_aggregate_risk_rs must be ≥ max_risk_per_trade_rs")
        if self.max_concurrent_positions < 1:
            errors.append("max_concurrent_positions must be ≥ 1")
        if self.max_quote_age_s <= 0:
            errors.append("max_quote_age_s must be > 0")
        if self.max_order_timeout_s <= 0:
            errors.append("max_order_timeout_s must be > 0")
        if self.last_entry_time > time(14, 45):
            errors.append("last_entry_time must be ≤ 14:45")
        if self.square_off_time > time(15, 25):
            errors.append("square_off_time must be ≤ 15:25")

        # A daily loss limit smaller than a single trade's risk is incoherent: the very first trade
        # would instantly breach the daily limit and block all subsequent entries.
        if self.max_daily_loss_rs < self.max_risk_per_trade_rs:
            errors.append(
                "max_daily_loss_rs must be ≥ max_risk_per_trade_rs "
                f"(₹{self.max_daily_loss_rs:,.0f} < ₹{self.max_risk_per_trade_rs:,.0f})"
            )

        return errors

    def warnings(self) -> list[str]:
        """Return advisory warnings (non-blocking)."""
        w: list[str] = []
        if self.max_daily_loss_rs > self.max_live_capital_rs * 0.3:
            w.append(
                f"max_daily_loss_rs (₹{self.max_daily_loss_rs:,.0f}) is "
                f"> 30% of max_live_capital_rs (₹{self.max_live_capital_rs:,.0f})"
            )
        if self.max_risk_per_trade_rs > self.max_premium_per_trade_rs * 0.3:
            w.append(
                f"max_risk_per_trade_rs (₹{self.max_risk_per_trade_rs:,.0f}) is "
                f"> 30% of max_premium_per_trade_rs (₹{self.max_premium_per_trade_rs:,.0f})"
            )
        return w

    # ── Persistence ─────────────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        """Serialise to a JSON-safe dict."""
        d = asdict(self)
        d["last_entry_time"] = self.last_entry_time.strftime("%H:%M")
        d["square_off_time"] = self.square_off_time.strftime("%H:%M")
        d["hard_exit_deadline"] = self.hard_exit_deadline.strftime("%H:%M")
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "LiveConfig":
        """Deserialise from a dict (typically loaded from JSON)."""
        cfg = cls()
        for k, v in d.items():
            if k in ("last_entry_time", "square_off_time", "hard_exit_deadline"):
                try:
                    h, m = str(v).split(":")[:2]
                    setattr(cfg, k, time(int(h), int(m)))
                except (ValueError, TypeError) as exc:
                    import warnings as _w
                    _w.warn(
                        f"LiveConfig.from_dict: could not parse time field {k!r} = {v!r} ({exc}); "
                        f"using default value {getattr(cfg, k)!r}.",
                        UserWarning,
                        stacklevel=2,
                    )
            elif hasattr(cfg, k):
                try:
                    setattr(cfg, k, type(getattr(cfg, k))(v))
                except (ValueError, TypeError):
                    pass
        return cfg

    def save(self, path: Path) -> None:
        """Atomically save config to a JSON file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2))
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "LiveConfig":
        """Load from JSON file; returns default config if file missing or corrupt."""
        if not path.exists():
            return cls()
        try:
            return cls.from_dict(json.loads(path.read_text()))
        except (OSError, ValueError, TypeError):
            return cls()

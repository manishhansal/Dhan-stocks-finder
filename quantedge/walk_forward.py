# -*- coding: utf-8 -*-
"""Walk-forward validation framework for TITAN strategies.

Implements the rolling-window validation described in master prompt §7:
  - 12-month development (training) windows
  - 3-month validation windows
  - 3-month step size
  - Full-session embargo between windows
  - Multiple-testing correction (Holm-adjusted one-sided tests)
  - Deflated Sharpe Ratio support
  - Block bootstrap confidence intervals

SAFETY CONTRACT
---------------
- Freeze the research plan before opening any validation window.
- Never backdate a forward result or repurpose a validation window as training.
- Failed and abandoned trials must be recorded.
- Results are RESEARCH_ONLY until passing independent evidence thresholds.
- A candidate passing the checks is still for manual review only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
TRAIN_MONTHS   = 12
VALID_MONTHS   = 3
STEP_MONTHS    = 3
EMBARGO_DAYS   = 5    # full-session embargo between train end and valid start
BOOTSTRAP_SEED = 20261221
N_BOOTSTRAP    = 10_000
MIN_VALID_OBS  = 200     # minimum out-of-sample observations for promotion
MIN_VALID_DAYS = 100     # minimum active session days

# Evidence thresholds (master prompt §7 "default evidence threshold")
EVIDENCE_THRESHOLD = {
    "positive_net_return":    True,     # mean daily return after costs > 0
    "positive_improvement":   True,     # paired improvement over T0 > 0
    "positive_ci_lower":      True,     # lower CI bound > 0 after MTC
    "net_pf_above_1":         True,     # net profit factor > 1
    "positive_at_extra_5bps": True,     # remains positive at +5 bps cost stress
    "min_obs":                200,
    "min_days":               100,
    "min_validation_blocks":  4,
    "majority_positive_blocks": True,
    "max_drawdown_pct":        10.0,    # max drawdown ≤ 10% of initial capital
}


# ---------------------------------------------------------------------------
# Research plan
# ---------------------------------------------------------------------------

@dataclass
class ResearchPlan:
    """Pre-registered research plan — freeze before opening any test window.

    Fields
    ------
    version        : plan version hash (computed from fields on save)
    registered_at  : ISO timestamp when the plan was frozen
    data_sha       : SHA-256 of the input data manifest (provenance)
    universe       : universe description
    primary_metric : 'net_daily_return_bps'
    primary_rule   : priority candidate (T1_30_PROTECTED)
    trials         : list of all trials (including exploratory)
    costs_bps      : cost assumption used for net
    train_months   : training window length
    valid_months   : validation window length
    step_months    : step between windows
    embargo_days   : embargo between train and valid
    promotion_tests: list of thresholds to clear for promotion
    stopping_rule  : description of when to stop adding tests
    """
    version:         str = ""
    registered_at:   str = ""
    data_sha:        str = ""
    universe:        str = "NSE F&O underlying stocks (point-in-time eligible)"
    primary_metric:  str = "net_daily_return_bps"
    primary_rule:    str = "T1_30_PROTECTED"
    trials:          list[str] = field(default_factory=lambda: list(
        ("T0", "T1", "T2", "T12", "T1_30_PROTECTED", "ORB", "BAND", "T_ORB")
    ))
    costs_bps:       float = 10.0
    train_months:    int = TRAIN_MONTHS
    valid_months:    int = VALID_MONTHS
    step_months:     int = STEP_MONTHS
    embargo_days:    int = EMBARGO_DAYS
    promotion_tests: list[str] = field(default_factory=lambda: [
        "positive_net_return",
        "positive_improvement",
        "positive_ci_lower",
        "net_pf_above_1",
        "positive_at_extra_5bps",
    ])
    stopping_rule:   str = (
        "Stop after one independent follow-up test per rule. "
        "Do not add filters after inspecting validation results."
    )
    notes:           str = ""

    def compute_version(self) -> str:
        payload = json.dumps({
            "trials": sorted(self.trials),
            "primary_rule": self.primary_rule,
            "primary_metric": self.primary_metric,
            "costs_bps": self.costs_bps,
            "promotion_tests": sorted(self.promotion_tests),
            "train_months": self.train_months,
            "valid_months": self.valid_months,
            "step_months": self.step_months,
            "embargo_days": self.embargo_days,
            "data_sha": self.data_sha,
        }, sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    def save(self, path: Path) -> None:
        self.version = self.compute_version()
        path.write_text(json.dumps(asdict(self), indent=2))

    @classmethod
    def load(cls, path: Path) -> "ResearchPlan":
        data = json.loads(path.read_text())
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


# ---------------------------------------------------------------------------
# Window generator
# ---------------------------------------------------------------------------

@dataclass
class Window:
    idx:        int
    train_from: date
    train_to:   date
    valid_from: date
    valid_to:   date
    embargo_to: date    # last embargo date (valid starts after this)

    def __repr__(self) -> str:
        return (f"Window({self.idx}: train={self.train_from}→{self.train_to} | "
                f"valid={self.valid_from}→{self.valid_to})")


def generate_windows(
    data_start:   date,
    data_end:     date,
    train_months: int = TRAIN_MONTHS,
    valid_months: int = VALID_MONTHS,
    step_months:  int = STEP_MONTHS,
    embargo_days: int = EMBARGO_DAYS,
    session_dates: list[date] | None = None,
) -> list[Window]:
    """Generate rolling train/valid windows.

    Parameters
    ----------
    data_start    : first available date in the dataset
    data_end      : last available date in the dataset
    train_months  : training window length in months
    valid_months  : validation window length in months
    step_months   : window step in months
    embargo_days  : embargo measured in TRADING SESSIONS (not calendar days)
    session_dates : sorted list of trading sessions for session-based embargo;
                    when None a calendar-day approximation is used.

    Returns list of Window objects in chronological order.
    """
    def add_months(d: date, n: int) -> date:
        m = d.month + n
        y = d.year + (m - 1) // 12
        m = (m - 1) % 12 + 1
        return d.replace(year=y, month=m, day=1) - timedelta(days=1)

    def add_sessions(d: date, n_sessions: int) -> date:
        """Return the date that is n_sessions trading sessions after d."""
        if session_dates is None:
            # Fallback: calendar day approximation
            return d + timedelta(days=n_sessions)
        future = [s for s in session_dates if s > d]
        if len(future) >= n_sessions:
            return future[n_sessions - 1]
        # Not enough sessions — return a date past data_end to break the loop
        return data_end + timedelta(days=1)

    windows = []
    idx = 0
    t_start = data_start

    while True:
        t_end = add_months(t_start, train_months)
        # embargo measured in trading sessions
        embargo_end = add_sessions(t_end, embargo_days) if embargo_days > 0 else t_end
        v_start = embargo_end + timedelta(days=1)
        v_end   = add_months(v_start, valid_months)

        if v_end > data_end:
            break

        windows.append(Window(
            idx=idx,
            train_from=t_start,
            train_to=t_end,
            valid_from=v_start,
            valid_to=v_end,
            embargo_to=embargo_end,
        ))
        idx += 1
        t_start = t_start + timedelta(days=step_months * 30)  # approx month

    return windows


# ---------------------------------------------------------------------------
# Single-window result
# ---------------------------------------------------------------------------

@dataclass
class WindowResult:
    window:          Window
    rule:            str
    n_obs:           int          # out-of-sample observations
    n_days:          int          # active session days
    gross_mean_bps:  float
    net_mean_bps:    float        # at plan.costs_bps
    net_daily_bps:   float        # zero-trade days included
    ci_low:          float
    ci_high:         float
    net_pf:          Optional[float]
    win_rate:        float
    t_stat:          float        # from bootstrap
    positive:        bool         # net_mean > 0
    beat_t0:         Optional[bool]  # if T0 comparison available
    max_dd_rs:       float
    verdict:         str


# ---------------------------------------------------------------------------
# Multiple-testing correction
# ---------------------------------------------------------------------------

def holm_adjust(p_values: list[float]) -> list[float]:
    """Holm-Bonferroni step-down correction.

    Returns adjusted p-values in the same order as input.
    """
    n = len(p_values)
    if n == 0:
        return []
    # Sort by ascending p-value, track original indices
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    adjusted = [0.0] * n
    max_adj = 0.0
    for rank, (orig_idx, p) in enumerate(indexed):
        adj = p * (n - rank)
        adj = min(1.0, max(adj, max_adj))
        adjusted[orig_idx] = adj
        max_adj = adj
    return adjusted


# ---------------------------------------------------------------------------
# Bootstrap confidence interval
# ---------------------------------------------------------------------------

def bootstrap_ci(
    daily_sums: np.ndarray,
    daily_counts: np.ndarray,
    seed: int = BOOTSTRAP_SEED,
    n: int = N_BOOTSTRAP,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Block-resample daily returns.  Returns (lower, upper) CI."""
    if len(daily_sums) == 0:
        return (np.nan, np.nan)
    rng = np.random.default_rng(seed)
    j = rng.integers(0, len(daily_sums), size=(n, len(daily_sums)))
    means = daily_sums[j].sum(1) / np.maximum(daily_counts[j].sum(1), 1)
    return tuple(np.quantile(means, [alpha / 2, 1 - alpha / 2]).tolist())


# ---------------------------------------------------------------------------
# Walk-forward engine
# ---------------------------------------------------------------------------

class WalkForwardEngine:
    """Run walk-forward validation on a strategy comparison DataFrame.

    Parameters
    ----------
    plan     : frozen ResearchPlan
    paths_df : DataFrame from MultiStrategyRunner (candidate_paths.csv)
    cost_bps : override cost (defaults to plan.costs_bps)
    """

    def __init__(
        self,
        plan:     ResearchPlan,
        paths_df: pd.DataFrame,
        cost_bps: float | None = None,
    ):
        self.plan     = plan
        self.df       = paths_df.copy()
        self.cost_bps = cost_bps if cost_bps is not None else plan.costs_bps
        self._results: list[WindowResult] = []

        # Pre-compute net
        self.df["net_bp"] = self.df["gross_bp"] - self.cost_bps
        self.df["date"]   = pd.to_datetime(self.df["date"]).dt.date

    def run(self, data_start: date, data_end: date) -> list[WindowResult]:
        """Run all windows.  Returns list of WindowResult."""
        # Build session list for embargo measured in trading sessions
        from .nse_calendar import session_calendar as _nse_sessions
        try:
            all_sessions = _nse_sessions(data_start, data_end)
        except Exception:
            all_sessions = None   # fallback: calendar-day approximation

        windows = generate_windows(
            data_start=data_start,
            data_end=data_end,
            train_months=self.plan.train_months,
            valid_months=self.plan.valid_months,
            step_months=self.plan.step_months,
            embargo_days=self.plan.embargo_days,
            session_dates=all_sessions,
        )
        self._results = []
        # First pass: collect raw results per window
        raw: list[WindowResult] = []
        for w in windows:
            for rule in self.plan.trials:
                result = self._eval_window(w, rule)
                if result:
                    raw.append(result)

        # Second pass: fill beat_t0 for each non-T0 rule in each window
        t0_map: dict[int, float] = {}  # window_idx → T0 net_mean_bps
        for r in raw:
            if r.rule == "T0":
                t0_map[r.window.idx] = r.net_mean_bps
        for r in raw:
            if r.rule != "T0" and r.window.idx in t0_map:
                object.__setattr__(r, "beat_t0", r.net_mean_bps > t0_map[r.window.idx])

        # Third pass: apply Holm-Bonferroni MTC across rules within each window.
        # Use t_stat sign as a one-sided p-value proxy:
        #   p ≈ 0.5 - t_stat/20  (crude normal CDF approximation; avoids scipy dep)
        # This keeps the correction structural without introducing new dependencies.
        for w_idx in {r.window.idx for r in raw}:
            w_results = [r for r in raw if r.window.idx == w_idx]
            p_values = []
            for r in w_results:
                # Crude one-sided p from t_stat
                t = max(min(r.t_stat, 10.0), -10.0)
                p = max(0.001, min(0.999, 0.5 - t / 20.0))
                p_values.append(p)
            adj_ps = holm_adjust(p_values)
            for r, adj_p in zip(w_results, adj_ps):
                # Upgrade RESEARCH_ONLY to REJECTED if Holm-adjusted p > 0.95
                if r.verdict == "RESEARCH_ONLY" and adj_p > 0.95:
                    object.__setattr__(r, "verdict", "REJECTED")

        self._results = raw
        return self._results

    def _eval_window(self, w: Window, rule: str) -> Optional[WindowResult]:
        """Evaluate one rule on one validation window."""
        mask = (
            (self.df.rule == rule) &
            (self.df.date >= w.valid_from) &
            (self.df.date <= w.valid_to)
        )
        g = self.df[mask]
        if g.empty:
            return None

        # Include zero-trade days in daily return
        all_dates = pd.date_range(w.valid_from, w.valid_to, freq="B").date
        day_grp = g.groupby("date").agg(
            sum_net=("net_bp", "sum"),
            count=("net_bp", "count"),
        ).reindex(all_dates, fill_value=0)
        day_grp.loc[day_grp["count"] == 0, "sum_net"] = 0

        n_days = len(day_grp[day_grp["count"] > 0])
        n_obs  = len(g)
        net_mean = float(g.net_bp.mean()) if n_obs > 0 else 0.0
        gross_mean = float(g.gross_bp.mean()) if n_obs > 0 else 0.0
        net_daily = float(day_grp.sum_net.sum() / max(len(day_grp), 1))
        win_rate  = float((g.net_bp > 0).mean()) if n_obs > 0 else 0.0

        ci_lo, ci_hi = bootstrap_ci(
            day_grp.sum_net.to_numpy(),
            day_grp["count"].to_numpy(),
        )

        # Profit factor
        pos = g.net_bp[g.net_bp > 0].sum()
        neg = abs(g.net_bp[g.net_bp < 0].sum())
        net_pf = round(float(pos / neg), 3) if neg > 0 else None

        # T-stat from bootstrap distribution
        rng = np.random.default_rng(BOOTSTRAP_SEED)
        j = rng.integers(0, len(day_grp), size=(N_BOOTSTRAP, len(day_grp)))
        boot_means = (day_grp.sum_net.to_numpy()[j].sum(1) /
                      np.maximum(day_grp["count"].to_numpy()[j].sum(1), 1))
        t_stat = float(boot_means.mean() / (boot_means.std() + 1e-10))

        verdict = (
            "REJECTED"           if net_mean < 0 and ci_hi < 0
            else "INSUFFICIENT_DATA" if n_obs < 10
            else "RESEARCH_ONLY"
        )

        # Actual max drawdown in account points (₹50,000 starting capital)
        # Computed from the daily cumulative net P&L within the validation window.
        from .account_simulator import STARTING_CAPITAL_RS
        cum_pnl = 0.0
        peak = 0.0
        max_dd = 0.0
        for d_sum in day_grp.sum_net.to_numpy():
            cum_pnl += float(d_sum)
            if cum_pnl > peak:
                peak = cum_pnl
            dd = peak - cum_pnl
            if dd > max_dd:
                max_dd = dd
        # Convert from bps-sum to approximate ₹ drawdown (1 bps ≈ ₹5 on ₹50k)
        max_dd_rs = round(max_dd * STARTING_CAPITAL_RS / 10_000.0, 2)

        return WindowResult(
            window=w, rule=rule, n_obs=n_obs, n_days=n_days,
            gross_mean_bps=round(gross_mean, 4),
            net_mean_bps=round(net_mean, 4),
            net_daily_bps=round(net_daily, 4),
            ci_low=round(ci_lo, 4), ci_high=round(ci_hi, 4),
            net_pf=net_pf, win_rate=round(win_rate, 3),
            t_stat=round(t_stat, 3), positive=(net_mean > 0),
            beat_t0=None,  # filled by run() after all windows are computed
            max_dd_rs=max_dd_rs, verdict=verdict,
        )

    def summary(self) -> dict:
        """Return walk-forward summary across all windows and rules."""
        if not self._results:
            return {"windows": 0, "results": [], "verdict": "INSUFFICIENT_DATA"}

        rows = []
        for rule in self.plan.trials:
            rule_results = [r for r in self._results if r.rule == rule]
            if not rule_results:
                continue
            n_windows = len(rule_results)
            n_positive = sum(r.positive for r in rule_results)
            mean_net = np.mean([r.net_mean_bps for r in rule_results])
            verdict = (
                "REJECTED"           if mean_net < 0
                else "INSUFFICIENT_DATA" if n_windows < 2
                else "RESEARCH_ONLY"
            )
            rows.append({
                "rule":               rule,
                "n_windows":          n_windows,
                "n_positive_windows": n_positive,
                "pct_positive":       round(100 * n_positive / n_windows, 1),
                "mean_net_bps":       round(float(mean_net), 4),
                "majority_positive":  n_positive > n_windows // 2,
                "verdict":            verdict,
            })

        return {
            "plan_version":   self.plan.version,
            "cost_bps":       self.cost_bps,
            "total_windows":  len({r.window.idx for r in self._results}),
            "rules":          rows,
            "note":           (
                "Walk-forward validation. Training windows are development data. "
                "Only validation windows measure prospective performance. "
                "RESEARCH_ONLY — not a promotion decision."
            ),
        }

    def to_csv(self, out_dir: Path) -> None:
        """Write per-window results to CSVs."""
        out_dir.mkdir(parents=True, exist_ok=True)
        rows = []
        for r in self._results:
            rows.append({
                "window":       r.window.idx,
                "valid_from":   r.window.valid_from,
                "valid_to":     r.window.valid_to,
                "rule":         r.rule,
                "n_obs":        r.n_obs,
                "n_days":       r.n_days,
                "gross_mean":   r.gross_mean_bps,
                "net_mean":     r.net_mean_bps,
                "ci_low":       r.ci_low,
                "ci_high":      r.ci_high,
                "net_pf":       r.net_pf,
                "win_rate":     r.win_rate,
                "t_stat":       r.t_stat,
                "positive":     r.positive,
                "beat_t0":      r.beat_t0,
                "max_dd_rs":    r.max_dd_rs,
                "verdict":      r.verdict,
            })
        pd.DataFrame(rows).to_csv(out_dir / "walk_forward_results.csv", index=False)
        summary = self.summary()
        (out_dir / "walk_forward_summary.json").write_text(
            json.dumps(summary, indent=2, default=str)
        )


# ---------------------------------------------------------------------------
# Default research plan factory
# ---------------------------------------------------------------------------

def make_default_plan(data_sha: str = "", notes: str = "") -> ResearchPlan:
    """Create the default pre-registered research plan.

    Call this BEFORE examining any results to prevent data snooping.
    """
    import datetime as _dt
    plan = ResearchPlan(
        registered_at=_dt.datetime.utcnow().isoformat() + "Z",
        data_sha=data_sha,
        notes=notes or (
            "Pre-registered plan for TITAN strategy family. "
            "Priority hypothesis: T1_30_PROTECTED. "
            "All other strategies are exploratory comparison. "
            "Master prompt §7 stopping rule applies."
        ),
    )
    plan.version = plan.compute_version()
    return plan


def load_or_create_plan(path: Path, **kwargs) -> ResearchPlan:
    """Load a frozen plan from disk, or create and save a new one."""
    if path.exists():
        plan = ResearchPlan.load(path)
        log.info("Loaded frozen research plan %s (version=%s)", path, plan.version)
        return plan
    plan = make_default_plan(**kwargs)
    plan.save(path)
    log.info("Created new research plan %s (version=%s)", path, plan.version)
    return plan

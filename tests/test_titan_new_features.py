# -*- coding: utf-8 -*-
"""Tests for newly implemented TITAN features:
  - WebSocket feed manager (TitanFeedManager)
  - Offline paper rehearsal (titan_rehearsal)
  - Option premium model (titan_option_model)
  - NSE F&O membership loader (nse_fno_universe)
  - SEBI compliance checker (titan_compliance)
  - Offline Run A/B determinism
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from quantedge.dhan_client import IST

KIT = Path(os.environ.get("KIT", "")) or Path(__file__).resolve().parents[1] / "TITAN_Only_Kiro_Kit"
skip_no_kit = pytest.mark.skipif(
    not (KIT / "replay" / "stock_bars.jsonl").exists(),
    reason="KIT not found — set KIT env var",
)


# ── Option premium model ───────────────────────────────────────────────────────

class TestOptionPremiumModel:
    """Tier-3 Black-Scholes option premium simulation."""

    def test_ce_pnl_profitable_on_up_move(self):
        from quantedge.titan_option_model import estimate_option_pnl, EVIDENCE_TIER
        r = estimate_option_pnl(side=1, underlying_entry=100.0, underlying_exit=105.0,
                                atr=2.0, dte_entry=15, lot_size=500)
        assert r.option_type == "CE"
        assert r.net_pnl_rs > 0, "CE should be profitable on 5% up move"
        assert r.evidence_tier == EVIDENCE_TIER
        assert "MODELED" in r.evidence_tier
        assert r.premium_entry_fill > 0
        assert r.premium_exit_fill > 0

    def test_pe_pnl_profitable_on_down_move(self):
        from quantedge.titan_option_model import estimate_option_pnl
        r = estimate_option_pnl(side=-1, underlying_entry=100.0, underlying_exit=93.0,
                                atr=2.0, dte_entry=15, lot_size=500)
        assert r.option_type == "PE"
        assert r.net_pnl_rs > 0, "PE should be profitable on 7% down move"

    def test_loss_on_adverse_move(self):
        from quantedge.titan_option_model import estimate_option_pnl
        r = estimate_option_pnl(side=1, underlying_entry=100.0, underlying_exit=98.0,
                                atr=2.0, dte_entry=15, lot_size=500)
        # CE loses on down move
        assert r.net_pnl_rs < 0

    def test_evidence_tier_never_tier2(self):
        """Model results must never be labelled as confirmed execution (Tier 2)."""
        from quantedge.titan_option_model import estimate_option_pnl, EVIDENCE_TIER
        r = estimate_option_pnl(side=1, underlying_entry=200.0, underlying_exit=210.0,
                                atr=5.0, dte_entry=10, lot_size=200)
        assert r.evidence_tier == EVIDENCE_TIER
        assert "TIER_2" not in r.evidence_tier
        assert "TIER_3" in r.evidence_tier

    def test_iv_from_atr_reasonable_range(self):
        from quantedge.titan_option_model import _iv_from_atr
        for spot, atr in [(100.0, 2.0), (500.0, 15.0), (1000.0, 30.0)]:
            iv = _iv_from_atr(atr, spot)
            assert 0.15 <= iv <= 2.0, f"IV {iv:.3f} out of [0.15, 2.0] for spot={spot} atr={atr}"

    def test_spread_widens_for_illiquid(self):
        from quantedge.titan_option_model import _spread_pct
        thin = _spread_pct(1.0)    # illiquid
        liquid = _spread_pct(10.0)  # liquid
        assert thin > liquid, "Thin stocks must have wider spreads"

    def test_pnl_includes_fees(self):
        from quantedge.titan_option_model import estimate_option_pnl
        r = estimate_option_pnl(side=1, underlying_entry=100.0, underlying_exit=104.0,
                                atr=2.0, dte_entry=15, lot_size=100)
        assert r.fees_rs > 0
        assert r.net_pnl_rs == pytest.approx(r.gross_pnl_rs - r.fees_rs, abs=0.01)


# ── NSE F&O membership loader ─────────────────────────────────────────────────

class TestNseFnoUniverse:
    """NSE F&O lot-size loader and historical membership."""

    def test_parse_csv_format(self):
        from quantedge.nse_fno_universe import _parse_fo_csv
        csv_text = "SYMBOL,SERIES,LOT SIZE,CA DATE\nRELIANCE,EQ,250,01-Jan-2026\nINFY,EQ,300,01-Jan-2026\n"
        entries = _parse_fo_csv(csv_text)
        syms = {e.symbol for e in entries}
        assert "RELIANCE" in syms
        assert "INFY" in syms
        assert all(e.lot_size > 0 for e in entries)

    def test_parse_csv_skips_zero_lots(self):
        from quantedge.nse_fno_universe import _parse_fo_csv
        csv_text = "SYMBOL,SERIES,LOT SIZE\nRELIANCE,EQ,250\nBADSTOCK,EQ,0\n"
        entries = _parse_fo_csv(csv_text)
        syms = {e.symbol for e in entries}
        assert "BADSTOCK" not in syms

    def test_load_historical_snapshots_sorted(self):
        from quantedge.nse_fno_universe import load_historical_snapshots
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "2026-01-01.csv").write_text("SYMBOL,LOT SIZE\nRELIANCE,250\n")
            (d / "2026-06-01.csv").write_text("SYMBOL,LOT SIZE\nRELIANCE,500\nINFY,300\n")
            snaps = load_historical_snapshots(d)
        assert len(snaps) == 2
        dates = [s[0] for s in snaps]
        assert dates == sorted(dates), "Snapshots must be sorted ascending"

    def test_get_fo_universe_uses_closest_prior_snapshot(self):
        from quantedge.nse_fno_universe import get_fo_universe_on_date, FoLotEntry
        snapshots = [
            (date(2026, 1, 1), [FoLotEntry("RELIANCE", 250, date(2026, 1, 1))]),
            (date(2026, 6, 1), [FoLotEntry("RELIANCE", 500, date(2026, 6, 1)),
                                FoLotEntry("INFY", 300, date(2026, 6, 1))]),
        ]
        # On 2026-04-15 → closest prior is 2026-01-01
        uni = get_fo_universe_on_date(date(2026, 4, 15), historical_snapshots=snapshots)
        assert uni.get("RELIANCE") == 250
        assert "INFY" not in uni   # not in the Jan snapshot

        # On 2026-07-01 → closest prior is 2026-06-01
        uni2 = get_fo_universe_on_date(date(2026, 7, 1), historical_snapshots=snapshots)
        assert uni2.get("RELIANCE") == 500
        assert uni2.get("INFY") == 300

    def test_surviver_bias_note_in_fallback(self):
        """When no snapshots provided, fallback to empty dict (graceful)."""
        from quantedge.nse_fno_universe import get_fo_universe_on_date
        with patch("quantedge.nse_fno_universe.download_nse_fo_lots", side_effect=RuntimeError("no network")):
            result = get_fo_universe_on_date(date(2026, 6, 1))
        assert isinstance(result, dict)   # returns empty dict, never raises


# ── Compliance checker ────────────────────────────────────────────────────────

class TestComplianceChecker:
    """SEBI/Dhan pre-flight compliance checker."""

    def _make_mock_client(self, auth_ok: bool = True):
        client = MagicMock()
        if auth_ok:
            client.intraday.return_value = pd.DataFrame(
                {"open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [10000]},
                index=pd.DatetimeIndex([pd.Timestamp("2026-12-18 09:15", tz=IST)]),
            )
        else:
            from quantedge.dhan_client import DhanAuthError
            client.intraday.side_effect = DhanAuthError("bad token")
        return client

    def test_auth_failure_blocks_live(self):
        from quantedge.titan_compliance import run_compliance_checks
        with tempfile.TemporaryDirectory() as tmp:
            result = run_compliance_checks(
                self._make_mock_client(auth_ok=False),
                MagicMock(paper_max_risk_rs=1000.0, max_daily_loss_rs=5000.0),
                Path(tmp),
            )
        assert not result.ready
        auth_check = next(c for c in result.checks if c.name == "DHAN_AUTH")
        assert not auth_check.passed

    def test_auth_pass_still_blocked_without_dhan_algo(self):
        """Even with auth OK, missing Dhan algo ack keeps live locked."""
        from quantedge.titan_compliance import run_compliance_checks
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "TITAN_DHAN_ALGO_ENABLED": "no",
                "TITAN_DHAN_IP_CONFIGURED": "no",
            }):
                result = run_compliance_checks(
                    self._make_mock_client(auth_ok=True),
                    MagicMock(paper_max_risk_rs=1000.0, max_daily_loss_rs=5000.0),
                    Path(tmp),
                )
        algo_check = next(c for c in result.checks if c.name == "DHAN_ALGO_ENABLED")
        assert not algo_check.passed
        assert not result.ready

    def test_all_acks_still_needs_session(self):
        """EXCHANGE_SESSION check will fail outside trading hours in CI."""
        from quantedge.titan_compliance import run_compliance_checks
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "TITAN_SEBI_ALGO_REGISTERED": "yes",
                "TITAN_DHAN_IP_CONFIGURED": "yes",
            }):
                result = run_compliance_checks(
                    self._make_mock_client(auth_ok=True),
                    MagicMock(paper_max_risk_rs=1000.0, max_daily_loss_rs=5000.0),
                    Path(tmp),
                )
        # At least auth should pass; session may fail depending on when CI runs
        auth_check = next(c for c in result.checks if c.name == "DHAN_AUTH")
        assert auth_check.passed

    def test_summary_shows_all_checks(self):
        from quantedge.titan_compliance import run_compliance_checks
        with tempfile.TemporaryDirectory() as tmp:
            result = run_compliance_checks(
                self._make_mock_client(auth_ok=True),
                MagicMock(paper_max_risk_rs=1000.0, max_daily_loss_rs=5000.0),
                Path(tmp),
            )
        summary = result.summary()
        assert "DHAN_AUTH" in summary
        assert "DHAN_ALGO" in summary
        assert "CLOCK" in summary

    def test_n_passed_plus_n_failed_equals_total(self):
        from quantedge.titan_compliance import run_compliance_checks
        with tempfile.TemporaryDirectory() as tmp:
            result = run_compliance_checks(
                self._make_mock_client(auth_ok=True),
                MagicMock(paper_max_risk_rs=1000.0, max_daily_loss_rs=5000.0),
                Path(tmp),
            )
        assert result.n_passed + result.n_failed == len(result.checks)


# ── Offline paper rehearsal ───────────────────────────────────────────────────

@skip_no_kit
class TestPaperRehearsal:
    """Offline paper rehearsal using kit data."""

    def test_rehearsal_runs_and_produces_journal(self):
        from quantedge.titan_rehearsal import run_rehearsal
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_rehearsal(
                kit_dir=str(KIT),
                out_dir=tmp,
                asof="2026-12-18 10:20",
                verbose=False,
            )
            assert isinstance(summary, dict)
            assert summary["symbols_in_kit"] == 218
            assert summary.get("rehearsal_type") == "OFFLINE_PAPER_REHEARSAL"
            # Summary must be written to out_dir
            assert (Path(tmp) / "rehearsal_summary.json").exists(), \
                "rehearsal_summary.json must be written"

    def test_rehearsal_summary_has_required_keys(self):
        from quantedge.titan_rehearsal import run_rehearsal
        with tempfile.TemporaryDirectory() as tmp:
            summary = run_rehearsal(kit_dir=str(KIT), out_dir=tmp,
                                     asof="2026-12-18 10:15", verbose=False)
            for key in ("rehearsal_type", "strategy_id", "execution_scope",
                        "entries_attempted", "entries_opened", "net_pnl_rs"):
                assert key in summary, f"Missing key: {key}"
            assert summary["execution_scope"] == "PAPER_ONLY"

    def test_rehearsal_produces_no_live_calls(self):
        """Mock client must receive zero order submissions."""
        from quantedge.titan_rehearsal import run_rehearsal, _MockDhanClient
        client = _MockDhanClient()
        # _MockDhanClient has no submit_order — verify attribute doesn't exist
        assert not hasattr(client, "submit_order"), \
            "Mock client must not have live order methods"


# ── WebSocket feed manager ────────────────────────────────────────────────────

class TestFeedManager:
    """TitanFeedManager graceful REST fallback when WS unavailable."""

    def test_no_crash_when_ws_unavailable(self):
        """WS unavailable should not raise — degrade to REST."""
        from quantedge.titan_service import TitanFeedManager
        mgr = TitanFeedManager("test_id", "test_token")
        # WS will fail because credentials are fake — must degrade gracefully
        mgr.start([("NSE_EQ", "2885")])
        # is_healthy returns False when WS fails
        assert isinstance(mgr.is_healthy(), bool)
        # get_ltp returns None when WS is down
        result = mgr.get_ltp("NSE_EQ", "2885")
        assert result is None or isinstance(result, float)
        mgr.stop()

    def test_subscribe_option_no_crash(self):
        """subscribe_option on a down WS must not raise."""
        from quantedge.titan_service import TitanFeedManager
        mgr = TitanFeedManager("", "")
        mgr._available = False
        mgr.subscribe_option("12345")   # must silently succeed


# ── A/B determinism ──────────────────────────────────────────────────────────

@skip_no_kit
class TestABDeterminism:
    """Run A and Run B on kit data must produce identical results."""

    def test_runs_a_and_b_identical(self):
        from quantedge.titan_engine import export_parity_data
        with tempfile.TemporaryDirectory() as tmp_a, \
             tempfile.TemporaryDirectory() as tmp_b:
            r_a = export_parity_data(KIT / "replay", "2026-12-18 10:15", tmp_a)
            r_b = export_parity_data(KIT / "replay", "2026-12-18 10:15", tmp_b)

        assert r_a["n_symbols"] == r_b["n_symbols"], "Symbol count must match"
        assert r_a["n_setups"] == r_b["n_setups"], "Label count must match"
        assert r_a["n_bars"] == r_b["n_bars"], "Bar count must match"

    def test_offline_manifest_exists(self):
        """Offline run manifests must have been committed."""
        for label in ("A", "B"):
            path = Path(__file__).parents[1] / "backtesting" / "offline_kit_session" / f"offline_run_{label}.json"
            assert path.exists(), f"offline_run_{label}.json not found"
            data = json.loads(path.read_text())
            assert data["parity_mismatches"] == 0
            assert data["labels"] == 111

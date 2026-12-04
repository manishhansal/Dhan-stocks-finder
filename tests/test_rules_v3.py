"""Tests for the changes made after the 2 Dec 2026 journal review and the 38-session backtest."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.option_plan import pick_option
from quantedge.optionchain import chain_view
from quantedge.scanner import scan
from quantedge.signals import analyze
from quantedge.tracker import load_picks, report, simulate
from quantedge.universe import FnoStock

from test_quantedge import OPT_CHAIN, STOCK, make_df, now_for, opt_candles


class OptionQualityTests(unittest.TestCase):
    cfg = Config()

    def test_buyer_trap_skips_option_below_vwap(self):
        """Core Value Research: spot breakout + option below VWAP = buyer trap, skip that strike."""
        # average_price (session VWAP) = 20, ltp = 15 → 25% below VWAP → buyer trap
        trap_chain = {"last_price": 1000.0, "oc": {
            "1000.000000": {"ce": {"last_price": 15, "top_bid_price": 14.9, "top_ask_price": 15.1,
                                  "average_price": 20, "oi": 50_000, "previous_oi": 55_000, "volume": 5000,
                                  "implied_volatility": 25, "security_id": 777,
                                  "greeks": {"delta": 0.52, "gamma": 0.02, "theta": -1.5, "vega": 0.5}}}}}
        self.assertIsNone(pick_option(trap_chain, "LONG", 6.0, 500, "2025-12-30", self.cfg))
        # With VWAP check disabled: should find the strike
        no_trap_cfg = Config(opt_vwap_trap_thr=0.0)
        self.assertIsNotNone(pick_option(trap_chain, "LONG", 6.0, 500, "2025-12-30", no_trap_cfg))

    def test_oi_state_short_covering_vs_new_short(self):
        """OI SHORT_COVERING (option OI falling) is preferred over NEW_SHORT_ENTRY (OI rising)."""
        def leg_with_oi(oi, prev_oi, ltp=18.1):
            return {"last_price": ltp, "top_bid_price": ltp - 0.2, "top_ask_price": ltp, "oi": oi,
                    "previous_oi": prev_oi, "average_price": 0, "volume": 5000, "implied_volatility": 25,
                    "security_id": 777, "greeks": {"delta": 0.52, "gamma": 0.02, "theta": -1.5}}
        # covering: OI fell (previous 60k → current 50k)
        chain_cov = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": leg_with_oi(50_000, 60_000)}}}
        o_cov = pick_option(chain_cov, "LONG", 6.0, 500, "2025-12-30", self.cfg)
        self.assertEqual(o_cov["oi_opt_state"], "SHORT_COVERING")
        self.assertLess(o_cov["oi_session_chg_pct"], 0)
        self.assertIn("covering", o_cov["quality_note"].lower())
        # new short entry: OI rose
        chain_new = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": leg_with_oi(60_000, 50_000)}}}
        o_new = pick_option(chain_new, "LONG", 6.0, 500, "2025-12-30", self.cfg)
        self.assertEqual(o_new["oi_opt_state"], "NEW_SHORT_ENTRY")
        self.assertGreater(o_new["oi_session_chg_pct"], 0)

    def test_above_vwap_preferred_in_ranking(self):
        """Option with greeks data picks the right strike."""
        def leg_with_vwap(delta, ltp, avg_px, prev_oi=45_000):
            return {"last_price": ltp, "top_bid_price": ltp - 0.2, "top_ask_price": ltp,
                    "oi": 50_000, "previous_oi": prev_oi, "average_price": avg_px, "volume": 5000,
                    "implied_volatility": 25, "security_id": 888,
                    "greeks": {"delta": delta, "gamma": 0.02, "theta": -1.5}}
        # 1000: delta 0.52 (rank ~0.03) wins over 980: delta 0.65 (rank ~0.10)
        chain = {"last_price": 1000.0, "oc": {
            "980.000000": {"ce": leg_with_vwap(0.65, 30, 25, 45_000)},
            "1000.000000": {"ce": leg_with_vwap(0.52, 18, 15, 45_000)},
        }}
        o = pick_option(chain, "LONG", 6.0, 500, "2025-12-30", self.cfg)
        self.assertEqual(o["strike"], 1000.0)
        self.assertTrue(o["above_vwap"])  # 18.1 > 15
    def test_wall_oi_rising_penalises_adj(self):
        """Chain view: OI building at the call wall = institutional selling = negative adj adjustment."""
        chain = {"last_price": 1000.0, "oc": {
            "950.000000": {"ce": {"oi": 100, "previous_oi": 100}, "pe": {"oi": 500, "previous_oi": 500}},
            "1000.000000": {"ce": {"oi": 200, "previous_oi": 200}, "pe": {"oi": 300, "previous_oi": 300}},
            "1050.000000": {"ce": {"oi": 900, "previous_oi": 800}, "pe": {"oi": 100, "previous_oi": 100}},
        }}
        # 1050 is the call wall (highest CE OI) and OI rose 900 > 800 * 1.05 = 840 → wall_oi_rising
        cv = chain_view(chain, "LONG", 5.0, Config())
        self.assertTrue(cv["wall_oi_rising"])
        # adj should be more negative than without the wall guard
        cfg_no_guard = Config(opt_wall_oi_guard=False)
        cv_no = chain_view(chain, "LONG", 5.0, cfg_no_guard)
        self.assertFalse(cv_no["wall_oi_rising"])
        self.assertGreater(cv_no["adj"], cv["adj"])   # penalised

    def test_pcr_regime_classification(self):
        """chain_view correctly classifies PCR as BULLISH/NEUTRAL/BEARISH."""
        def chain_pcr(ce_oi, pe_oi):
            return {"last_price": 1000.0, "oc": {"1000.000000": {
                "ce": {"oi": ce_oi, "previous_oi": ce_oi},
                "pe": {"oi": pe_oi, "previous_oi": pe_oi}}}}
        self.assertEqual(chain_view(chain_pcr(100, 200), "LONG", 5.0, Config())["pcr_regime"], "BULLISH")  # pcr=2.0
        self.assertEqual(chain_view(chain_pcr(200, 100), "LONG", 5.0, Config())["pcr_regime"], "BEARISH")  # pcr=0.5
        self.assertEqual(chain_view(chain_pcr(100, 110), "LONG", 5.0, Config())["pcr_regime"], "NEUTRAL")  # pcr=1.1


class PlanTests(unittest.TestCase):
    def test_wider_stop_and_targets(self):
        cfg = Config()
        df = make_df("up")
        c = analyze(STOCK, df, cfg, now_for(df))
        p = c.plan["LONG"]
        self.assertGreaterEqual(p["risk"], cfg.min_risk_atr * c.atr * cfg.risk_scale - 1e-9)
        self.assertAlmostEqual(p["t1"] - p["entry"], cfg.t1_r * p["risk"])
        self.assertAlmostEqual(p["t2"] - p["entry"], cfg.t2_r * p["risk"])
        self.assertAlmostEqual(p["entry"] - p["stop"], p["risk"])
        old = analyze(STOCK, df, Config(risk_scale=1.0), now_for(df)).plan["LONG"]["risk"]
        self.assertAlmostEqual(p["risk"], 2 * old)

    def test_lots_sized_to_risk_budget(self):
        o = pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", Config(risk_per_trade=5000))
        per_lot = o["max_loss_per_lot"]
        self.assertEqual(o["lots"], int(5000 // per_lot))
        self.assertAlmostEqual(o["risk_rupees"], o["lots"] * per_lot)
        tiny = pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", Config(risk_per_trade=100))
        self.assertEqual(tiny["lots"], 0)
        self.assertIn("above your", tiny["exit_rules"][0])

    def test_option_targets_follow_config(self):
        a = pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", Config(t1_r=1.0, t2_r=2.0, opt_min_rr=0))
        b = pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", Config(opt_min_rr=0))
        self.assertGreater(b["t1"], a["t1"])
        self.assertGreater(b["t2"], a["t2"])
        self.assertEqual(a["stop"], b["stop"])          # stop depends on the risk passed in, not on targets


class TrackerV3Tests(unittest.TestCase):
    def test_fill_through_stop_is_skipped(self):
        opt = {"entry": 100.0, "stop": 90.0, "t1": 115.0, "t2": 130.0}
        r = simulate(opt, opt_candles([(88, 89, 85, 86)]), pd.Timestamp("2025-12-01 11:30", tz=IST), Config())
        self.assertEqual(r["outcome"], "SKIP")

    def test_one_trade_per_stock_side_per_window(self):
        def pick(strike):
            return {"symbol": "IOC", "lot": 1, "option": {"name": f"X {strike} PE", "entry": 1, "lot": 1}}
        with tempfile.TemporaryDirectory() as d:
            for hhmm, k in (("0930", 144), ("0945", 143), ("1015", 142), ("1145", 141)):
                (Path(d) / f"signals_20251201_{hhmm}.json").write_text(json.dumps(
                    {"asof": f"2025-12-01 {hhmm[:2]}:{hhmm[2:]}", "LONG": [], "SHORT": [pick(k)]}))
            picks = load_picks(Path(d), date(2025, 12, 1), Config())   # 2-hour window
        self.assertEqual([p["asof"] for p in picks], ["2025-12-01 09:30", "2025-12-01 11:45"])

    def test_report_records_net_r_after_exit_costs(self):
        class C:
            def intraday(self, *a, **k):
                return opt_candles([(100, 101, 99, 100)] * 3 + [(100, 131, 100, 130)], start="2025-12-01 11:30")
        opt = {"name": "X 100 CE", "entry": 100.0, "stop": 90.0, "t1": 115.0, "t2": 130.0, "lot": 50,
               "security_id": 1, "spread_pct": 2.0}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "signals_20251201_1130.json").write_text(json.dumps(
                {"asof": "2025-12-01 11:30", "LONG": [{"symbol": "ABC", "lot": 50, "option": opt}], "SHORT": []}))
            report(C(), Config(charges_per_lot=60), Path(d), date(2025, 12, 1))
            row = list(pd.read_csv(Path(d) / "journal.csv").itertuples())[0]
        expected_cost = (0.02 * 100 / 2 + 60 / 50) / 10        # half spread at exit + charges, per unit risk
        self.assertAlmostEqual(row.cost_r, round(expected_cost, 2))
        self.assertAlmostEqual(row.net_r, round(row.pnl_r - expected_cost, 2), places=2)
        self.assertEqual(row.pnl_budget, round(row.net_r * Config().risk_per_trade))


class FakeClient:
    def __init__(self):
        self.chain_calls = 0

    def intraday(self, *a, **k):
        return make_df("up")

    def expiry_list(self, *a):
        return ["2025-12-30"]

    def option_chain(self, *a):
        self.chain_calls += 1
        return OPT_CHAIN


class ScanV3Tests(unittest.TestCase):
    def setUp(self):
        self.df = make_df("up")
        self.now = now_for(self.df)

    def test_reselected_stock_keeps_its_plan(self):
        cl, mem = FakeClient(), {}
        cfg = Config(opt_min_rr=0)
        r1 = scan(cl, [STOCK], cfg, self.now, use_chain=True, top_n=3, use_mood=False, memory=mem)
        first = r1["LONG"][0]
        calls = cl.chain_calls
        r2 = scan(cl, [STOCK], cfg, self.now + pd.Timedelta(minutes=5), use_chain=True, top_n=3, use_mood=False, memory=mem)
        again = r2["LONG"][0]
        self.assertIs(again.option, first.option)              # same contract and levels
        self.assertEqual(again.held_since, self.now.strftime("%H:%M"))
        self.assertEqual(cl.chain_calls, calls)                # no new option-chain lookup
        later = self.now + pd.Timedelta(minutes=cfg.opt_time_stop_bars * 5 + 5)
        r3 = scan(cl, [STOCK], cfg, later, use_chain=True, top_n=3, use_mood=False, memory=mem)
        self.assertIsNone(r3["LONG"][0].held_since if r3["LONG"] else None)

    def test_index_only_mode(self):
        r = scan(FakeClient(), [STOCK], Config(stock_signals=False, opt_min_rr=0), self.now, use_chain=True,
                 top_n=3, use_mood=False)
        self.assertEqual(r["LONG"], [])
        self.assertEqual(r["SHORT"], [])


if __name__ == "__main__":
    unittest.main()

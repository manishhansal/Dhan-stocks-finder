import unittest
from datetime import date

import numpy as np
import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST, normalize_timestamps
from quantedge.mood import _label, apply_mood, compute_mood, smoothed_mood
from quantedge.scanner import seconds_until_first_scan
from quantedge.tracker import load_picks, simulate
from quantedge.option_plan import pick_option
from quantedge.optionchain import chain_view, pick_expiry
from quantedge.signals import analyze, select_top
from quantedge.universe import FnoStock

STOCK = FnoStock("TEST", "1", date(2025, 12, 30), 500, "2")


def make_df(kind: str, days: int = 3, bars: int = 24) -> pd.DataFrame:
    """days-1 quiet sessions + today. kind: up | down | chop. 24 bars = 09:15-11:10."""
    rng = np.random.default_rng(7)
    rows, idx = [], []
    px, oi = 1000.0, 1_000_000.0
    d0 = pd.Timestamp("2025-12-01", tz=IST)
    for di in range(days):
        day = d0 + pd.Timedelta(days=di)
        today = di == days - 1
        for b in range(bars):
            ts = day + pd.Timedelta(hours=9, minutes=15 + 5 * b)
            if today and kind == "up":
                drift, vol_m, oi_m = 0.0007, 3.0, 1.002
            elif today and kind == "down":
                drift, vol_m, oi_m = -0.0007, 3.0, 1.002
            elif today and kind == "chop":
                drift, vol_m, oi_m = 0.0, 1.0, 1.0
            else:
                drift, vol_m, oi_m = 0.0, 1.0, 1.0
            noise = rng.normal(0, 0.0007)
            o = px
            c = px * (1 + drift + (noise if kind != "chop" or not today else rng.normal(0, 0.002) * (1 if b % 2 else -1)))
            h, l = max(o, c) * 1.001, min(o, c) * 0.999
            oi *= oi_m * (1 + rng.normal(0, 0.0003))
            rows.append((o, h, l, c, 200_000 * vol_m * (1 + abs(rng.normal(0, 0.1))), oi))
            idx.append(ts)
            px = c
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx), columns=["open", "high", "low", "close", "volume", "oi"])


def now_for(df):
    return df.index[-1] + pd.Timedelta(minutes=5, seconds=10)


class SignalTests(unittest.TestCase):
    cfg = Config()

    def test_long_passes_gates(self):
        df = make_df("up")
        c = analyze(STOCK, df, self.cfg, now_for(df))
        self.assertIsNotNone(c)
        self.assertGreater(c.composite, 55)
        self.assertEqual(c.oi_state, "LONG BUILDUP")
        self.assertTrue(c.passes("LONG"), c.fails_long)
        self.assertFalse(c.passes("SHORT"))
        p = c.plan["LONG"]
        self.assertTrue(p["stop"] < p["entry"] < p["t1"] < p["t2"])

    def test_short_passes_gates(self):
        df = make_df("down")
        c = analyze(STOCK, df, self.cfg, now_for(df))
        self.assertLess(c.composite, -55)
        self.assertEqual(c.oi_state, "SHORT BUILDUP")
        self.assertTrue(c.passes("SHORT"), c.fails_short)
        self.assertTrue(c.plan["SHORT"]["t2"] < c.plan["SHORT"]["t1"] < c.close < c.plan["SHORT"]["stop"])

    def test_chop_is_rejected(self):
        df = make_df("chop")
        c = analyze(STOCK, df, self.cfg, now_for(df))
        self.assertFalse(c.passes("LONG"))
        self.assertFalse(c.passes("SHORT"))

    def test_price_up_oi_down_is_not_buildup(self):
        df = make_df("up")
        today = df.index.date == df.index[-1].date()
        df.loc[today, "oi"] = np.linspace(1.0e6, 0.95e6, int(today.sum()))
        c = analyze(STOCK, df, self.cfg, now_for(df))
        self.assertEqual(c.oi_state, "SHORT COVERING")
        self.assertLess(c.scores["oi"], make_oi_score("up"))

    def test_incomplete_bar_is_ignored_and_stale_rejected(self):
        df = make_df("up")
        c_forming = analyze(STOCK, df, self.cfg, df.index[-1] + pd.Timedelta(minutes=2))
        self.assertEqual(c_forming.bar_time, df.index[-2].strftime("%H:%M"))
        self.assertIsNone(analyze(STOCK, df, self.cfg, df.index[-1] + pd.Timedelta(minutes=40)))

    def test_missing_oi_rejected(self):
        df = make_df("up")
        df["oi"] = np.nan
        self.assertIsNone(analyze(STOCK, df, self.cfg, now_for(df)))

    def test_top_n_cap(self):
        df = make_df("up")
        c = analyze(STOCK, df, self.cfg, now_for(df))
        pool = [c] * 5
        self.assertEqual(len(select_top(pool, "LONG", 3)), 3)
        self.assertEqual(select_top(pool, "SHORT", 3), [])


def make_oi_score(kind):
    df = make_df(kind)
    return analyze(STOCK, df, Config(), now_for(df)).scores["oi"]


class TimestampTests(unittest.TestCase):
    def test_unix_epoch(self):
        base = int(pd.Timestamp("2025-12-01 03:45", tz="UTC").timestamp())  # 09:15 IST
        idx = normalize_timestamps([base + 300 * i for i in range(10)])
        self.assertEqual(idx[0].strftime("%H:%M"), "09:15")

    def test_1980_epoch(self):
        unix = int(pd.Timestamp("2025-12-01 03:45", tz="UTC").timestamp())
        idx = normalize_timestamps([unix - 315532800 + 300 * i for i in range(10)])
        self.assertEqual(idx[0].strftime("%H:%M"), "09:15")

    def test_ist_shifted_epoch(self):
        unix = int(pd.Timestamp("2025-12-01 09:15", tz="UTC").timestamp())  # IST wall-clock as UTC
        idx = normalize_timestamps([unix + 300 * i for i in range(75)])
        self.assertEqual(idx[0].strftime("%H:%M"), "09:15")


CHAIN = {"last_price": 1000.0, "oc": {
    f"{k}.000000": {"ce": {"oi": co, "previous_oi": cp, "last_price": 10, "top_bid_price": 9.9, "top_ask_price": 10.1,
                          "volume": 100, "implied_volatility": 25},
                    "pe": {"oi": po, "previous_oi": pp, "last_price": 9}}
    for k, co, cp, po, pp in [(980, 100, 100, 500, 300), (1000, 400, 500, 600, 400), (1020, 900, 900, 200, 200),
                              (1040, 300, 300, 100, 100)]}}


def _leg(ltp, bid, ask, delta, oi=50_000, vol=5_000, gamma=0.02, theta=-1.5):
    return {"last_price": ltp, "top_bid_price": bid, "top_ask_price": ask, "oi": oi, "previous_oi": oi * 0.9,
            "volume": vol, "implied_volatility": 28.0, "security_id": 777,
            "greeks": {"delta": delta, "gamma": gamma, "theta": theta, "vega": 0.5}}


# spot 1000, lot 500. 980 CE is deep-ish ITM (delta .65), 1000 ATM (.52), 1020 OTM (.38, thin), PE mirrored
OPT_CHAIN = {"last_price": 1000.0, "oc": {
    "980.000000": {"ce": _leg(30, 29.8, 30.2, 0.65), "pe": _leg(10, 9.9, 10.1, -0.35)},
    "1000.000000": {"ce": _leg(18, 17.9, 18.1, 0.52), "pe": _leg(17, 16.9, 17.1, -0.48)},
    "1020.000000": {"ce": _leg(9, 8.9, 9.1, 0.38, oi=100, vol=10), "pe": _leg(31, 30.0, 32.0, -0.62)},
}}


class OptionPlanTests(unittest.TestCase):
    cfg = Config()

    def test_long_buys_ce_near_target_delta(self):
        o = pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", self.cfg)
        self.assertEqual(o["type"], "CE")
        self.assertEqual(o["strike"], 1000.0)          # delta .52 beats .65 (|.52-.55| < |.65-.55|)
        self.assertEqual(o["entry"], 18.1)             # pays the ask
        self.assertTrue(o["stop"] < o["entry"] < o["t1"] < o["t2"])
        self.assertAlmostEqual(o["entry"] - o["stop"], 0.52 * 6, places=6)
        self.assertGreaterEqual(o["rr_t1"], self.cfg.opt_min_rr)
        self.assertAlmostEqual(o["cost_per_lot"], 18.1 * 500)
        self.assertEqual(o["underlying"]["invalidate"], 994.0)

    def test_short_buys_pe_and_inverts_underlying_levels(self):
        o = pick_option(OPT_CHAIN, "SHORT", 6.0, 500, "2025-12-30", self.cfg)
        self.assertEqual(o["type"], "PE")
        self.assertEqual(o["underlying"]["invalidate"], 1006.0)
        self.assertEqual(o["underlying"]["t1"], 1000.0 - self.cfg.t1_r * 6.0)     # T1 at 1.5R
        self.assertTrue(o["stop"] < o["entry"] < o["t1"] < o["t2"])

    def test_illiquid_or_wide_strikes_are_skipped(self):
        # 1020 CE has tiny OI/volume; 1020 PE spread is ~6%: neither may be chosen
        o = pick_option(OPT_CHAIN, "SHORT", 6.0, 500, "2025-12-30", self.cfg)
        self.assertNotEqual(o["strike"], 1020.0)
        thin = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": _leg(18, 17.9, 18.1, 0.5, oi=10, vol=1)}}}
        self.assertIsNone(pick_option(thin, "LONG", 6.0, 500, "2025-12-30", self.cfg))

    def test_stop_capped_at_max_loss_pct(self):
        o = pick_option(OPT_CHAIN, "LONG", 40.0, 500, "2025-12-30", Config(opt_min_rr=0.0))
        self.assertAlmostEqual(o["entry"] - o["stop"], o["entry"] * 0.35, places=6)

    def test_poor_reward_risk_rejected(self):
        self.assertIsNone(pick_option(OPT_CHAIN, "LONG", 6.0, 500, "2025-12-30", Config(opt_min_rr=5.0)))

    def test_expiry_min_days(self):
        exps = ["2025-12-02", "2025-12-30"]
        self.assertEqual(pick_expiry(exps, date(2025, 12, 1), 2), "2025-12-30")
        self.assertEqual(pick_expiry(exps, date(2025, 12, 1), 0), "2025-12-02")


def index_df(direction: float, bars: int = 24, vol: float = 1e6) -> pd.DataFrame:
    """2 sessions: yesterday flat, today drifting `direction` % per bar. Mimics Dhan index candles."""
    rng = np.random.default_rng(3)
    rows, idx, px = [], [], 25000.0
    for di in range(3):
        day = pd.Timestamp("2025-12-01", tz=IST) + pd.Timedelta(days=di)
        for b in range(bars):
            drift = direction / 100 if di == 2 else 0.0
            o = px
            px = px * (1 + drift + rng.normal(0, 0.0003))
            rows.append((o, max(o, px) * 1.0003, min(o, px) * 0.9997, px, vol))
            idx.append(day + pd.Timedelta(hours=9, minutes=15 + 5 * b))
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx), columns=["open", "high", "low", "close", "volume"])


def mk_cand(symbol, composite, day_pct, state="LONG BUILDUP", vwap_dist=1.0):
    c = analyze(STOCK, make_df("up"), Config(), now_for(make_df("up")))
    c.symbol, c.composite, c.price_day_pct, c.oi_state, c.vwap_dist_atr = symbol, composite, day_pct, state, vwap_dist
    c.final_score = abs(composite)
    c.fails_long, c.fails_short = [], []
    return c


class MoodTests(unittest.TestCase):
    cfg = Config()

    def now(self, df):
        return df.index[-1] + pd.Timedelta(minutes=5, seconds=8)

    def test_bullish_and_bearish_index_trend(self):
        up, dn = index_df(+0.03), index_df(-0.03)
        bull = compute_mood(up, up, None, [], self.cfg, self.now(up))
        bear = compute_mood(dn, dn, None, [], self.cfg, self.now(dn))
        self.assertGreater(bull.comps["index"], 30)
        self.assertLess(bear.comps["index"], -30)
        self.assertGreater(bull.nifty_pct, 0)
        self.assertLess(bear.nifty_pct, 0)

    def test_rising_vix_is_risk_off(self):
        v = index_df(+0.2, vol=0)                 # VIX candles carry no volume
        m = compute_mood(None, None, v, [mk_cand("A", 60, 1.0)], self.cfg, self.now(v))
        self.assertLess(m.comps["vix"], -50)

    def test_breadth_and_oi_bias(self):
        cands = [mk_cand(f"U{i}", 60, 1.0, "LONG BUILDUP", 1.0) for i in range(8)] + \
                [mk_cand(f"D{i}", -60, -1.0, "SHORT BUILDUP", -1.0) for i in range(2)]
        m = compute_mood(None, None, None, cands, self.cfg, pd.Timestamp("2025-12-01 10:00", tz=IST))
        self.assertAlmostEqual(m.adv_pct, 80.0)
        self.assertAlmostEqual(m.oi_bias, 0.6)
        self.assertGreater(m.score, 40)
        self.assertTrue(m.label.endswith("BULLISH"))

    def test_smoothing_is_weighted_average_of_last_three_bars(self):
        stocks = [FnoStock(f"S{i}", str(i), date(2025, 12, 30), 500, "2") for i in range(4)]
        frames = [(s, make_df(["up", "down", "up", "chop"][i])) for i, s in enumerate(stocks)]
        now = now_for(frames[0][1])
        bar = pd.Timedelta(minutes=5)
        at = lambda t: [c for s, df in frames if (c := analyze(s, df, self.cfg, t))]
        raw = [compute_mood(None, None, None, at(now - k * bar), self.cfg, now - k * bar) for k in range(3)]
        expected = 0.5 * raw[0].score + 0.3 * raw[1].score + 0.2 * raw[2].score
        got = smoothed_mood(None, None, None, frames, at(now), self.cfg, now)
        self.assertAlmostEqual(got.score, expected, places=6)
        self.assertEqual(got.label, _label(expected, self.cfg))

    def test_neutral_mood_changes_nothing(self):
        from quantedge.mood import Mood
        a, b = mk_cand("A", 70, 1.0), mk_cand("B", -70, -1.0, "SHORT BUILDUP", -1.0)
        apply_mood([a, b], Mood(score=10.0, label="NEUTRAL", nifty_pct=0.0), self.cfg)
        self.assertEqual((a.mood_adj, b.mood_adj), (0.0, 0.0))
        self.assertTrue(a.passes("LONG") and b.passes("SHORT"))

    def test_strong_bull_boosts_longs_and_gates_weak_shorts(self):
        from quantedge.mood import Mood
        m = Mood(score=70.0, label="STRONG BULLISH", nifty_pct=0.8)
        long_ = mk_cand("L", 70, 1.5)
        weak_short = mk_cand("S1", -70, 0.6, "SHORT BUILDUP", -1.0)     # falling vs prior close? no: +0.6% = RS -0.2
        rs_short = mk_cand("S2", -80, -1.0, "SHORT BUILDUP", -2.0)       # -1.0% vs NIFTY +0.8% => RS -1.8%
        apply_mood([long_, weak_short, rs_short], m, self.cfg)
        self.assertGreater(long_.mood_adj, 0)
        self.assertAlmostEqual(long_.final_score, 70 + 8 * 0.7)
        self.assertLess(weak_short.mood_adj, 0)
        self.assertFalse(weak_short.passes("SHORT"))
        self.assertTrue(any("relative strength" in f for f in weak_short.fails_short))
        self.assertTrue(rs_short.passes("SHORT"), rs_short.fails_short)  # real relative weakness is allowed
        self.assertLess(rs_short.final_score, 80)                        # but ranked down for fighting the tape

    def test_moderate_mood_only_reranks(self):
        from quantedge.mood import Mood
        s = mk_cand("S", -70, 0.2, "SHORT BUILDUP", -1.0)
        apply_mood([s], Mood(score=-40.0, label="BEARISH", nifty_pct=-0.3), self.cfg)   # aligned short
        self.assertGreater(s.mood_adj, 0)
        apply_mood([s := mk_cand("L", 70, 0.5)], Mood(score=-40.0, label="BEARISH", nifty_pct=-0.3), self.cfg)
        self.assertLess(s.mood_adj, 0)
        self.assertTrue(s.passes("LONG"))                                # below STRONG: penalised, not blocked


class DashboardTests(unittest.TestCase):
    def setUp(self):
        import json, tempfile, threading
        from pathlib import Path
        from datetime import datetime
        from quantedge import dashboard
        self.dashboard, self.json = dashboard, json
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        pick = lambda sym: {"symbol": sym, "score": 70.0, "close": 100.0, "bar": "09:45", "lot": 10, "oi_state": "LONG BUILDUP",
                            "oi_30m_pct": 1.0, "oi_day_pct": 2.0, "rvol": 1.5, "scores": {"momentum": 50.0},
                            "option": {"name": "X", "entry": 5.0, "stop": 4.0, "t1": 6.0, "t2": 7.0}}
        for hhmm, syms in (("0945", ["AAA"]), ("0950", ["BBB", "CCC"])):
            (self.out / f"signals_20251201_{hhmm}.json").write_text(json.dumps({
                "asof": f"2025-12-01 {hhmm[:2]}:{hhmm[2:]}", "usable": 200, "scanned": 218,
                "mood": {"label": "BULLISH", "score": 33.0}, "LONG": [pick(s) for s in syms], "SHORT": [],
                "no_option_reason": {"ZZZ": "no liquid strike"}}))
        (self.out / "journal.csv").write_text(
            "date,signal_time,side,symbol,contract,entry,stop,t1,t2,outcome,exit_price,pnl_r,pnl_rupees\n"
            "2025-12-01,09:45,LONG,AAA,X,5,4,6,7,T2,7,1.50,150\n"
            "2025-12-01,09:50,LONG,BBB,X,5,4,6,7,STOP,4,-1.00,-100\n"
            "2025-12-01,09:50,LONG,CCC,X,5,4,6,7,NO FILL,,0.00,0\n")
        self.now = datetime(2025, 12, 1, 9, 55)

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_uses_latest_scan_and_builds_history(self):
        s = self.dashboard.build_state(self.out, self.out / "none.log", self.now)
        self.assertEqual(s["asof"], "2025-12-01 09:50")
        self.assertEqual([p["symbol"] for p in s["LONG"]], ["BBB", "CCC"])
        self.assertEqual([h["time"] for h in s["history"]], ["09:45", "09:50"])
        self.assertAlmostEqual(s["age_min"], 5.0)
        self.assertEqual(s["dropped"], {"ZZZ": "no liquid strike"})
        self.assertEqual(s["log_tail"], [])

    def test_journal_stats_ignore_no_fill(self):
        st = self.dashboard.build_state(self.out, self.out / "none.log", self.now)["journal"]["stats"]
        self.assertEqual((st["picks"], st["filled"]), (3, 2))
        self.assertAlmostEqual(st["win_rate"], 0.5)
        self.assertAlmostEqual(st["total_r"], 0.5)
        self.assertAlmostEqual(st["profit_factor"], 1.5)
        self.assertEqual(st["net_rupees"], 50.0)

    def test_empty_folder(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            s = self.dashboard.build_state(Path(d), Path(d) / "x.log", self.now)
        self.assertFalse(s["has_data"])
        self.assertEqual(s["LONG"], [])

    def test_corrupt_file_does_not_crash(self):
        (self.out / "signals_20251201_0955.json").write_text("{not json")
        s = self.dashboard.build_state(self.out, self.out / "none.log", self.now)
        self.assertTrue(s["has_data"])

    def test_http_endpoints(self):
        import threading, urllib.request, urllib.error
        self.dashboard.Handler.out_dir, self.dashboard.Handler.log_file = self.out, self.out / "none.log"
        srv = self.dashboard.make_server(port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            html = urllib.request.urlopen(base + "/").read().decode()
            self.assertIn("QuantEdge", html)
            state = self.json.loads(urllib.request.urlopen(base + "/api/state").read())
            self.assertEqual(state["asof"], "2025-12-01 09:50")
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/../.env")
            self.assertEqual(cm.exception.code, 404)
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(base + "/out/journal.csv")      # no arbitrary file serving
            self.assertEqual(srv.server_address[0], "127.0.0.1")        # localhost only
        finally:
            srv.shutdown()
            self.dashboard.Handler.out_dir, self.dashboard.Handler.log_file = self.dashboard.OUT_DIR, self.dashboard.LOG_FILE


class EarlySessionTests(unittest.TestCase):
    cfg = Config()

    def early_df(self, kind, today_bars):
        df = make_df(kind)
        d = df.index.date
        today_idx = df.index[d == d[-1]][:today_bars]
        return pd.concat([df[d != d[-1]], df.loc[today_idx]])

    def test_scores_from_first_completed_bar(self):
        df = self.early_df("up", 1)
        c = analyze(STOCK, df, self.cfg, df.index[-1] + pd.Timedelta(minutes=5, seconds=8))
        self.assertIsNotNone(c)
        self.assertTrue(c.early)
        self.assertEqual(c.n_bars, 1)
        self.assertEqual(c.bar_time, "09:15")

    def test_early_gates_are_stricter(self):
        df = self.early_df("up", 3)
        now = df.index[-1] + pd.Timedelta(minutes=5, seconds=8)
        c = analyze(STOCK, df, self.cfg, now)
        c_relaxed = analyze(STOCK, df, Config(early_bars=1), now)
        self.assertTrue(c.early)
        self.assertFalse(c_relaxed.early)
        # an early candidate must clear composite >= 65 and RVOL >= 1.5; relaxed config uses 55 / 1.2
        if c.passes("LONG"):
            self.assertGreaterEqual(c.composite, self.cfg.min_composite + self.cfg.early_extra_composite)

    def test_early_option_volume_relaxed_only_when_early(self):
        thin = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": _leg(18, 17.9, 18.1, 0.5, oi=50_000, vol=300)}}}
        self.assertIsNone(pick_option(thin, "LONG", 6.0, 500, "2025-12-30", self.cfg))              # 300 < 2 lots
        self.assertIsNotNone(pick_option(thin, "LONG", 6.0, 500, "2025-12-30", self.cfg, early=True))  # 300 >= 0.5 lot
        wide = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": _leg(18, 16, 20, 0.5, vol=300)}}}
        self.assertIsNone(pick_option(wide, "LONG", 6.0, 500, "2025-12-30", self.cfg, early=True))  # spread never relaxed


class ScheduleTests(unittest.TestCase):
    cfg = Config()

    def test_first_scan_time(self):
        self.assertEqual(self.cfg.first_scan_time().strftime("%H:%M:%S"), "09:20:08")   # first 5m bar closes 09:20

    def test_waits_before_open_and_runs_in_session(self):
        mon = pd.Timestamp("2025-12-01 09:00", tz=IST)          # Monday
        self.assertAlmostEqual(seconds_until_first_scan(mon, self.cfg), 20 * 60 + 8)
        self.assertEqual(seconds_until_first_scan(mon.replace(hour=11), self.cfg), 0.0)

    def test_skips_weekend_and_after_close(self):
        self.assertIsNone(seconds_until_first_scan(pd.Timestamp("2025-12-06 10:00", tz=IST), self.cfg))  # Saturday
        self.assertIsNone(seconds_until_first_scan(pd.Timestamp("2025-12-01 15:00", tz=IST), self.cfg))


def opt_candles(rows, start="2025-12-01 11:30"):
    """rows: (open, high, low, close) per 5m bar from `start`."""
    idx = pd.date_range(pd.Timestamp(start, tz=IST), periods=len(rows), freq="5min")
    return pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close"])


class TrackerTests(unittest.TestCase):
    cfg = Config()
    opt = {"entry": 100.0, "stop": 90.0, "t1": 110.0, "t2": 120.0}
    sig = pd.Timestamp("2025-12-01 11:30", tz=IST)

    def run_sim(self, rows):
        return simulate(self.opt, opt_candles(rows), self.sig, self.cfg)

    def test_t2_full_win(self):
        r = self.run_sim([(100, 101, 99, 100), (100, 111, 100, 110), (110, 121, 109, 120)])
        self.assertEqual(r["outcome"], "T2")
        self.assertAlmostEqual(r["pnl"], 0.5 * 10 + 0.5 * 20)
        self.assertAlmostEqual(r["r"], 1.5)

    def test_stop_loss(self):
        r = self.run_sim([(100, 101, 99, 100), (99, 100, 89, 90)])
        self.assertEqual(r["outcome"], "STOP")
        self.assertAlmostEqual(r["r"], -1.0)

    def test_stop_wins_when_target_and_stop_share_a_bar(self):
        r = self.run_sim([(100, 112, 89, 100)])
        self.assertEqual(r["outcome"], "STOP")

    def test_t1_then_breakeven_stop(self):
        r = self.run_sim([(100, 101, 99, 100), (100, 111, 100, 110), (108, 109, 99, 100)])
        self.assertEqual(r["outcome"], "T1+BE")
        self.assertAlmostEqual(r["pnl"], 5.0)          # half at +10, half at 0

    def test_no_fill_when_price_runs_away(self):
        r = self.run_sim([(105, 108, 102, 107), (107, 110, 104, 109), (100, 101, 99, 100)])
        self.assertEqual(r["outcome"], "NO FILL")

    def test_time_stop_without_t1(self):
        n = self.cfg.opt_time_stop_bars
        r = self.run_sim([(100, 103, 98, 101)] * n + [(101, 130, 100, 125)])
        self.assertEqual(r["outcome"], "TIME")
        self.assertAlmostEqual(r["exit_price"], 101.0)

    def test_hard_exit_cutoff_excludes_late_bars(self):
        rows = [(100, 103, 98, 101)] * 3
        c = opt_candles(rows, start="2025-12-01 15:05")       # 15:05, 15:10 usable, 15:15 is not
        r = simulate(self.opt, c, pd.Timestamp("2025-12-01 15:05", tz=IST), self.cfg)
        self.assertEqual(r["outcome"], "EOD")

    def test_load_picks_dedupes_first_appearance(self):
        import json, tempfile
        from pathlib import Path
        pick = lambda: {"symbol": "ABC", "lot": 10, "option": {"name": "X 100 CE", "entry": 1, "lot": 10}}
        with tempfile.TemporaryDirectory() as d:
            for hhmm in ("0950", "1000"):
                (Path(d) / f"signals_20251201_{hhmm}.json").write_text(json.dumps(
                    {"asof": f"2025-12-01 {hhmm[:2]}:{hhmm[2:]}", "LONG": [pick()], "SHORT": []}))
            picks = load_picks(Path(d), date(2025, 12, 1))
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["asof"], "2025-12-01 09:50")


class ChainTests(unittest.TestCase):
    def test_long_view(self):
        v = chain_view(CHAIN, "LONG", 5.0, Config())
        self.assertEqual(v["option"]["type"], "CE")
        self.assertEqual(v["option"]["strike"], 1000.0)
        self.assertEqual(v["call_wall"], 1020.0)
        self.assertEqual(v["put_wall"], 1000.0)
        self.assertGreater(v["flow"], 0)       # puts building, calls shedding
        self.assertGreater(v["adj"], 0)
        self.assertAlmostEqual(v["room_atr"], 4.0)

    def test_short_view_penalised_by_flow(self):
        v = chain_view(CHAIN, "SHORT", 5.0, Config())
        self.assertLess(v["adj"], 0)

    def test_adj_bounded_and_empty(self):
        self.assertLessEqual(abs(chain_view(CHAIN, "SHORT", 50.0, Config())["adj"]), 10.0)
        self.assertIsNone(chain_view({}, "LONG", 5.0, Config()))

    def test_pick_expiry(self):
        self.assertEqual(pick_expiry(["2025-12-30", "2025-11-25", "2026-01-27"], date(2025, 12, 1)), "2025-12-30")


if __name__ == "__main__":
    unittest.main()

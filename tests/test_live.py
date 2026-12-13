import json
import tempfile
import unittest
from collections import deque
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.live import (Ctx, LiveEngine, Quote, evaluate, expected_volume, mood_adjust, parse_quote,
                            underlying_plan)
from quantedge.mood import Mood
from quantedge.signals import analyze
from quantedge.states import SessionPhase
from quantedge.universe import FnoStock

from test_quantedge import OPT_CHAIN, STOCK, make_df, now_for

NOW = pd.Timestamp("2025-12-01 10:30:00", tz=IST)
NORMAL_PER_SLOT = 100_000                     # normal 5-min volume at every time of day


def ctx(direction="up", atr=10.0):
    df = make_df(direction)
    base = analyze(STOCK, df, Config(), now_for(df))
    rate = np.full(75, NORMAL_PER_SLOT / 300.0)
    return Ctx(atr=atr, prev_close=995.0, rate=rate, cum=np.cumsum(rate * 300), oi_sd=0.002,
               last_bar_low=998.0, last_bar_high=1002.0, base=base)


def quote(ltp, vol, oi, vwap=1003.0, hi=None, lo=990.0, buy=60_000, sell=40_000, trade_age=2):
    return Quote(ltp=ltp, volume=vol, oi=oi, vwap=vwap, day_high=hi if hi is not None else ltp, day_low=lo,
                 prev_close=995.0, buy_qty=buy, sell_qty=sell, last_trade=NOW - pd.Timedelta(seconds=trade_age))


def ramp(p0=1000.0, p1=1007.0, v_end=2_000_000, dvol=200_000, oi0=1_000_000, oi1=1_005_000, secs=200, stall=False):
    """Snapshots every 5 s ending at NOW: price p0->p1, volume +dvol over the last 180 s, OI oi0->oi1."""
    snaps = deque()
    n = secs // 5
    for i in range(n + 1):
        t = NOW - pd.Timedelta(seconds=secs - 5 * i)
        f = i / n
        px = p0 + (p1 - p0) * f
        if stall and t >= NOW - pd.Timedelta(seconds=60):
            px = p0 + (p1 - p0) * 0.75 + 0.5      # flat-to-lower in the last minute
        snaps.append((t, px, v_end - dvol * (1 - f) * secs / 180, oi0 + (oi1 - oi0) * f))
    return snaps


class EvaluateTests(unittest.TestCase):
    cfg = Config()

    def test_expected_volume_spans_slots(self):
        c = ctx()
        t0 = pd.Timestamp("2025-12-01 10:27:30", tz=IST)
        self.assertAlmostEqual(expected_volume(c, t0, NOW), NORMAL_PER_SLOT * 150 / 300)

    def test_highly_active_long_passes(self):
        s = ramp()
        ev = evaluate(ctx(), s, quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(ev.passes, ev.fails)
        self.assertAlmostEqual(ev.vel, 7.0 * 180 / 200 / 10.0, places=6)   # move over the 180 s window, in ATR
        self.assertGreater(ev.burst, 3.0)
        self.assertEqual(ev.oi_state, "LONG BUILDUP")
        self.assertGreaterEqual(ev.activity, self.cfg.live_min_activity)
        short = evaluate(ctx(), s, quote(1007.0, 2_000_000, 1_005_000), "SHORT", self.cfg, NOW)
        self.assertFalse(short.passes)

    def test_slow_move_fails(self):
        ev = evaluate(ctx(), ramp(p1=1002.0), quote(1002.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertFalse(ev.passes)
        self.assertTrue(any("3-min move" in f for f in ev.fails))

    def test_no_volume_burst_fails(self):
        ev = evaluate(ctx(), ramp(dvol=40_000), quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(any("volume burst" in f for f in ev.fails))

    def test_stalled_last_minute_fails(self):
        s = ramp(stall=True)
        ev = evaluate(ctx(), s, quote(s[-1][1], 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(any("stalled" in f for f in ev.fails))

    def test_must_press_the_day_high(self):
        ev = evaluate(ctx(), ramp(), quote(1007.0, 2_000_000, 1_005_000, hi=1012.0), "LONG", self.cfg, NOW)
        self.assertTrue(any("off the day high" in f for f in ev.fails))

    def test_needs_three_minutes_of_live_history(self):
        self.assertIsNone(evaluate(ctx(), ramp(secs=100), quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW))

    def test_stale_trade_and_wrong_vwap_side(self):
        ev = evaluate(ctx(), ramp(), quote(1007.0, 2_000_000, 1_005_000, vwap=1010.0, trade_age=600), "LONG", self.cfg, NOW)
        self.assertIn("wrong side of VWAP", ev.fails)
        self.assertIn("no recent trade", ev.fails)

    def test_5m_context_must_agree(self):
        ev = evaluate(ctx("down"), ramp(), quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(any("5m context" in f for f in ev.fails))

    def test_opening_without_candles_uses_stricter_gates(self):
        c = ctx()
        c.base = None
        ev = evaluate(c, ramp(), quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(ev.session_phase == SessionPhase.EARLY)
        self.assertTrue(any("3-min move" in f for f in ev.fails))          # 0.7 ATR < 0.8 opening minimum
        ev2 = evaluate(c, ramp(p1=1009.0, dvol=300_000), quote(1009.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        self.assertTrue(ev2.passes, ev2.fails)

    def test_short_side_mirrors(self):
        s = ramp(p0=1000.0, p1=993.0)
        q = quote(993.0, 2_000_000, 1_005_000, vwap=997.0, lo=993.0, buy=40_000, sell=60_000)
        ev = evaluate(ctx("down"), s, q, "SHORT", self.cfg, NOW)
        self.assertTrue(ev.passes, ev.fails)
        self.assertEqual(ev.oi_state, "SHORT BUILDUP")
        p = underlying_plan("SHORT", 993.0, ctx("down"), s, NOW, self.cfg)
        self.assertTrue(p["t2"] < p["t1"] < p["entry"] < p["stop"])

    def test_strong_mood_blocks_weak_counter_signal(self):
        ev = evaluate(ctx(), ramp(), quote(1007.0, 2_000_000, 1_005_000), "LONG", self.cfg, NOW)
        bear = Mood(score=-60.0, label="STRONG BEARISH", nifty_pct=-0.8)
        adj, fails = mood_adjust(ev, rs=0.5, mood=bear, cfg=self.cfg)
        self.assertLess(adj, 0)
        self.assertTrue(any("relative strength" in f for f in fails))
        _, fails2 = mood_adjust(ev, rs=1.8, mood=bear, cfg=Config(live_counter_min_activity=0))
        self.assertEqual(fails2, [])

    def test_parse_quote(self):
        q = parse_quote({"last_price": 1226, "volume": 141000, "oi": 4782000, "average_price": 1222.59,
                         "ohlc": {"open": 1201.1, "close": 1231.4, "high": 1229.5, "low": 1201.1},
                         "buy_quantity": 1, "sell_quantity": 2, "last_trade_time": "02/12/2026 11:14:43"})
        self.assertEqual(q.prev_close, 1231.4)
        self.assertEqual(q.last_trade.strftime("%H:%M:%S"), "11:14:43")
        self.assertIsNone(parse_quote({"last_price": 0}))


class FakeClient:
    def __init__(self):
        self.chain_calls = 0
        self.data = {}

    def quote(self, instruments):
        return self.data

    def expiry_list(self, *a):
        return ["2025-11-25", "2025-12-30"]

    def option_chain(self, *a):
        self.chain_calls += 1
        return OPT_CHAIN


def qdict(ltp, vol, oi, hi=None, vwap=1003.0, trade="01/12/2025 10:29:58"):
    return {"last_price": ltp, "volume": vol, "oi": oi, "average_price": vwap,
            "ohlc": {"open": 996, "close": 995.0, "high": hi if hi is not None else ltp, "low": 990.0},
            "buy_quantity": 60_000, "sell_quantity": 40_000, "last_trade_time": trade}


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.stocks = [FnoStock(f"S{i}", str(1000 + i), date(2025, 12, 30), 500, str(i)) for i in range(5)]
        self.client = FakeClient()
        self.notes = []
        self.eng = LiveEngine(self.client, self.stocks, Config(), self.out, notify=self.notes.append, log=lambda *a: None)
        for st in self.stocks:
            self.eng.ctx[st.symbol] = ctx()
            self.eng.snaps[st.symbol] = deque(list(ramp())[:-1])   # history up to just before NOW

    def tearDown(self):
        self.tmp.cleanup()

    def cycle(self, now, ltp=1007.0, oi=1_005_000, vol=2_000_000, opt_ltp=None, symbols=None):
        fno = {st.fut_security_id: qdict(ltp, vol, oi) for st in self.stocks if symbols is None or st.symbol in symbols}
        if opt_ltp is not None:
            fno["777"] = {"last_price": opt_ltp, "ohlc": {}, "last_trade_time": "01/12/2025 10:29:58"}
        self.client.data = {"NSE_FNO": fno, "IDX_I": {}}
        self.eng.poll(now)
        self.eng.evaluate_all(now)
        self.eng.attach_options(now, max_calls=10)
        top = self.eng.top()
        self.eng.write(now, top)
        return top

    def test_needs_two_consecutive_passing_polls(self):
        top = self.cycle(NOW)
        self.assertEqual(top["LONG"], [])                      # one poll is not enough
        top = self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        self.assertEqual(len(top["LONG"]), 3)                  # capped at top 3 of 5 qualifying stocks
        self.assertEqual(top["SHORT"], [])
        s = top["LONG"][0]
        self.assertEqual(s.option["type"], "CE")
        self.assertEqual(s.detected, NOW + pd.Timedelta(seconds=5))
        self.assertTrue(s.option["stop"] < s.option["entry"] < s.option["t1"] < s.option["t2"])

    def test_notifies_once_and_writes_files(self):
        self.cycle(NOW)
        self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        self.cycle(NOW + pd.Timedelta(seconds=10), ltp=1008.0)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("BUY S", self.notes[0])
        live = json.loads((self.out / "live_state.json").read_text())
        self.assertEqual(live["engine"], "live")
        self.assertEqual(len(live["LONG"]), 3)
        self.assertTrue(live["LONG"][0]["live"])
        self.assertTrue(list(self.out.glob("signals_20251201_1030*.json")))

    def test_drops_when_activity_stops_and_tracks_premium(self):
        self.cycle(NOW)
        top = self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        o = top["LONG"][0].option
        for k in range(3):                                      # price stalls: 3 failing polls
            self.cycle(NOW + pd.Timedelta(seconds=10 + 5 * k), ltp=1004.0, opt_ltp=o["t1"] + 0.05)
        self.assertEqual(self.eng.top()["LONG"], [])
        self.assertTrue(self.eng.recent)
        r = self.eng.recent[0]
        self.assertEqual(r.status, "T1 HIT")                   # live premium crossed T1
        self.cycle(NOW + pd.Timedelta(seconds=30), ltp=1004.0, opt_ltp=o["entry"] - 0.01)
        self.assertEqual(r.status, "BREAKEVEN")
        self.assertTrue(json.loads((self.out / "live_state.json").read_text())["recent"])

    def test_requalifying_revives_the_original_signal(self):
        self.cycle(NOW)
        first = self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)["LONG"][0]
        sym, detected, entry = first.stock.symbol, first.detected, first.option["entry"]
        for k in range(3):                                      # fades
            self.cycle(NOW + pd.Timedelta(seconds=10 + 5 * k), ltp=1004.0)
        self.assertEqual([r.stock.symbol for r in self.eng.recent].count(sym), 1)
        calls = self.client.chain_calls
        for k in range(2):                                      # clearly strong again on two polls
            top = self.cycle(NOW + pd.Timedelta(seconds=30 + 5 * k), ltp=1011.0 + k, vol=2_100_000)
        again = next(s for s in top["LONG"] if s.stock.symbol == sym)
        self.assertIs(again, first)                             # same object: original plan kept
        self.assertEqual((again.detected, again.option["entry"], again.status), (detected, entry, "ACTIVE"))
        self.assertNotIn(sym, [r.stock.symbol for r in self.eng.recent])
        self.assertEqual(self.client.chain_calls, calls)        # no new option-chain lookup
        self.assertEqual(len(self.notes), 1)                    # no second notification

    def test_no_tradable_option_is_dropped_not_shown(self):
        thin = {"last_price": 1000.0, "oc": {"1000.000000": {"ce": {"last_price": 1, "top_bid_price": 0, "top_ask_price": 0}}}}
        self.client.option_chain = lambda *a: thin
        self.cycle(NOW)
        top = self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        self.assertEqual(top["LONG"], [])
        self.assertTrue(self.eng.dropped)

    def test_dashboard_reads_live_state(self):
        from quantedge import dashboard
        self.cycle(NOW)
        self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        st = dashboard.build_state(self.out, self.out / "none.log", datetime(2025, 12, 1, 10, 30, 20))
        self.assertEqual(st["engine"], "live")
        self.assertEqual(st["asof"], "2025-12-01 10:30:05")
        self.assertEqual(len(st["LONG"]), 3)
        self.assertLess(st["age_min"], 1)
        self.assertTrue(st["history"][-1]["time"].count(":") == 2)


if __name__ == "__main__":
    unittest.main()

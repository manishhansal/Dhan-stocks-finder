import json
import tempfile
import unittest
from collections import deque
from datetime import date
from pathlib import Path

import pandas as pd

from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.frames import merge_proxy
from quantedge.live import LiveEngine, live_mood
from quantedge.tracker import load_picks
from quantedge.universe import FnoStock, index_entries, stock_entries

from test_live import NOW, OPT_CHAIN, ctx, qdict, ramp
from test_quantedge import make_df

TODAY = date(2026, 12, 2)


def master() -> pd.DataFrame:
    rows = [
        # EXCH, SEG, ID, INSTRUMENT, UNDER_ID, UNDER_SYM, NAME, LOT, EXPIRY
        ("NSE", "D", "58875", "FUTIDX", "26000", "NIFTY", "NIFTY-Dec2026-FUT", "65", "2026-12-29"),
        ("NSE", "D", "54749", "FUTIDX", "26000", "NIFTY", "NIFTY-Jan2027-FUT", "65", "2027-01-25"),
        ("NSE", "D", "58872", "FUTIDX", "26009", "BANKNIFTY", "BANKNIFTY-Dec2026-FUT", "30", "2026-12-29"),
        ("BSE", "D", "1145756", "FUTIDX", "1", "SENSEX", "SENSEX-Dec2026-FUT", "20", "2026-12-31"),
        ("NSE", "D", "42745", "OPTIDX", "26000", "NIFTY", "NIFTY-08Dec2026-25600-CE", "65", "2026-12-08"),
        ("NSE", "D", "59945", "OPTIDX", "26009", "BANKNIFTY", "BANKNIFTY-29Dec2026-63500-CE", "30", "2026-12-29"),
        ("BSE", "D", "900001", "OPTIDX", "1", "SENSEX", "SENSEX-03Dec2026-83500-CE", "20", "2026-12-03"),
        ("BSE", "D", "823183", "OPTIDX", "1", "SENSEX", "SENSEX-10Dec2026-83500-CE", "20", "2026-12-10"),
        ("NSE", "D", "59097", "FUTSTK", "2885", "RELIANCE", "RELIANCE-Dec2026-FUT", "500", "2026-12-29"),
        ("NSE", "D", "36687", "FUTSTK", "14747", "011NSETEST", "011NSETEST-Nov2036-FUT", "50", "2036-11-27"),
    ]
    cols = ["EXCH_ID", "SEGMENT", "SECURITY_ID", "INSTRUMENT", "UNDERLYING_SECURITY_ID", "UNDERLYING_SYMBOL",
            "SYMBOL_NAME", "LOT_SIZE", "SM_EXPIRY_DATE"]
    return pd.DataFrame(rows, columns=cols)


class UniverseTests(unittest.TestCase):
    def test_index_entries(self):
        idx = {u.symbol: u for u in index_entries(master(), TODAY)}
        self.assertEqual(list(idx), ["NIFTY", "BANKNIFTY", "SENSEX"])            # NIFTY loads before SENSEX
        n, b, s = idx["NIFTY"], idx["BANKNIFTY"], idx["SENSEX"]
        self.assertEqual((n.fut_security_id, n.fut_segment, n.fut_instrument), ("58875", "NSE_FNO", "FUTIDX"))
        self.assertEqual((n.eq_security_id, n.under_seg, n.opt_segment, n.opt_instrument), ("13", "IDX_I", "NSE_FNO", "OPTIDX"))
        self.assertEqual((n.lot_size, b.lot_size), (65, 30))
        self.assertEqual((s.spot_id, s.proxy_symbol, s.opt_segment, s.eq_security_id), ("51", "NIFTY", "BSE_FNO", "51"))
        self.assertIsNone(n.spot_id)
        self.assertTrue(all(u.is_index for u in idx.values()))

    def test_stock_entries_unchanged(self):
        st = stock_entries(master(), TODAY)
        self.assertEqual([u.symbol for u in st], ["RELIANCE"])                   # TEST symbol excluded
        u = st[0]
        self.assertEqual((u.kind, u.fut_segment, u.under_seg, u.opt_instrument), ("STOCK", "NSE_FNO", "NSE_EQ", "OPTSTK"))

    def test_merge_proxy(self):
        idx = pd.DatetimeIndex(pd.date_range("2026-12-02 09:15", periods=3, freq="5min", tz=IST))
        spot = pd.DataFrame({"open": [1, 2, 3], "high": [2, 3, 4], "low": [0, 1, 2], "close": [2, 3, 4],
                             "volume": [0, 0, 0], "oi": [None] * 3}, index=idx)
        proxy = pd.DataFrame({"open": 9, "high": 9, "low": 9, "close": 9, "volume": [10, 20], "oi": [100, 110]}, index=idx[:2])
        m = merge_proxy(spot, proxy)
        # Left join: all 3 spot bars are retained; the bar without a proxy row gets volume=0, oi=0
        self.assertEqual(len(m), 3)
        self.assertEqual(list(m.close), [2.0, 3.0, 4.0])            # price from the index (all bars)
        self.assertEqual(list(m.volume), [10.0, 20.0, 0.0])          # volume from proxy; 0 when proxy row missing
        self.assertEqual(list(m.oi), [100.0, 110.0, 0.0])            # oi from proxy; 0 when proxy row missing
        # When proxy is None: return spot with volume=0, oi=0 (SPOT_ONLY degraded mode)
        m_no_proxy = merge_proxy(spot, None)
        self.assertEqual(len(m_no_proxy), 3)                          # NOT empty — price analysis continues
        self.assertTrue((m_no_proxy["volume"] == 0).all())
        self.assertTrue((m_no_proxy["oi"] == 0).all())


class FakeClient:
    def __init__(self):
        self.data, self.req, self.expiry_calls, self.chain_calls = {}, [], [], []

    def quote(self, instruments):
        self.req.append(instruments)
        return self.data

    def expiry_list(self, uid, seg):
        self.expiry_calls.append((uid, seg))
        # test clock is 2025-12-01: the 12-02 weekly is 1 day away and must be skipped (opt_min_dte = 2)
        return ["2025-12-02", "2025-12-09"] if seg == "IDX_I" else ["2025-12-30"]

    def option_chain(self, uid, seg, expiry):
        self.chain_calls.append((uid, seg, expiry))
        return OPT_CHAIN


SENSEX = FnoStock("SENSEX", "1145756", date(2026, 12, 31), 20, "51", kind="INDEX", fut_segment="BSE_FNO",
                  fut_instrument="FUTIDX", under_seg="IDX_I", opt_segment="BSE_FNO", opt_instrument="OPTIDX",
                  spot_id="51", proxy_symbol="NIFTY")
NIFTY = FnoStock("NIFTY", "58875", date(2026, 12, 29), 65, "13", kind="INDEX", fut_instrument="FUTIDX",
                 under_seg="IDX_I", opt_instrument="OPTIDX")


class LiveIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.client = FakeClient()
        self.stocks = [FnoStock(f"S{i}", str(1000 + i), date(2025, 12, 30), 500, str(i)) for i in range(4)]
        self.uni = [NIFTY, SENSEX] + self.stocks
        self.eng = LiveEngine(self.client, self.uni, Config(), Path(self.tmp.name), notify=lambda m: None)
        for u in self.uni:
            self.eng.ctx[u.symbol] = ctx()
            self.eng.snaps[u.symbol] = deque(list(ramp())[:-1])
        self.eng.ctx["SENSEX"].vwap_proxy = 1003.0

    def tearDown(self):
        self.tmp.cleanup()

    def data(self, ltp=1007.0, opt_ltp=None):
        fno = {u.fut_security_id: qdict(ltp, 2_000_000, 1_005_000) for u in self.uni if not u.spot_id}
        idx = {"51": qdict(ltp, 0, 0, vwap=0)}
        d = {"NSE_FNO": fno, "IDX_I": idx}
        if opt_ltp is not None:
            d["BSE_FNO"] = {"777": {"last_price": opt_ltp, "ohlc": {}, "last_trade_time": "01/12/2025 10:29:58"}}
        return d

    def cycle(self, now, **kw):
        self.client.data = self.data(**kw)
        self.eng.poll(now)
        self.eng.evaluate_all(now)
        self.eng.attach_options(now, max_calls=20)
        top = self.eng.top()
        self.eng.write(now, top)
        return top

    def test_sensex_quote_is_index_price_plus_nifty_volume(self):
        self.eng.ingest(self.data(), NOW)
        q = self.eng.quotes["SENSEX"]
        self.assertEqual(q.ltp, 1007.0)
        self.assertEqual(q.volume, 2_000_000)          # from the NIFTY future
        self.assertEqual(q.oi, 1_005_000)
        self.assertEqual(q.vwap, 1003.0)               # the index has no VWAP; candle TWAP is used

    def test_poll_requests_every_segment(self):
        self.cycle(NOW)
        req = self.client.req[-1]
        self.assertIn(51, req["IDX_I"])
        self.assertIn(58875, req["NSE_FNO"])
        self.assertNotIn(1145756, req.get("BSE_FNO", []))   # thin SENSEX future not needed

    def test_indices_in_their_own_block_with_index_options(self):
        self.cycle(NOW)
        top = self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        self.assertEqual({s.stock.symbol for s in top["INDEX"]}, {"NIFTY", "SENSEX"})
        self.assertEqual(len(top["LONG"]), 3)                         # stock slots untouched by indices
        self.assertTrue(all(not s.stock.is_index for s in top["LONG"]))
        sx = next(s for s in top["INDEX"] if s.stock.symbol == "SENSEX")
        self.assertEqual((sx.option["segment"], sx.option["instrument"]), ("BSE_FNO", "OPTIDX"))
        self.assertEqual(sx.option["lot"], 20)
        self.assertIn(("51", "IDX_I"), self.client.expiry_calls)
        # index_opt_min_dte=0: nearest available expiry is used (2025-12-02, 1 day away)
        self.assertIn(("51", "IDX_I", "2025-12-02"), self.client.chain_calls)
        self.assertIn(("0", "NSE_EQ", "2025-12-30"), self.client.chain_calls)   # stocks keep their own expiry
        self.assertEqual(sum(1 for c in self.client.expiry_calls if c == ("51", "IDX_I")), 1)   # cached
        j = json.loads((Path(self.tmp.name) / "live_state.json").read_text())
        self.assertEqual({p["symbol"] for p in j["INDEX"]}, {"NIFTY", "SENSEX"})
        self.assertEqual(next(p for p in j["INDEX"] if p["symbol"] == "SENSEX")["proxy"], "NIFTY")
        self.assertEqual({w["symbol"] for w in j["index_watch"]}, {"NIFTY", "SENSEX"})

    def test_sensex_option_premium_tracked_on_bse(self):
        self.cycle(NOW)
        self.cycle(NOW + pd.Timedelta(seconds=5), ltp=1007.5)
        sx = self.eng.active[("LONG", "SENSEX")]
        self.cycle(NOW + pd.Timedelta(seconds=10), ltp=1008.0, opt_ltp=sx.option["t1"] + 0.1)
        self.assertEqual(sx.status, "T1 HIT")
        self.assertIn(777, self.client.req[-1]["BSE_FNO"])

    def test_live_mood_breadth_excludes_indices(self):
        self.eng.ingest(self.data(), NOW)
        stocks_only = {k: v for k, v in self.eng.quotes.items() if not self.eng.by_sym[k].is_index}
        self.assertEqual(len(stocks_only), 4)
        m = live_mood(stocks_only, self.eng.idx_q, Config())
        self.assertAlmostEqual(m.adv_pct, 100.0)


class TrackerIndexTests(unittest.TestCase):
    def test_load_picks_includes_index_block(self):
        with tempfile.TemporaryDirectory() as d:
            j = {"asof": "2026-12-02 10:30:05", "LONG": [], "SHORT": [],
                 "INDEX": [{"symbol": "NIFTY", "side": "SHORT", "lot": 65,
                            "option": {"name": "08 Dec 2026 25600 PE", "entry": 100, "lot": 65,
                                       "segment": "NSE_FNO", "instrument": "OPTIDX"}}]}
            (Path(d) / "signals_20261202_103005.json").write_text(json.dumps(j))
            picks = load_picks(Path(d), TODAY)
        self.assertEqual(len(picks), 1)
        self.assertEqual((picks[0]["side"], picks[0]["symbol"]), ("SHORT", "NIFTY"))
        self.assertEqual(picks[0]["option"]["instrument"], "OPTIDX")


if __name__ == "__main__":
    unittest.main()

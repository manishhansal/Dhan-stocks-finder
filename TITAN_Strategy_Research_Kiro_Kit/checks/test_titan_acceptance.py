"""Regression checks for feat/only-titan 45affb9f.

Run these from the repository root. Failures describe gaps in the reviewed
checkout. All instruments and prices used here are synthetic. No live API
access, credentials or broker client are needed.
"""
from __future__ import annotations

import copy
import json
import os
import struct
import threading
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from quantedge import dashboard, titan_replay, titan_service
from quantedge.config import Config
from quantedge.dhan_client import IST
from quantedge.titan_backtest import _simulate_underlying_r, run_backtest
from quantedge.titan_engine import TitanSymbolEngine
from quantedge.titan_paper import TitanPaperBook, TitanPaperPosition
from quantedge.universe import FnoStock
from quantedge.ws_feed import DhanFeed

DAY = date(2026, 12, 3)


def stamp(hhmm):
    return pd.Timestamp(f"{DAY} {hhmm}", tz=IST)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    for k in ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture()
def cases():
    path = Path(os.environ.get("KIT") or "TITAN_Only_Kiro_Kit") / "replay" / "synthetic.json"
    assert path.is_file(), f"Required synthetic fixture missing at {path}"
    output = {}
    for rec in json.loads(path.read_text(encoding="utf-8")):
        name = rec["symbol"]
        eng = TitanSymbolEngine(name, name, rec["tick"])
        eng._fixture_lot = rec["lot"]
        for bar in rec["bars"]:
            eng.update(dict(zip(("open_epoch_ms", "open", "high", "low", "close", "volume"), bar)))
        setup = next(s for s in eng.setups if s.first_strict_time == stamp("09:55"))
        output[name] = eng, setup
    assert set(output) == {"ZYDUSLIFE", "PATANJALI"}
    return output


@pytest.mark.parametrize("name", ["ZYDUSLIFE", "PATANJALI"])
def test_break_below_point_one_atr_cannot_pass_quality(cases, name):
    engine, original = cases[name]
    s = copy.deepcopy(original)
    lag = 2 if name == "ZYDUSLIFE" else 1
    bar = engine._last_result
    s.signal_level = bar.close - s.side_int * .05 * s.atr
    fu = engine._check_followup(bar, s, lag, None, None)
    assert fu.raw_break and not fu.buffered
    assert fu.stage <= 3 and not fu.strict, f"Buffered break failed at stage {fu.stage}"


@pytest.mark.parametrize("side", [1, -1])
def test_adverse_excursion_measured_from_entry(side):
    result = _simulate_underlying_r(side, 100, 1, [dict(open=100, high=100.6, low=99.4, close=100)])
    assert result["mae_r"] == pytest.approx(0.5)


@pytest.mark.parametrize("skew_ms", [0, 1, 250, 1000])
def test_scheduler_handles_late_wakeup(tmp_path, skew_ms):
    now = [stamp("09:19:55")]
    calls = []

    class Clock(pd.Timestamp):
        @classmethod
        def now(cls, **kwargs):
            return now[0]

    def sleep(seconds):
        now[0] += pd.Timedelta(seconds=seconds, milliseconds=skew_ms)

    def scan(**kwargs):
        calls.append(kwargs["cutoff_ms"])
        now[0] += pd.Timedelta(milliseconds=30)
        assert len(calls) < 10
        return {}

    stub = SimpleNamespace(Timestamp=Clock, Timedelta=pd.Timedelta)
    stock = FnoStock("SAMPLE", "0", date(2026, 12, 29), 100, "123")
    with patch.object(titan_service, "pd", stub), \
         patch.object(titan_service, "TitanFeedManager"), \
         patch.object(titan_service.time, "sleep", side_effect=sleep), \
         patch.object(titan_replay, "run_live_titan_scan_with_registry", side_effect=scan):
        titan_service.run_titan_service(SimpleNamespace(), [stock], Config(), tmp_path,
                                        mode="review", until=stamp("09:30:50"))
    assert calls == [int(stamp(t).timestamp()*1000) for t in ["09:20", "09:25", "09:30"]]


def test_dhan_v2_full_packet_has_interleaved_depth():
    # DhanHQ Python SDK, Full packet type 8. Five levels of 20 bytes each.
    feed = DhanFeed("", "")
    depth = b"".join(struct.pack("<IIHHff", 500, 400, 5, 4, 100-i, 101+i) for i in range(5))
    raw = struct.pack("<BHBIfHIfIIIIIIffff100s", 8, 162, 1, 1333, 100.5,
                      1, 1740111111, 100., 1000, 200, 300, 100, 0, 0, 100, 98, 102, 96, depth)
    feed._handle_packet(raw)
    q = feed.snapshot()["NSE_EQ"]["1333"]
    assert (q.get("bid_price"), q.get("bid_qty"), q.get("ask_price"), q.get("ask_qty")) == (100,500,101,400)


def test_snapshot_cannot_change_after_publication():
    feed = DhanFeed("", "")
    feed._update("NSE_EQ", 123, {"last_price": 105.0})
    published = feed.snapshot()
    feed._update("NSE_EQ", 123, {"last_price": 106.0})
    assert published["NSE_EQ"]["123"]["last_price"] == 105.0


@pytest.fixture()
def http(tmp_path, cases):
    setups = [s for e, s in cases.values()]
    result = {"all_setups": setups, "setup_map": {}, "summary": {
        "asof": "2026-12-03 09:55", "session": str(DAY), "total_labels": 2,
        "breaks": 2, "stage_counts": {"6": 2}}}
    titan_replay.write_titan_state(result, tmp_path, "review")
    server = dashboard.make_server(host="127.0.0.1", port=0, out_dir=tmp_path)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    client = requests.Session()
    client.trust_env = False
    try:
        yield lambda **params: client.get(
            f"http://127.0.0.1:{server.server_port}/api/v1/titan",
            params=params, timeout=4)
    finally:
        client.close()
        server.shutdown()
        worker.join(4)
        server.server_close()


@pytest.mark.parametrize("params,n", [
    ({},2), ({"side":"BUY"},1), ({"symbol":"PATANJALI"},1),
    ({"session":str(DAY)},2), ({"stage_min":6},2)])
def test_titan_filters_over_actual_http(http, params, n):
    response = http(**params)
    assert response.status_code == 200
    assert len(response.json()["setups"]) == n


def test_http_asof_never_leaks_the_future(http):
    data = http(asof="2026-12-03 09:50").json()
    assert all(s["stage"] < 6 and not s.get("pass") for s in data["setups"])
    assert data["summary"]["stage_counts"].get("6", 0) == 0
    assert http(asof="bad").status_code == 400


def test_open_position_survives_restart(tmp_path):
    book = TitanPaperBook(tmp_path, DAY)
    pos = TitanPaperPosition("x", "SAMPLE", "123", "BUY", "CE", "456",
                             "2026-12-29", 100., 100, 1, 15., 15., stamp("10:15"),
                             12., 21., 300., 390.)
    book.open(pos)
    recovered = TitanPaperBook(tmp_path, DAY)
    assert recovered.is_consumed("x")
    assert recovered.open_count() == 1
    assert recovered.aggregate_open_risk_rs() == pytest.approx(390)


def test_yesterdays_loss_cannot_become_todays_loss(tmp_path):
    prior = {"event":"CLOSE","session":"2026-12-02","setup_id":"old","realized_pnl_rs":-5001}
    (tmp_path / "titan_paper_journal.jsonl").write_text(json.dumps(prior)+"\n")
    assert TitanPaperBook(tmp_path, DAY).daily_loss_rs() == 0


def test_history_is_chunked_and_empty_year_fails(tmp_path):
    client = Mock()
    client.intraday.return_value = pd.DataFrame()
    stock = FnoStock("SAMPLE", "0", date(2026, 12, 29), 100, "123")
    with patch("quantedge.titan_backtest.build_universe", return_value=[stock]), \
         patch("quantedge.nse_fno_universe.get_fo_universe_on_date", return_value={}):
        status = run_backtest(client, Config(), date(2025,12,19), date(2026,12,18), tmp_path)
    calls = client.intraday.call_args_list
    assert calls
    assert all(c.args[1:4] == ("NSE_EQ", "EQUITY", 5) for c in calls)
    assert all((c.args[5]-c.args[4]).total_seconds() <= 90*86400 for c in calls)
    assert status != 0


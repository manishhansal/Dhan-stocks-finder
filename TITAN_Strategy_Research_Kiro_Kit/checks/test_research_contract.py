"""Proposed acceptance cases against fa645351. Run at the repository root.
Synthetic data only. Adapt signatures when moving the cases to the repaired engine.
"""
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
import pandas as pd
import pytest
from quantedge import titan_backtest as bt

def record(gross, net, lot=100, outcome="time"):
    return dict(symbol="SAMPLE", session_date="2026-09-02", label_time="10:15",
                sim_gross_r=gross, sim_net_r=net, stock_eligible=True,
                stock_eligible_buffered=True, atr=1.0, lot=lot,
                sim_outcome=outcome, entry_price=100.0, quantity=10, stop_distance=1.)

def test_fee_adjusted_profit_factor():
    stats=bt._summary_stats([record(1,.85),record(-1,-1.15),record(.05,-.10)])
    # A gross winner can become a loser after costs. Use net values on both sides.
    assert stats.get("net_profit_factor",stats.get("profit_factor"))==pytest.approx(.68,abs=.005)

def test_stock_curve_is_independent_of_derivative_lots():
    a=bt._daily_equity([record(1,.85,lot=10)])
    b=bt._daily_equity([record(1,.85,lot=5000)])
    assert a==b

def test_stop_first_on_ambiguous_bar():
    result=bt._simulate_underlying_r(1,100,1,[dict(open=100,low=98,high=105,close=102)],dist=1)
    assert result["ambiguous"]==1 and result["gross_r"]==-1

def test_keep_time_exit():
    stats=bt._summary_stats([record(.5,.35)])
    assert stats["simulated_trades"]==1 and stats["avg_net_r"]==pytest.approx(.35)

def test_budget_sunday_included():
    d=date(2026,2,1)
    assert d in bt._session_calendar(d,d)

def test_republic_day_excluded():
    d=date(2026,1,26)
    assert d not in bt._session_calendar(d,d)

def test_reject_short_warmup():
    stock=SimpleNamespace(eq_security_id="AA",symbol="SAMPLE",tick=.05,lot_size=100)
    idx=pd.date_range("2026-01-02 09:15",periods=32,freq="5min",tz="Asia/Kolkata")
    bars=pd.DataFrame(dict(open=100.,high=101.,low=99.,close=100.,volume=4000),index=idx)
    # Supplying enough bars for the old 30-row check must not permit research yet.
    # Either bypass engine construction, record explicit insufficiency or raise ValueError.
    with patch.object(bt,'TitanSymbolEngine') as engine:
        engine.return_value.setups=[]
        try:
            res=bt._run_one_symbol(stock,bars,[idx[0].date()],min_bars=600)
        except ValueError:
            return
        if isinstance(res,dict) and res.get("status") in {"WARMUP","INSUFFICIENT_HISTORY"}:
            return
        assert not engine.called and res==[]

"""No Dhan authentication is needed. Run from the repository root with python -m pytest.
These tests target 38247430. Keep behavior when changing interfaces during repair.
"""
import json
import threading
from datetime import date
from pathlib import Path
from types import SimpleNamespace
import pandas as pd
import pytest
import requests
from quantedge import account_simulator as account, dashboard, scanner
from quantedge import research_strategies as research, titan_backtest as bt, walk_forward as wf

def test_offline_routes_before_auth(monkeypatch,tmp_path):
    for name in ('DHAN_ACCESS_TOKEN','DHAN_CLIENT_ID'):
        monkeypatch.delenv(name,raising=False)
    monkeypatch.setattr(scanner,'ENV_PATH',tmp_path/'.env')
    monkeypatch.setattr(scanner,'OUT_DIR',tmp_path)
    monkeypatch.setattr(scanner,'DhanClient',lambda *a,**kw:pytest.fail("Offline mode constructed a Dhan client"))
    routed=[]
    def fake(*args,**kwargs):
        routed.append(kwargs)
        return 0
    monkeypatch.setattr(research,'run_multi_strategy_backtest',fake)
    code=scanner.main(['--titan-backtest','--offline','--stock-only','--strategy','T0,T1','--from','2025-12-19','--to','2026-12-18'])
    assert code==0 and len(routed)==1, "Offline route never reached the comparison runner"

def test_exchange_calendar_dates():
    days=set(bt._session_calendar(date(2026,1,1),date(2026,3,31)))
    assert date(2026,2,1) in days
    assert date(2026,3,3) not in days and date(2026,3,25) in days

def test_mixed_72_and_75_bar_sessions():
    daily=[(100.,101.,99.,100.,1000.)]*75
    h=[daily]*13+[daily[:72]]
    rv,atr,upper,lower,*_=research.compute_rolling_features(h,daily[:72],100.,100.)
    assert len(rv)==len(upper)==len(lower)==72
    assert rv[0]==pytest.approx(1) and upper[5]==lower[5]==100

@pytest.mark.parametrize('symbol',['ZYDUSLIFE','PATANJALI'])
def test_raw_break_is_distinct_from_first_qualifying_close(symbol):
    # Deliberate narrow fixture test with a short prefix. Production requires full warm-up.
    data=json.loads(Path('TITAN_Only_Kiro_Kit/replay/synthetic.json').read_text())
    r=next(t for t in data if t['symbol']==symbol)
    df=pd.DataFrame(r['bars'],columns=['ts','open','high','low','close','volume'])
    df.index=pd.to_datetime(df.pop('ts'),unit='ms',utc=True).dt.tz_convert('Asia/Kolkata')
    stock=SimpleNamespace(symbol=symbol,eq_security_id=symbol,lot_size=r['lot'],tick_size=r['tick'])
    rec,=[s for s in bt._run_one_symbol(stock,df,[date(2026,12,3)],min_bars=1) if s['stock_eligible']]
    assert rec.get('confirmation')=='09:55', "Export the first stage-5 close, not the raw break"
    assert rec.get('label_bar')==rec['label_time']
    assert rec.get('unit_r',0)>0 and rec.get('confirmation_atr',0)>0

def test_confirmation_close_equals_next_open():
    # One accepted equity signal. A close at 09:55 permits a base fill at the 09:55 open.
    bars=[(100.,100.1,99.9,100.,1000.)]*75
    v=research.compute_vwap(bars)
    x=research.MultiStrategyRunner(['T1_30_PROTECTED'])
    x._run_titan_rules('ID','STOCK','2026-04-08',bars,v,1.,v*0+2.,2.,
        dict(confirmation='09:55',label_bar='09:40',unit_r=1.,side='BUY',confirmation_atr=1.,stock_eligible=True),None,0,len(bars))
    p,=x.finalize()['paths']
    assert (p['entry'],p['exit'])==('09:55','10:25')

def test_protected_exit_has_no_profit_target():
    a=[(100.,100.1,99.9,100.,1000.)]+[(104.,104.2,103.8,104.,1000.)]*6
    bp,idx,reason,_=research._simulate_path_underlying(1,a,0,1.,exit_style='flat30')
    assert idx==6 and bp==pytest.approx(400)

def test_orb_top_20_and_path_creation():
    runner=research.MultiStrategyRunner(['ORB'])
    dates=pd.bdate_range('2026-04-20',periods=17)
    dates=[d for d in dates if d.strftime('%Y-%m-%d')!='2026-05-01'][-16:]
    index=pd.DatetimeIndex([dt+pd.Timedelta(minutes=555+5*k) for dt in dates for k in range(75)],tz='Asia/Kolkata')
    df=pd.DataFrame(dict(open=100.,high=101.,low=99.,close=100.,volume=20000.),index=index)
    df.iloc[-74:]=[101.5,102.5,101.3,102.,20000.]
    for i in range(21):
        df.iloc[-75]=[100.,101.,99.,100.5,30000.+1000*i]
        runner.add_symbol(f'ID{i:02}',f'S{i:02}',df,[],[dates[-1].date()])
    p=runner.finalize()['paths']
    assert len(p)==20 and {e['isin'] for e in p}=={f'ID{i:02}' for i in range(1,21)}
    assert all(e['entry']=='09:25' for e in p)

def test_account_realizes_one_close_once():
    b=account.AccountBook()
    day=date(2026,4,8)
    b.daily_open(day)
    f=b.try_enter(dict(rule='T0',symbol='A',isin='ID1',date=str(day),side=1,
        entry_price=100.,entry='09:35',exit='11:50',unit_r=1.,gross_bp=-10.,reason='time'))
    assert f.quantity>0
    b.daily_close(day)
    assert b.equity_curve[-1]['equity_rs']==pytest.approx(50000+f.net_pnl_rs,abs=.01)

def test_plan_fingerprint_covers_windows_and_data():
    p=wf.ResearchPlan.load(Path('research-plan.json'))
    h=p.compute_version()
    p.embargo_days+=1
    assert p.compute_version()!=h
    h=p.compute_version()
    p.data_sha='alternative-input'
    assert p.compute_version()!=h

def test_nonempty_walk_forward():
    p=wf.ResearchPlan.load(Path('research-plan.json'))
    # Structural fixture only. No performance inference.
    days=pd.bdate_range('2024-01-01','2026-12-18')
    df=pd.DataFrame(dict(rule='T0',date=days,gross_bp=[-15. if i%2 else 22. for i in range(len(days))]))
    x=wf.WalkForwardEngine(p,df)
    result=x.run(date(2024,1,1),date(2026,12,18))
    assert result and all(z.n_obs>0 for z in result)

def test_research_real_http_empty(tmp_path):
    server=dashboard.make_server('127.0.0.1',0,tmp_path)
    th=threading.Thread(target=server.serve_forever,daemon=True)
    th.start()
    try:
        with requests.Session() as sess:
            sess.trust_env=False
            r=sess.get(f'http://127.0.0.1:{server.server_port}/api/v1/research',timeout=3)
            assert r.status_code==200 and 'RESEARCH_ONLY' in r.text
            assert isinstance(r.json(),dict)
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)

def test_no_early_exit_on_plain_bars():
    a=[(100.,100.1,99.9,100.,1000.)]*7
    bp,idx,reason,_=research._simulate_path_underlying(1,a,0,1.,exit_style='flat30')
    assert idx==6 and bp==0

def test_cash_brokerage_has_percentage_cap():
    # Dhan equity intraday tariff checked on 2026-12-21. No taxes in brokerage_rs.
    cm=account.DhanEquityCostModel(100.,100.,100)
    assert cm.brokerage_rs==pytest.approx(6.)

def test_missing_entry_price_cannot_create_fill():
    b=account.AccountBook()
    day=date(2026,4,8)
    b.daily_open(day)
    p=dict(rule='T0',symbol='A',isin='ID1',date=str(day),side=1,entry='09:35',
           exit='11:50',unit_r=1.,gross_bp=10.,reason='time')
    try:
        fill=b.try_enter(p)
    except ValueError:
        assert b.free_cash==50000.
        return
    assert fill.skipped and b.free_cash==50000.

def test_one_year_is_too_short_for_12_plus_3():
    plan=wf.ResearchPlan.load(Path('research-plan.json'))
    frame=pd.DataFrame([dict(rule='T0',date='2026-04-08',gross_bp=1.)])
    x=wf.WalkForwardEngine(plan,frame)
    assert not x.run(date(2025,12,19),date(2026,12,18))
    assert x.summary()['verdict']=='INSUFFICIENT_DATA'

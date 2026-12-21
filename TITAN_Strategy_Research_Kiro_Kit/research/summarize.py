"""Summarise derived signals and isolated stock paths. No portfolio or broker actions."""
from pathlib import Path
import datetime as dt
import json,os,collections,hashlib,math
import pandas as pd, numpy as np
root=Path(os.environ.get("TITAN_ARCHIVE", Path(__file__).resolve().parent))
input_dir=root/os.environ.get('TITAN_RESULTS','measured')
out=root/os.environ.get('TITAN_EVIDENCE','evidence')
out.mkdir(exist_ok=True)
calendar=json.loads((root/'calendar.json').read_text())
counts=collections.Counter();groups=[];quality=[]
for p in sorted(input_dir.glob("*.json")):
    d=json.loads(p.read_text())
    counts.update(d['counts']);groups.extend(d['rows']);quality+=d['quality']
def save(t,n):
    t.to_csv(out/(n+'.csv'),index=False,float_format='%.8f')
q=pd.DataFrame(quality,columns=['session','symbol','isin','received_bars','state'])
q=q.sort_values(['session','symbol'])
assert not q[['session','symbol']].duplicated().any()
coverage=pd.crosstab(q.session,q.state).reindex(sorted(calendar['sessions']),fill_value=0)
coverage['expected']=pd.Series(calendar['sessions'])
coverage['unmatched']=coverage.expected*2-coverage.sum(axis=1)
coverage['bars_used']=q.loc[q.state=='usable'].groupby('session').received_bars.sum().reindex(coverage.index,fill_value=0)
save(coverage.reset_index(),'daily_coverage')
save(q[q.state!='usable'],'excluded_sessions')
g=pd.DataFrame(groups)
g=g.sort_values(['session','confirmation','symbol','label_bar','cohort'])
g['month']=g.session.str[:7]
g['period']=np.where(g.session<'2026-09-19','first9','last3')
assert not g[['signal_id','cohort']].duplicated().any()
labels=g[g.cohort=='label']
assert len(labels)==counts['labels']
total_eligible=int(sum(calendar['sessions'].values()))
print('counts',counts)
print('coverage',len(q),total_eligible,int(coverage.bars_used.sum()),'ids',q['isin'].nunique(),q.symbol.nunique())
exclude=collections.Counter(q.state)
save(pd.DataFrame([{'measure':k,'count':int(v)} for k,v in counts.items()]),'funnel')
g['evaluated']=g.reason=='evaluated'
trades=g[g.cohort.isin(['stage5_as_written','stock_confirmed'])].copy()
trades['eligible']=trades.evaluated & trades.gross_bp.notna()
trades['overlap']=False
last={}
for row in trades[trades.eligible].itertuples():
    key=(row.cohort,row.isin,row.session)
    if last.get(key,'00:00')>=row.confirmation:trades.loc[row.Index,'overlap']=True
    else:last[key]=row.exitbar
trades['included']=trades.eligible & (~trades.overlap)
trades['net_bp_10']=trades.gross_bp-10
trades['delay_net_bp_10']=trades.delay_bp-10
trades['positive']=trades.net_bp_10>0
def pf(a):
    return float(a[a>0].sum()/(-a[a<0].sum())) if (a<0).any() else np.nan
def stats(t):
    a=t.net10_r
    b=t.net_bp_10
    return dict(n=len(t),symbols=t.symbol.nunique(),days=t.session.nunique(),net_wins=int((b>0).sum()),win_pct=100*(b>0).mean(),gross_bp=t.gross_bp.mean(),net_bp=b.mean(),median_net_bp=b.median(),avg_net_r=a.mean(),avg_gross_r=t.gross_r.mean(),worst_r=a.min(),net_pf_r=pf(a),delayed_net_bp=t.delay_net_bp_10.mean(),same_bar_conflicts=int(t.ambiguous.sum()))
def series(t):
    result=[]
    for attr in ['cohort','month','side','lag','period','tag']:
        cols=['cohort'] if attr=='cohort' else ['cohort',attr]
        for k,m in t.groupby(cols):
            result.append({'cohort':k[0],'by':attr,'value':(k[1] if len(k)>1 else 'all'),**stats(m)})
    return pd.DataFrame(result)
def daybootstrap(t):
    by=t.groupby('session').net_bp_10.agg(['sum','count'])
    rng=np.random.default_rng(20261221)
    j=rng.integers(0,len(by),size=(10000,len(by)))
    ratios=by['sum'].to_numpy()[j].sum(axis=1)/by['count'].to_numpy()[j].sum(axis=1)
    return np.quantile(ratios,[.025,.975]).round(4).tolist()
s=trades[trades.included]
res=series(s)
print(res.iloc[:2].round(3).to_string(index=False))
save(res,'stock_paths_summary')
save(trades.drop(columns=['entry','exit','unit_r','positive']),'stock_paths')
save(g[['signal_id','symbol','session','label_bar','side','score','cohort','lag','confirmation','stage','reason','bp15','bp30','bp60']],'scanner_events')
signed=[]
g['has_entry'] = g.reason.isin(['evaluated','missing_exit_volume'])
for (cohort,period),t in g.groupby(['cohort','has_entry']):
    if not period:continue
    for side in ('ALL','BUY','SELL'):
        z=t if side=='ALL' else t[t.side==side]
        for n in [15,30,60]:
            h=z['bp'+str(n)].dropna()
            signed.append(dict(cohort=cohort,side=side,minutes=n,n=len(h),gross_avg_bps=h.mean(),gross_median_bps=h.median(),positive_pct=100*(h>0).mean()))
save(pd.DataFrame(signed),'forward_returns')
save(pd.DataFrame([dict(cohort=c,round_trip_bp=b,n=len(t),net_mean_bp=(t.gross_bp-b).mean(),positive_pct=100*(t.gross_bp>b).mean(),delayed_net_mean_bp=(t.delay_bp-b).mean()) for c,t in s.groupby('cohort')for b in (0,5,10,20)]),'cost_sensitivity')
f=s[s.cohort=='stock_confirmed']
raw=s[s.cohort=='stage5_as_written']
print('held',stats(f[f.period=='last3']),'CI',daybootstrap(f))
print('timing/exits',dict(collections.Counter(trades.reason)),dict(collections.Counter(f.tag)),'overlap',int(trades.overlap.sum()))
print('price_basis_flags',counts['price_basis_flags'])
print(pd.DataFrame(signed).query("side=='ALL' and minutes==30").round(3).to_string(index=False))
print('retime',counts['s5_retimed'],'new',len(set(f.signal_id)-set(raw.signal_id)))
print('maxqual',f.groupby('session').size().max(), 'total bp10',f.net_bp_10.sum())
sums=dict(sha='fa645351fd28c2b3e162e99ea47ceeb8bb826331',first=calendar['start'],last=calendar['through'],expected_stock_sessions=total_eligible,calendar_sessions=len(calendar['sessions']),coverage=dict(exclude),counts=dict(counts),signals_checked=int(len(f)),bootstrap_95_pct_net_bp=daybootstrap(f),symbols=q.symbol.nunique(),isins=q['isin'].nunique(),warmup_bars=600,cost_round_trip_bp=10)
(out/'summary.json').write_text(json.dumps(sums,indent=2,allow_nan=False))


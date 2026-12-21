"""Post-hoc analysis prompted by the favorable mark at 30 minutes on T1.
Uses stock OHLCV only. Reports all tested variants at the chosen horizon.
"""
import json, os
from pathlib import Path
import numpy as np, pandas as pd

SRC=Path(os.environ['TITAN_RESULTS'])
DEST=Path(os.environ['TITAN_EVIDENCE'])
ROOT=Path(os.environ['TITAN_ARCHIVE'])
META=json.loads((ROOT/'calendar.json').read_text())['stocks']

def sim(bars, d, risk):
    entry=bars[0][0]
    assert min(x[4] for x in bars)>0 and len(bars)==7
    sl=entry-d*risk
    for o,h,l,c,v in bars[:6]:
        if d*(o-sl)<=0:return 1e4*d*(o/entry-1)
        if d*((l if d==1 else h)-sl)<=0:return -1e4*risk/entry
    return 1e4*d*(bars[6][0]/entry-1)

def horizon():
    x=pd.read_csv(DEST/'candidate_paths.csv')
    result=[]
    for isin,g in x[x.rule=='T1'].groupby('isin'):
        stock=json.loads((SRC/(isin+'.json')).read_text())
        distances={(r['session'],r['confirmation']):r['unit_r'] for r in stock['rows'] if r['cohort']=='stock_confirmed' and 'unit_r' in r}
        k=META[isin]['filekey']
        need=set(g.date)
        archive={}
        for f in (ROOT/'cash').glob(k+'_*.json'):
            for ts,o,h,l,c,v,*_ in json.loads(f.read_bytes())['data']['candles']:
                if ts[:10] in need:archive[ts[:10],ts[11:16]]=(o,h,l,c,v)
        for r in g.itertuples():
            risk=distances[r.date,r.entry]
            t=int(r.entry[:2])*60+int(r.entry[3:])
            a=[archive[r.date,f'{m//60:02}:{m%60:02}'] for m in range(t,t+40,5)]
            assert abs(r.fwd30_bp-r.side*1e4*(a[5][3]/a[0][0]-1))<1e-6
            result.append(dict(isin=isin,date=r.date,side=r.side,entry=r.entry,
                mark=r.fwd30_bp,open30=r.side*1e4*(a[6][0]/a[0][0]-1),
                protected30=sim(a[:7],r.side,risk),delay_protected30=sim(a[1:],r.side,risk)))
    t=pd.DataFrame(result)
    t.to_csv(DEST/'horizon_paths.csv',index=False,float_format='%.9f')
    rows=[]
    for col in ('mark','open30','protected30','delay_protected30'):
        net=t[col]-10
        by=net.groupby(t.date).agg(['sum','count'])
        j=np.random.default_rng(20261221).integers(0,len(by),size=(10000,len(by)))
        boot=by['sum'].to_numpy()[j].sum(1)/by['count'].to_numpy()[j].sum(1)
        a,b=np.quantile(boot,[.025,.975])
        rows.append(dict(test=col,n=len(t),gross=t[col].mean(),net10=net.mean(),net15=net.mean()-5,net20=net.mean()-10,ci_low=a,ci_high=b,win_pct=100*(net>0).mean(),first9=net[t.date<'2026-09-19'].mean(),last3=net[t.date>='2026-09-19'].mean()))
    f=pd.DataFrame(rows)
    print(f.round(3).to_string(index=False))
    f.to_csv(DEST/'horizon.csv',index=False,float_format='%.8f')
if __name__=='__main__':horizon()

"""Offline exploratory diagnostics for TITAN. No broker or network access.
See the Kiro master prompt for input schema, assumptions and restrictions.
"""
import os, json, csv
from pathlib import Path
from collections import defaultdict
import numpy as np
import pandas as pd
ROOT=Path(os.environ["TITAN_ARCHIVE"])
SRC=Path(os.environ["TITAN_RESULTS"])
DEST=Path(os.environ["TITAN_EVIDENCE"])
DEST.mkdir(exist_ok=True,parents=True)
CAL=json.loads((ROOT/"calendar.json").read_text())
DATES=sorted((set(CAL["sessions"]) | set(CAL["warmup"])) - {"2026-11-08"})
BARS=[f"{m//60:02}:{m%60:02}" for m in range(555,930,5)]
N=14
NO_ENTRY=57 # 14:00
END=71 # 15:10
def bps(d,entry,ex):
    return d*(ex/entry-1)*10000.
def eligible(symbol):
    m=CAL["stocks"][symbol]
    t=json.loads((SRC/(symbol+".json")).read_text())
    valid={row[0] for row in t["quality"] if row[-1]=="usable"}
    setups=defaultdict(list)
    for r in t['rows']:
        if r['cohort']=='stock_confirmed':setups[r['session']].append(r)
    days=defaultdict(dict)
    for p in sorted((ROOT/"cash").glob(m["filekey"]+"_*.json")):
        for ts,o,h,l,c,v,*_ in json.loads(p.read_bytes())["data"]["candles"]:
            if ts[11:16] in BARS and ts.endswith("+05:30"):
                assert ts[11:16] not in days[ts[:10]]
                days[ts[:10]][ts[11:16]]=(o,h,l,c,v)
    hist=[]
    for date in DATES:
        if date>max(m['membership']):break
        slots=BARS[:72] if '2026-08-03'<=date<'2026-12-07' and date in m['membership'] else BARS
        if any(k not in days[date] for k in slots):
            hist=[];continue
        a=np.array([days[date][k] for k in slots],float)
        if not (np.isfinite(a).all() and a[:,:4].min()>0 and a[:,4].min()>=0 and (a[:,1]>=np.max(a[:,[0,3]],axis=1)).all() and (a[:,2]<=np.min(a[:,[0,3]],axis=1)).all()):
            hist=[];continue
        if date in valid and len(hist)>=N:
            past=hist[-N:]
            x=np.asarray([b[:72] for b in past])
            v=x[:,:,4]
            o,h,l,c,vol=a.T
            prev=past[-1][-1,3]
            lo=np.array([b[:,2].min() for b in past]); hi=np.array([b[:,1].max() for b in past])
            pc=np.array([b[-1,3] for b in past[:-1]])
            tr=hi-lo
            tr[1:]=np.maximum.reduce([tr[1:],abs(hi[1:]-pc),abs(lo[1:]-pc)])
            # First TR in this rolling approximation uses the previous close if present.
            if len(hist)>N:
                p=hist[-N-1][-1,3];tr[0]=max(tr[0],abs(hi[0]-p),abs(lo[0]-p))
            atr=float(tr.mean())
            vol_mean=v.mean(0)
            rv=vol[:72]/np.where(vol_mean>0,vol_mean,np.inf)
            vv=vol.cumsum()
            vw=(((h+l+c)/3)*vol).cumsum()/np.where(vv>0,vv,np.nan)
            w=np.abs(x[:,:,3]/x[:,0:1,0]-1).mean(axis=0)
            ub=max(o[0],prev)*(1+w);lb=min(o[0],prev)*(1-w)
            yield date,dict(isin=symbol,sym=m['membership'][date][0],date=date,a=a,rv=rv,vw=vw,prev=prev,
                atr=atr,ub=ub,lb=lb,adv=np.mean([b[:,4].sum() for b in past]),setups=setups[date])
        hist.append(a)
        hist=hist[-N-1:]
def orb_side(z):
    a=z['a'];return int(np.sign(a[0,3]-a[0,0]))
def breakout(z,d):
    a=z['a'];level=a[0,1 if d>0 else 2]
    return next((j+1 for j in range(1,NO_ENTRY-1) if d*(a[j,3]-level)>0 and a[j,4]>0),None)
def noise_side(z,j):
    # j is the just-closed bar, session time indexed from 09:15
    c=z['a'][j,3]
    if c>z['ub'][j] and c>z['vw'][j]:return 1
    if c<z['lb'][j] and c<z['vw'][j]:return -1
    return 0
def native(z,d,k,style,dist):
    a=z['a'];entry=a[k,0]
    stop=entry-d*dist if dist else None
    for t in range(k,END+1):
        o,h,l,c,vol=a[t]
        if vol<=0:return None
        if t==END:return bps(d,entry,o),t,'flat'
        if stop is not None:
            if d*(o-stop)<=0:return bps(d,entry,o),t,'gap'
            if d*((l if d>0 else h)-stop)<=0:return bps(d,entry,stop),t,'stop'
        if style=='vwap' and d*(c-z['vw'][t])<=0:
            if a[t+1,4]<=0:return None
            return bps(d,entry,a[t+1,0]),t+1,'vwap'
        if style=='noise' and (t+1)%6==0 and noise_side(z,t)!=d:
            if a[t+1,4]<=0:return None
            return bps(d,entry,a[t+1,0]),t+1,'band'
def compare():
    byday=defaultdict(list); data=[];miss=defaultdict(int); after={};counts=[]
    for isin in sorted(CAL['stocks']):
        for date,z in eligible(isin):
            byday[date].append(z)
    def add(z,rule,d,k,style,dist=None,setup=None):
        a=z['a'];key=(rule,z['date'],z['isin'])
        if k>=NO_ENTRY or a[k,4]<=0:miss[(rule,'invalid_entry')]+=1;return
        if after.get(key,-1)>=k:miss[(rule,'overlap')]+=1;return
        if style=='base':
            if 'gross_bp' not in setup:miss[(rule,'exit_missing')]+=1;return
            x=setup['gross_bp'],BARS.index(setup['exitbar']),setup['tag']
            delay=setup.get('delay_bp',np.nan)
        else:
            x=native(z,d,k,style,dist)
            if not x:miss[(rule,'exit_missing')]+=1;return
            later=native(z,d,k+1,style,dist)
            delay=later[0] if later else np.nan
        after[key]=x[1]
        assert k<=x[1]<=END
        fwd=bps(d,a[k,0],a[k+5,3]) if a[k+5,4]>0 else np.nan
        data.append(dict(rule=rule,date=z['date'],symbol=z['sym'],isin=z['isin'],side=d,entry=BARS[k],exit=BARS[x[1]],reason=x[2],gross_bp=x[0],delay_bp=delay,fwd30_bp=fwd))
    for date,univ in sorted(byday.items()):
        rank=sorted([z for z in univ if z['adv']>=1e6 and z['rv'][0]>=1 and z['atr']/z['a'][0,0]>.01],key=lambda z:(-z['rv'][0],z['isin']))
        top={z['isin'] for z in rank[:20]}
        counts.append(dict(date=date,n=len(univ),ranked=len(rank),selected=len(top)))
        for z in univ:
            a=z['a'];oid=orb_side(z)
            hit=breakout(z,oid) if z['isin'] in top and oid else None
            if hit is not None:add(z,'ORB',oid,hit,'orb',.10*z['atr'])
            for k in range(6,NO_ENTRY,6):
                nd=noise_side(z,k-1)
                if nd and a[k-1,4]>0:
                    add(z,'BAND',nd,k,'noise');break
            for r in sorted(z['setups'],key=lambda r:r['confirmation']):
                d=1 if r['side']=='BUY' else -1
                if r['confirmation'] not in BARS or r['confirmation']>='14:00':continue
                k=BARS.index(r['confirmation']);i=BARS.index(r['label_bar'])
                assert k==i+r['lag']+1
                if 'unit_r' not in r:
                    miss[('TITAN','missing_D')]+=1;continue
                vol=z['rv'][i]>=1.5
                add(z,'T0',d,k,'base',setup=r)
                if vol:add(z,'T1',d,k,'base',setup=r)
                add(z,'T2',d,k,'vwap',r['unit_r'])
                if vol:add(z,'T12',d,k,'vwap',r['unit_r'])
                if hit is not None and hit<=k and d==oid:
                    add(z,'T_ORB',d,k,'base',setup=r)
    f=pd.DataFrame(data)
    assert not f.duplicated(['rule','date','isin','entry']).any()
    f.to_csv(DEST/'candidate_paths.csv',index=False,float_format='%.9f')
    pd.DataFrame(counts).to_csv(DEST/'comparison_coverage.csv',index=False)
    pd.DataFrame([{'rule':r,'reason':why,'n':n} for (r,why),n in miss.items()],columns=['rule','reason','n']).to_csv(DEST/'skips.csv',index=False)
    print('universe',len(counts),sum(r['n'] for r in counts),'skips',dict(miss))
    print('first date / last date',min(f.date),max(f.date))
    return f
def summary(f):
    rows=[]
    for rule,g in f.groupby('rule'):
        net=g.gross_bp-10
        day=g.groupby('date').gross_bp.agg(['sum','count'])
        rng=np.random.default_rng(20261221)
        j=rng.integers(0,len(day),size=(10000,len(day)))
        means=day['sum'].to_numpy()[j].sum(1)/day['count'].to_numpy()[j].sum(1)-10
        lo,hi=np.quantile(means,[.025,.975])
        rows.append(dict(rule=rule,n=len(g),days=len(day),positive_net_pct=100*(net>0).mean(),gross=g.gross_bp.mean(),net10=net.mean(),net15=net.mean()-5,net20=net.mean()-10,ci_low=lo,ci_high=hi,delay10=g.delay_bp.mean()-10,n_delay=g.delay_bp.count(),net30min=g.fwd30_bp.mean()-10,first9=net[g.date<'2026-09-19'].mean(),last3=net[g.date>='2026-09-19'].mean(),net_pf_bp=net[net>0].sum()/(-net[net<0].sum()) if (net<0).any() else np.nan))
    result=pd.DataFrame(rows)
    print(result.round(2).to_string(index=False))
    result.to_csv(DEST/'comparison.csv',index=False,float_format='%.8f')
if __name__=="__main__":
    summary(compare())

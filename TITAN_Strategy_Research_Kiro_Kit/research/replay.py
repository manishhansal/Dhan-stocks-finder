"""Cash-only empirical study for Dhan-stocks-finder fa645351.
Use the branch's unchanged Python signal engine. Use no option model or broker adapters.
The default input layout is documented in the master prompt.
"""
import collections, csv, datetime as dt, hashlib, json, math, os, sys, time, traceback
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
from quantedge.titan_engine import TitanSymbolEngine
ROOT=Path(os.environ.get("TITAN_ARCHIVE",Path(__file__).resolve().parent))
OUT=ROOT/os.environ.get('TITAN_RESULTS','measured')
OUT.mkdir(exist_ok=True)
CAL=json.loads((ROOT/'calendar.json').read_text())
SESS=sorted(set(CAL['warmup']+list(CAL['sessions']))-{'2026-11-08'})
INCLUDED=set(CAL['sessions'])-{'2026-11-08'}
MINUTES=tuple(f'{i//60:02d}:{i%60:02d}'for i in range(555,930,5))
FIRST_ALLOWED=555
NO_NEW=840
FLAT=910
EQ_CAP=600
def clock(i):
    t=555+5*i
    return f'{t//60:02d}:{t%60:02d}'
def signret(side,entry,exit):
    return (exit-entry)/entry*side*10000
def path(bars,idx,side,dist,atr):
    """Fill at the next stock opening tick proxy. Gap losses pass through.
    The stop used on bar k is based exclusively on prior closed bars."""
    entry=bars[idx][0]
    stop=entry-side*dist
    target=entry+side*2.5*dist
    high=entry
    hit=False
    both=0
    for j in range(idx,72):
        o,h,l,c,v=bars[j]
        good=h if side==1 else l
        bad=l if side==1 else h
        if v<=0:return None
        if j==71:
            exit,tag=o,'time'
            break
        if (o-stop)*side<=0:
            exit,tag=o,'gap_stop'
            break
        if (o-target)*side>=0:
            exit,tag=target,'target'
            break
        t=(good-target)*side>=0
        s=(bad-stop)*side<=0
        if s:
            both=int(t)
            exit,tag=stop,'trail' if hit else 'stop'
            break
        if t:
            exit,tag=target,'target'
            break
        if side*(good-high)>0:high=good
        if side*(high-entry)>=dist:
            hit=True
            cand=high-side*1.3*atr
            stop=side*max(side*stop,side*cand,side*entry)
    return dict(entry=entry,exit=exit,tag=tag,exitbar=clock(j),ambiguous=both,
        gross_bp=signret(side,entry,exit),unit_r=dist,gross_r=side*(exit-entry)/dist,
        net10_r=(side*(exit-entry)-entry*.001)/dist)
def cohort(setup,i,first,base,corrected,arr,ix,day,identity,side,symbol):
    result=[]
    for name,fu in [('label',None),('raw',first),('stage5_as_written',base),('stock_confirmed',corrected)]:
        if name!='label' and fu is None:continue
        j=i+(fu.lag if fu else 0)
        atr=fu.atr_now if fu else setup.atr
        dist=(fu.stop_distance if name in ('stage5_as_written','stock_confirmed') else 1.2*atr)
        row=dict(isin=identity,symbol=symbol,session=day,cohort=name,side=setup.side,
            label_bar=clock(i),confirmation=clock(j+1),lag=j-i,score=setup.score,stage=setup.stage,
            qualified_buffer=(int(fu.buffered) if fu and fu.stage>=3 else ''),
            signal_id=setup.setup_id,reason='late')
        result.append(row)
        ent=j+1
        if 555+ent*5>=NO_NEW:continue
        if arr[ent][4]<=0:
            row['reason']='no_entry_volume'
            continue
        row['reason']='evaluated'
        for h in (3,6,12):
            if ent+h<=71 and arr[ent+h-1][4]>0:
                row['bp'+str(h*5)]=signret(side,arr[ent][0],arr[ent+h-1][3])
        if name=='label' or name=='raw':continue
        if dist is None or dist<=0:raise ValueError('Missing stock stop')
        row["unit_r"]=dist
        res=path(arr,ent,side,dist,atr)
        if not res:
            row['reason']='missing_exit_volume'
            continue
        row.update(res)
        delayed=path(arr,ent+1,side,dist,atr)
        if delayed:row['delay_bp']=delayed['gross_bp']
    return result
def stock(isin):
    meta=CAL['stocks'][isin];active=meta['membership'];days=collections.defaultdict(dict)
    bad=set();dups=0
    rawfiles=sorted((ROOT/'cash').glob(meta['filekey']+'_*.json'))
    for p in rawfiles:
        for t,o,h,l,c,v,*_ in json.loads(p.read_text())['data']['candles']:
            d=t[:10];hm=t[11:16]
            if not '09:15'<=hm<'15:30' or d>'2026-12-18' or d<'2025-12-01':continue
            if '2026-08-03'<=d<'2026-12-07' and hm>='15:15' and d in active:continue
            if hm not in MINUTES or t[16:19]!=':00' or not t.endswith('+05:30') or not all(math.isfinite(x) for x in (o,h,l,c,v)) or min(o,h,l,c)<=0 or h<max(o,c) or l>min(o,c) or v<0:
                bad.add(d);continue
            if hm in days[d]:
                dups+=1
                if days[d][hm]!=(o,h,l,c,v):bad.add(d)
            days[d][hm]=(o,h,l,c,v)
    counts=collections.Counter();records=[];quality=[];eng=None
    for d in SESS:
        if d>max(active):break
        member=active.get(d)
        vals=days.get(d,{})
        slots=MINUTES[:72] if member and '2026-08-03'<=d<'2026-12-07' else MINUTES
        check='usable'
        if d in bad:check='invalid'
        elif len(vals)!=len(slots):check='partial' if vals else 'no_bars'
        elif not meta['ticks'].get(d):check='no_tick'
        elif eng is None or eng._bar_index<EQ_CAP:check='warming'
        if member:
            counts[check]+=1
            quality.append([d,member[0],isin,len(vals),check])
        if check not in ('usable','warming'):
            eng=None
            continue
        tick=meta['ticks'][d]
        if eng is None:eng=TitanSymbolEngine(isin,isin,tick)
        if member:eng.symbol=member[0]
        eng.tick=tick
        firstbar=eng._bar_index
        before=len(eng.setups)
        start=int(dt.datetime.fromisoformat(d+'T09:15:00+05:30').timestamp())*1000
        arr=[vals[k] for k in slots]
        ix=[]
        for i,(o,h,l,c,v) in enumerate(arr):
            snap=eng.update(dict(open_epoch_ms=start+300000*i,open=o,high=h,low=l,close=c,volume=v))
            ix.append(snap.entry_bar_index)
        if not member or check!='usable':continue
        side0=member[0]
        if abs(arr[-1][3]/member[2]-1)>.05:counts['price_basis_flags']+=1
        setups=eng.setups[before:]
        for setup in setups:
            i=(setup.label_bar_open_ms-start)//300000
            assert 0<=i<len(slots) and setup.session_date.isoformat()==d
            fs=[f for f in (setup.t1,setup.t2) if f is not None]
            for f in fs:assert f.bar_open_ms-setup.label_bar_open_ms==f.lag*300000
            first=next((f for f in fs if f.raw_break),None)
            base=next((f for f in fs if f.stage>=5),None)
            def same(f):return ix[i+f.lag]==firstbar+i
            corrected=next((f for f in fs if f.stage>=5 and f.buffered and same(f)),None)
            counts['labels']+=1
            for st in range(1,6):counts['s'+str(st)]+=int(setup.stage>=st)
            counts['s4_unbuffered']+=int(any(f.stage>=4 and not f.buffered for f in fs))
            if base:
                counts['s5_unbuffered']+=int(not base.buffered)
                counts['s5_wrong_entry']+=int(not same(base))
                counts['s5_retimed']+=int(corrected is not None and corrected.lag!=base.lag)
            if corrected:counts['qualified']+=1
            records+=cohort(setup,i,first,base,corrected,arr,ix,d,isin,setup.side_int,side0)
    if '2026-11-08' in active:
        quality.append(['2026-11-08',active['2026-11-08'][0],isin,len(days.get('2026-11-08',{})),'special'])
        counts['special']+=1
    counts['duplicates']=dups
    save=OUT/(isin+'.json')
    tmp=save.with_suffix('.tmp')
    tmp.write_text(json.dumps({'id':isin,'counts':counts,'quality':quality,'rows':records},allow_nan=False,separators=(',',':')))
    tmp.replace(save)
    return (isin,dict(counts))
def run(keys,workers=4):
    t=time.time()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for n,(s,c) in enumerate(pool.map(stock,keys),1):
            if n%10==0 or n==len(keys):print(n,s,c,round(time.time()-t,1),flush=True)
if __name__=='__main__':
    keys=sorted(CAL['stocks'])
    if len(sys.argv)>1:
        names=sys.argv[1:]
        keys=[k for k in keys if k in names or CAL['stocks'][k]['filekey'] in names]
    run(keys)


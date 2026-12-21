"""Join daily exchange membership metadata to cash master identities. Offline only."""
import json, collections, pathlib, sys, datetime as dt, csv
from pathlib import Path
ROOT=Path(__file__).resolve().parent
FIRST='2025-12-19'
LAST='2026-12-18'
def ticks(p):
    return .01 if p<250 else .05 if p<=1000 else .10 if p<=5000 else .50 if p<=10000 else 1.0 if p<=20000 else 5.0
def make():
    sessions={p.stem:json.loads(p.read_text()) for p in sorted((ROOT/'members').glob('*.json'))}
    cm={p.stem:p for p in sorted((ROOT/'cm').glob('*.json'))}
    source={x['isin']:s for s,x in json.loads((ROOT/'universe.json').read_text()).items()}
    missing=[];all_days={};mapping=collections.defaultdict(dict)
    for d,z in sessions.items():
        if d not in cm:
            missing.append((d,'MISSING_EQUITY_DAILY_FILE',len(z)))
            continue
        m=json.loads(cm[d].read_text())
        for symbol in z:
            if symbol not in m:
                missing.append((d,symbol,1))
                continue
            isin,idcode,*_=m[symbol]
            if not isin or d in mapping[isin]:raise ValueError((isin,symbol,d))
            mapping[isin][d]=[symbol,idcode]
    ref={};last={};month='';ym={};snapshot={}
    for d,p in cm.items():
        m=json.loads(p.read_text())
        if month!=d[:7]:
            ref=last.copy()
            month=d[:7]
        daily={v[0]:v for v in m.values() if v[0]}
        for isin in mapping:
            if isin in daily:
                v=daily[isin]
                prev=ref.get(isin,float(v[3]))
                if prev>0:ym.setdefault(isin,{})[d]=ticks(prev)
                last[isin]=float(v[2])
            if d in mapping[isin]:mapping[isin][d].append(float(daily[isin][2]))
    for isin,mem in mapping.items():
        snapshot[isin]={'filekey':source.get(isin,isin),'membership':mem,'ticks':ym.get(isin,{})}
    counts={s:len(m) for s,m in sessions.items()}
    z={'start':FIRST,'through':LAST,'sessions':counts,'missing':missing,'stocks':snapshot,'warmup':sorted(d for d in cm if '2025-12-01'<=d<FIRST)}
    (ROOT/'calendar.json').write_text(json.dumps(z))
    print('sessions',len(sessions),sum(counts.values()),'stock ids',len(snapshot),'missing',missing[:8],'missing count',len(missing))
    print('extra ISINs',[(k,list(v['membership'].values())[0][0]) for k,v in snapshot.items() if v['filekey']==k])
    print('multi-name',[(k,set(m[0] for m in v['membership'].values()))for k,v in snapshot.items() if len(set(m[0] for m in v['membership'].values()))>1])
if __name__=='__main__':make()


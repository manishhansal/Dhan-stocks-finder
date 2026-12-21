"""Verify the included research tables, with Python 3.11+ and no network.
This is an independent arithmetic check. It cannot certify vendor data or fills.
"""
from pathlib import Path
import csv, json, math, collections, statistics, datetime
E=Path(__file__).resolve().parents[1]/'evidence'
def read(name):
    with (E/(name+'.csv')).open(encoding='utf-8',newline='') as f:
        yield from csv.DictReader(f)
def agree(a,b):
    assert math.isclose(float(a),float(b),abs_tol=1e-6),(a,b)
def mins(hm):
    h,m=map(int,hm.split(':'))
    return h*60+m
s=json.loads((E/'summary.json').read_text())
assert s['sha']=='fa645351fd28c2b3e162e99ea47ceeb8bb826331'
days=list(read('daily_coverage'))
membership=collections.Counter(t['day'] for t in read('membership'))
assert len(days)==s['calendar_sessions']==len(membership)
assert sum(membership.values())==s['expected_stock_sessions']
for d in days:
    day=d['session']
    assert int(d['expected'])==membership[day] and int(d['unmatched'])==0
    assert int(d['bars_used'])==int(d['usable'])*(72 if '2026-08-03'<=day<'2026-12-07' else 75)
assert sum(int(d['bars_used']) for d in days)==3823191
assert len(list(read('excluded_sessions')))+s['counts']['usable']==sum(membership.values())
assert '2026-02-01' in membership and '2026-01-26' not in membership
seen=set()
cohorts=collections.Counter()
for r in read('scanner_events'):
    event=(r['cohort'],r['signal_id'])
    assert event not in seen
    seen.add(event)
    cohorts[r['cohort']]+=1
    assert mins(r['confirmation'])-mins(r['label_bar'])==5*(1+int(r['lag']))
    if r['cohort']=='stock_confirmed':assert int(r['lag']) in (1,2)
assert cohorts['label']==s['counts']['labels'] and cohorts['raw']==s['counts']['s1']
assert cohorts['stock_confirmed']==s['counts']['qualified']
base={}
for r in read('stock_paths'):
    if r['cohort']=='stock_confirmed' and r['included']=='True':
        assert (r['cohort'],r['signal_id']) in seen and float(r['qualified_buffer'])==1
        base[(r['session'],r['isin'],r['confirmation'])]=float(r['gross_bp'])
assert len(base)==s['signals_checked']
data=collections.defaultdict(dict)
for r in read('candidate_paths'):
    key=(r['date'],r['isin'],r['entry'])
    assert '09:15'<=r['entry']<'14:00' and r['entry']<=r['exit']<='15:10'
    assert key not in data[r['rule']]
    data[r['rule']][key]=r
assert set(data['T0'])==set(base)
assert set(data['T1'])==set(data['T12'])<=set(base)
assert set(data['T_ORB'])<=set(base)
assert set(data['T2'])==set(base)
for key,row in data['T0'].items():agree(base[key],row['gross_bp'])
for r in read('comparison'):
    group=data[r['rule']]
    g=[float(t['gross_bp']) for t in group.values()]
    assert len(g)==int(r['n']) and len({i[0] for i in group})==int(r['days'])
    agree(statistics.mean(g),r['gross'])
    for c in (10,15,20):agree(statistics.mean(g)-c,r['net'+str(c)])
    agree(statistics.mean(float(t['delay_bp']) for t in group.values())-10,r['delay10'])
    agree(statistics.mean(float(t['fwd30_bp']) for t in group.values())-10,r['net30min'])
    agree(100*sum(x>10 for x in g)/len(g),r['positive_net_pct'])
    agree(sum(max(x-10,0) for x in g)/sum(max(10-x,0) for x in g),r['net_pf_bp'])
    print(r['rule'],len(g),'mean at 10 bps',round(statistics.mean(g)-10,3))
h=list(read('horizon_paths'))
assert {(r['date'],r['isin'],r['entry']) for r in h}==set(data['T1'])
for r in read('horizon'):
    g=[float(t[r['test']]) for t in h]
    agree(statistics.mean(g)-10,r['net10'])
    agree(statistics.mean(g)-15,r['net15'])
print('PASS. Calendar, timing, stock paths, costs, daily membership and follow-up tests reconcile.')

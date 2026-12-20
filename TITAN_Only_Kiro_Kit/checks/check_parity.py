"""Check exports from QuantEdge against frozen TITAN 18 Dec 2026 10:15 IST observations.
Only the standard library is needed. This compares results. It never runs a strategy.
"""
import argparse
import collections
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETUPS = HERE.parent / 'replay' / 'expected_setups.jsonl'
BARS = HERE / 'reference_bars.jsonl'


def load(path):
    with path.open(encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def index(rows, keys):
    by_key = {}
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError(f'Row {number} must be a JSON object')
        key = tuple(row[k] for k in keys)
        if key in by_key:
            raise ValueError(f'Duplicate key {key}')
        by_key[key] = row
    return by_key


def equal(x, y):
    if isinstance(x, bool) or isinstance(y, bool):
        return x is y
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return math.isfinite(y) and math.isclose(x, y, abs_tol=1e-6, rel_tol=1e-9)
    if isinstance(x, list) and isinstance(y, list):
        return sorted(x) == sorted(y)
    return x == y


def compare(rows, golden, trace=False):
    keys = ('symbol', 't') if trace else ('symbol', 't', 'side')
    ref, got = index(golden, keys), index(rows, keys)
    missing, extra = ref.keys() - got.keys(), got.keys() - ref.keys()
    errors = [f'missing {k}' for k in sorted(missing)]
    errors += [f'extra {k}' for k in sorted(extra)]

    def fields(a, b, names, label):
        for k in names:
            if k not in b or not equal(a[k], b[k]):
                errors.append(f'{label} {k} expected {a[k]!r}, found {b.get(k, "<absent>")!r}')

    for key in sorted(ref.keys() & got.keys()):
        a, b = ref[key], got[key]
        if trace:
            fields(a, b, a.keys(), key)
            continue
        fields(a, b, ('ct','score','level','atr','rvol','distance','pressure','signalFail',
                      'target','stage','break','pass'), key)
        t1 = index(a['test'], ('lag',))
        t2 = index(b['test'], ('lag',))
        if t1.keys() != t2.keys():
            errors.append(f'{key} wrong follow-up window')
        for lag in sorted(t1.keys() & t2.keys()):
            x, y = t1[lag], t2[lag]
            required = ['ct','px','raw','buffered','stage','strict']
            # Only require details actually reached by the corresponding gate.
            if x['stage'] >= 2:
                required.append('stateFail')
            if x['stage'] >= 3:
                required.extend(['atr','adx','direction','rvol','distance','location','followFail'])
            if x['stage'] >= 4:
                required.extend(['roomFail','rr','stop'])
            if x['stage'] >= 5:
                required.extend(['riskFail','loss'])
            fields(x, y, required, f'{key} T+{lag[0]}')
    return errors


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--actual', type=Path, help='Strategy setup JSONL, one row per distinct strong setup')
    p.add_argument('--bars', type=Path, help='Optional 2,616 cash-stock feature rows, one per bar')
    p.add_argument('--self-test', action='store_true', help='Test this comparator only')
    opt = p.parse_args()
    if not opt.self_test and not opt.actual:
        p.error('provide --actual, or --self-test to test the checker')
    exp = load(SETUPS)
    if opt.self_test:
        import copy
        def require(test):
            if not test:
                raise AssertionError('Checker self-test failed')
        require(len(exp) == 111 and len(load(BARS)) == 2616)
        require(not compare(exp,exp) and not compare(load(BARS),load(BARS),True))
        require(bool(compare(exp[1:],exp)))
        bad = copy.deepcopy(exp)
        next(r for r in bad if r['symbol']=='WAAREEENER' and r['t']=='09:30')['t']='09:20'
        require(len(compare(bad,exp)) == 2)
        bad = copy.deepcopy(exp)
        next(r for r in bad if r['symbol']=='PREMIERENE')['test'][1]['loss'] += 1
        require(bool(compare(bad,exp)))
        try:
            compare(exp + [exp[0]],exp)
        except ValueError:
            pass
        else:
            raise AssertionError('Duplicate went undetected')
        print('Self-test passed. Only the checker and fixtures were tested.')
        if opt.actual is None:
            return 0
    if opt.actual.samefile(SETUPS) or (opt.bars and opt.bars.samefile(BARS)):
        raise ValueError('Use an independent engine export, not the expected file.')
    got = load(opt.actual)
    mismatches = compare(got,exp)
    print('Actual labels',len(got),'cumulative stages 1..6',
          [sum(x['stage']>=k for x in got) for k in range(1,7)])
    if opt.bars:
        mismatches += compare(load(opt.bars),load(BARS),True)
    for line in mismatches[:60]:
        print(line)
    print('Mismatches',len(mismatches),'bar trace checked',bool(opt.bars))
    return int(bool(mismatches))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, KeyError, TypeError, ValueError) as e:
        print(f'Invalid input: {e}',file=sys.stderr)
        sys.exit(2)

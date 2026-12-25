#!/usr/bin/env python3
"""Daily Supabase security-advisor check for every project in config.json.

Fails (exit 1, text in --report) on any ERROR finding, on a WARN total above advisor-baseline.json, and when a project
could not be checked at all. INFO findings are ignored. Usage: advisor_check.py [--report FILE]"""
import argparse, collections, sys

import supabase_api as api


def tally(lints):
    """{level: Counter(name)}. The API lists one entry per finding; a grouped entry carries `count`."""
    out = collections.defaultdict(collections.Counter)
    for x in lints:
        out[str(x['level']).upper()][x['name']] += int(x.get('count', 1))
    return out


def judge(project, lints, base):
    """(problems, notes) for one project."""
    if not lints and base['warn_total']:
        return ['%s: the advisor returned no findings at all, but the baseline has %d WARN. Check the API; if it is '
                'really clean, set the baseline to 0.' % (project, base['warn_total'])], []
    t, problems, notes = tally(lints), [], []
    errors, warns = t['ERROR'], t['WARN']
    if errors:
        problems.append('%s: %d ERROR finding(s): %s' % (project, sum(errors.values()), names(errors)))
    total = sum(warns.values())
    if total > base['warn_total']:
        up = {n: c - base['warn_by_name'].get(n, 0) for n, c in warns.items() if c > base['warn_by_name'].get(n, 0)}
        problems.append('%s: WARN went up from %d to %d. New: %s' % (project, base['warn_total'], total, names(up)))
    elif total < base['warn_total']:
        notes.append('%s: WARN is down from %d to %d, lower advisor-baseline.json' % (project, base['warn_total'], total))
    notes.append('%s: ERROR %d, WARN %d (baseline %d)' % (project, sum(errors.values()), total, base['warn_total']))
    return problems, notes


def names(counts):
    return ', '.join('%s x%d' % (n, c) for n, c in sorted(counts.items(), key=lambda x: (-x[1], x[0])))


def run(client, projects, baseline):
    problems, notes = [], []
    for name, p in projects.items():
        try:
            bad, ok = judge(name, client.security_lints(p['ref']), baseline[name])
        except (api.ApiError, KeyError) as e:
            bad, ok = ['%s: not checked. %s' % (name, e if isinstance(e, api.ApiError) else 'no baseline for it')], []
        problems += bad
        notes += ok
    return problems, notes


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--report')
    a = ap.parse_args(argv)
    cfg = api.load('config.json')
    try:
        client = api.Client(api.token_from_env(), cfg['api']['max_rpm'], cfg['api']['tries'])
        problems, notes = run(client, cfg['projects'], api.load('advisor-baseline.json'))
    except api.ApiError as e:
        problems, notes = [str(e)], []
    for n in notes:
        print(n)
    for p in problems:
        print('::error::' + p)
    if a.report and problems:
        with open(a.report, 'w', encoding='utf-8') as f:
            f.write('\n\n'.join(problems))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())

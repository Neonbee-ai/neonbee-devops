#!/usr/bin/env python3
"""The one reader of ci/policy.json, the single source for every CI/AutoQA lifecycle, time and cost value.

nbci.py, nbci_logic.py, nbci_guard.py and nbci_aqa.py take those values from here only: no env var, instance
metadata or code default overrides them (the out-of-git overrides were why fixes kept silently reverting).
The controller role (env NBCI_ROLE, identity not a knob) picks its overrides from policy `roles.<role>` and its
budget from `budget.sub_budgets.<role>`. A missing or malformed policy is a hard error: the controller must not
run on guessed values."""
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.normpath(os.path.join(HERE, '..', '..', 'ci', 'policy.json'))


def _dig(d, dotted):
    for k in dotted.split('.'):
        d = d[k]
    return d


def _put(d, dotted, v):
    ks = dotted.split('.')
    for k in ks[:-1]:
        d = d.setdefault(k, {})
    d[ks[-1]] = v


def load(path=PATH, role='main'):
    """Policy dict with `roles.<role>` overrides and `budget.sub_budgets.<role>` applied."""
    with open(path) as f:
        p = json.load(f)
    for k, v in p.get('roles', {}).get(role, {}).items():
        if not k.startswith('_'):
            _dig(p, k)          # KeyError: a role may only override a key that exists
            _put(p, k, v)
    sub = p['budget'].get('sub_budgets', {}).get(role)
    if sub:
        p['budget'] = dict(p['budget'], daily_usd=sub['daily_usd'], daily_vm_min=sub['daily_vm_min'])
    return p


ROLE = os.environ.get('NBCI_ROLE', 'main')
POLICY = load(role=ROLE)


def get(dotted, policy=None):
    return _dig(POLICY if policy is None else policy, dotted)

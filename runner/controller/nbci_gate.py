#!/usr/bin/env python3
"""Phase 6 central PR gate: the nbci App turns a pull_request event into a workflow_dispatch of the central gate.yml,
which reports a check run (policy gate.check_name) on the PR head sha. The merge paths then refuse a gated repo's PR
unless that check is success on the exact head sha.

Every value comes from ci/policy.json `gate` (via nbci_policy). Pure functions (tested in tests/test_nbci_gate.py) plus a
small CLI used by .github/workflows/gate.yml:
  validate REPO PR SHA          -> exit 1 on an input that is not the exact expected shape
  check-body start SHA URL      -> JSON body to create the in_progress check run
  check-body done CONCL URL     -> JSON body to complete it (CONCL success|failure|cancelled)
  conclusion UNIT SECURITY BUILD-> success only when all three job results are 'success'
Shared helpers (name/sha regexes, dedupe) come from nbci_deploy so the two hooks cannot drift."""
import json, os, sys

import nbci_deploy as D


def _gate(policy):
    return policy['gate']


def gated(policy, repo):
    """True when the repo's merges need the central gate (policy gate.central_pilot)."""
    return repo in _gate(policy)['central_pilot']


def validate_inputs(repo, pr, sha):
    """Dispatch inputs reach shell and checkout: refuse anything but the exact expected shapes. Returns error list."""
    errs = []
    if not D.RE_REPO.match(repo or '') or repo in ('.', '..'):
        errs.append('repo')
    if not str(pr).isdigit() or int(pr) < 1:
        errs.append('pr')
    if not D.RE_SHA.match(sha or ''):
        errs.append('sha')
    return errs


def plan(ev, policy):
    """The dispatch for one pull_request event, or None. `ev` is a GitHub pull_request payload (+ `_repo`).
    Fork PRs are refused: their head sha is not in the base repo and their code must never meet an app token."""
    g = _gate(policy)
    repo = ev.get('_repo') or (ev.get('repository') or {}).get('name', '')
    pr = ev.get('pull_request') or {}
    sha = (pr.get('head') or {}).get('sha') or ''
    if repo not in g['central_pilot'] or ev.get('action') not in g['actions']:
        return None
    if (pr.get('base') or {}).get('ref') not in g['base_branches']:
        return None
    head_repo, base_repo = (pr.get('head') or {}).get('repo') or {}, (pr.get('base') or {}).get('repo') or {}
    if not head_repo.get('full_name') or head_repo.get('full_name') != base_repo.get('full_name'):
        return None
    n = pr.get('number') or ev.get('number')
    if validate_inputs(repo, n, sha):
        return None
    return {'repo': repo, 'pr': int(n), 'sha': sha}


def dispatch_request(pl, policy):
    """(api path, body) for the workflow_dispatch of the central gate at the canary ref."""
    g = _gate(policy)
    path = 'repos/%s/actions/workflows/%s/dispatches' % (policy['deploy']['devops_repo'], g['central_workflow'])
    return path, {'ref': g['central_ref'], 'inputs': {'repo': pl['repo'], 'pr': str(pl['pr']), 'sha': pl['sha']}}


def key_of(pl):
    return '%s@%s@%s' % (pl['repo'], pl['pr'], pl['sha'])


def fresh(seen, pl, now, window_s):
    """Webhook redelivery guard: True once per (repo, pr, sha) inside window_s. Mutates and prunes `seen`."""
    for k in [k for k, t in seen.items() if now - t >= window_s]:
        del seen[k]
    if key_of(pl) in seen:
        return False
    seen[key_of(pl)] = now
    return True


def handle_prs(gh, events, policy, seen, now, dry, log):
    """Dispatch the central gate for each pilot PR event. Never raises (a failed dispatch must not stall the controller;
    the PR just stays without nb-gate and cannot merge until the next event). Returns the plans acted on."""
    done = []
    for ev in events:
        try:
            pl = plan(ev, policy)
            if not pl or not fresh(seen, pl, now, _gate(policy)['dedupe_s']):
                continue
            path, body = dispatch_request(pl, policy)
            if dry:
                log('DRY central gate', pl, '->', path, body['ref'])
            else:
                try:
                    gh(path, 'POST', body)
                    log('central gate dispatched', pl)
                except Exception as e:
                    log('central gate dispatch failed', pl, e)
                    seen.pop(key_of(pl), None)          # a retry may dispatch it again
                    continue
            done.append(pl)
        except Exception as e:
            log('central gate event skipped', e)
    return done


# ── check run ───────────────────────────────────────────────────────────────────────────────────────
def check_start_body(policy, sha, url):
    return {'name': _gate(policy)['check_name'], 'head_sha': sha, 'status': 'in_progress', 'details_url': url,
            'output': {'title': 'Central gate running', 'summary': 'install, unit tests || security, build: %s' % url}}


def check_done_body(conclusion, url):
    if conclusion not in ('success', 'failure', 'cancelled'):
        conclusion = 'failure'
    return {'status': 'completed', 'conclusion': conclusion, 'details_url': url,
            'output': {'title': 'Central gate %s' % conclusion, 'summary': 'Run: %s' % url}}


def conclusion(*results):
    """success only when every job result is 'success'; a cancelled run is 'cancelled', anything else 'failure'."""
    if results and all(r == 'success' for r in results):
        return 'success'
    return 'cancelled' if 'failure' not in results and 'cancelled' in results else 'failure'


# ── merge requirement ───────────────────────────────────────────────────────────────────────────────
def run_state(check_runs, sha, policy):
    """'success' | 'pending' | 'failure' | 'missing' for the gate check on exactly `sha` (latest run of that name wins).
    A check run carrying another head_sha (stale) never counts."""
    name = _gate(policy)['check_name']
    mine = [c for c in check_runs if c.get('name') == name and c.get('head_sha', sha) == sha]
    if not mine:
        return 'missing'
    c = max(mine, key=lambda c: c.get('id', 0))
    if c.get('status') != 'completed':
        return 'pending'
    return 'success' if c.get('conclusion') == 'success' else 'failure'


def rollup_state(rollup, policy):
    """Same verdict from a `gh pr view` statusCheckRollup (which is already the PR head commit's)."""
    name = _gate(policy)['check_name']
    mine = [c for c in rollup or [] if c.get('name') == name]
    if not mine:
        return 'missing'
    c = mine[-1]
    if c.get('status') != 'COMPLETED':
        return 'pending'
    return 'success' if c.get('conclusion') == 'SUCCESS' else 'failure'


def merge_ok(repo, state, policy):
    """(ok, why). Gated repos need the gate success; every other repo is unchanged."""
    if not gated(policy, repo) or state == 'success':
        return True, ''
    return False, '%s %s on the head sha' % (_gate(policy)['check_name'], state)


def train_guard(act, repo, check_runs, sha, policy):
    """nb_release train action filtered by the gate: a 'merge' without gate success becomes 'wait' (a failed gate is
    already a red check -> eject upstream)."""
    if act != 'merge':
        return act
    return 'merge' if merge_ok(repo, run_state(check_runs, sha, policy), policy)[0] else 'wait'


def main(argv):
    import nbci_policy
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'validate':
        errs = validate_inputs(argv[2], argv[3], argv[4])
        if errs:
            print('invalid dispatch input: %s' % ', '.join(errs), file=sys.stderr)
            return 1
    elif cmd == 'check-body':
        if argv[2] == 'start':
            print(json.dumps(check_start_body(nbci_policy.POLICY, argv[3], argv[4])))
        else:
            print(json.dumps(check_done_body(argv[3], argv[4])))
    elif cmd == 'conclusion':
        print(conclusion(*argv[2:]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv))

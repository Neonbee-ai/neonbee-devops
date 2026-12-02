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


def handle_prs(gh, events, policy, seen, now, dry, log, pending=None):
    """Dispatch the central gate for each pilot PR event. Never raises (a failed dispatch must not stall the controller).
    Every planned PR is recorded in `pending` (controller state, persisted) BEFORE the dispatch, so a lost or failed
    dispatch is found again by sweep(). Returns the plans acted on."""
    done = []
    for ev in events:
        try:
            pl = plan(ev, policy)
            if not pl or not fresh(seen, pl, now, _gate(policy)['dedupe_s']):
                continue
            if pending is not None:
                pending['%s#%s' % (pl['repo'], pl['pr'])] = dict(pl, first=now, dispatched=None, redispatched=False)
            if _dispatch(gh, pl, policy, dry, log):
                if pending is not None:
                    pending['%s#%s' % (pl['repo'], pl['pr'])]['dispatched'] = now
                done.append(pl)
            else:
                seen.pop(key_of(pl), None)          # a retry may dispatch it again
        except Exception as e:
            log('central gate event skipped', e)
    return done


def _dispatch(gh, pl, policy, dry, log):
    path, body = dispatch_request(pl, policy)
    if dry:
        log('DRY central gate', pl, '->', path, body['ref'])
        return True
    try:
        gh(path, 'POST', body)
        log('central gate dispatched', pl)
        return True
    except Exception as e:
        log('central gate dispatch failed', pl, e)
        return False


def sweep(gh, pending, policy, now, dry, log, alert, env=None):
    """Lost-dispatch recovery over the persisted `pending` PRs. After redispatch_after_s without a nb-gate check run from
    the nbci App on the exact sha: dispatch again once; still none after another window: alert once and forget it.
    A PR that closed, moved to a new head sha, or already has its check run is dropped. Never raises."""
    wait, owner = _gate(policy)['redispatch_after_s'], policy['deploy']['devops_repo'].split('/')[0]
    for k, e in list(pending.items()):
        try:
            disp = e.get('dispatched')
            since = e.get('first', now) if disp is None else disp
            if disp is not None and now - disp < wait:
                continue
            pr = gh('repos/%s/%s/pulls/%s' % (owner, e['repo'], e['pr']))
            if pr.get('state') != 'open' or (pr.get('head') or {}).get('sha') != e['sha']:
                del pending[k]
                continue
            if app_runs(gh, owner, e['repo'], e['sha'], policy, env):
                del pending[k]
                continue
            if disp is None or not e.get('redispatched'):
                if _dispatch(gh, e, policy, dry, log):
                    e['redispatched'] = disp is not None
                    e['dispatched'] = now
                continue
            alert('central gate: %s#%s has no %s check from the nbci App %ds after a second dispatch (head %s)' % (
                e['repo'], e['pr'], _gate(policy)['check_name'], now - since, e['sha'][:9]))
            del pending[k]
        except Exception as ex:
            log('central gate sweep error', k, ex)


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
def app_id(policy, env=None):
    """The nbci App id (env named by policy gate.app_id_env), or '' when unset: then no check run is trusted."""
    return str((os.environ if env is None else env).get(_gate(policy)['app_id_env']) or '')


def runs_path(owner, repo, sha, policy, env=None):
    """REST path of the gate check runs of exactly `sha`, created by the nbci App only (None when the app id is unknown)."""
    aid = app_id(policy, env)
    if not aid.isdigit():
        return None
    return 'repos/%s/%s/commits/%s/check-runs?check_name=%s&app_id=%s&per_page=100' % (owner, repo, sha, _gate(policy)['check_name'], aid)


def app_runs(get, owner, repo, sha, policy, env=None):
    """The gate check runs for exactly `sha` that the nbci App created (the REST filter plus a client-side re-check:
    another app's run of the same name is ignored). `get(path)` -> parsed JSON."""
    path = runs_path(owner, repo, sha, policy, env)
    if not path:
        return []
    aid = int(app_id(policy, env))
    return [c for c in (get(path) or {}).get('check_runs', []) if (c.get('app') or {}).get('id') == aid]


def run_state(check_runs, sha, policy, env=None):
    """'success' | 'pending' | 'failure' | 'missing' for the gate check on exactly `sha`, counting only check runs created
    by the nbci App with head_sha == sha (latest run wins). A run of another app or of another sha never counts."""
    name, aid = _gate(policy)['check_name'], app_id(policy, env)
    mine = [c for c in check_runs if c.get('name') == name and c.get('head_sha') == sha
            and aid.isdigit() and (c.get('app') or {}).get('id') == int(aid)]
    if not mine:
        return 'missing'
    c = max(mine, key=lambda c: c.get('id', 0))
    if c.get('status') != 'completed':
        return 'pending'
    return 'success' if c.get('conclusion') == 'success' else 'failure'


def fetch_state(get, owner, repo, sha, policy, env=None):
    """Gate state of a PR head straight from the REST check runs of that exact sha (never the rollup). Non-gated repos: None."""
    if not gated(policy, repo):
        return None
    return run_state(app_runs(get, owner, repo, sha, policy, env), sha, policy, env)


def merge_ok(repo, state, policy):
    """(ok, why). Gated repos need the gate success; every other repo is unchanged."""
    if not gated(policy, repo) or state == 'success':
        return True, ''
    return False, '%s %s on the head sha' % (_gate(policy)['check_name'], state or 'missing')


def train_guard(act, repo, state, policy):
    """Release-flow action filtered by the gate: a 'merge' without gate success becomes 'wait' (a failed gate is
    already a red check -> eject upstream). `state` comes from fetch_state."""
    if act != 'merge':
        return act
    return 'merge' if merge_ok(repo, state, policy)[0] else 'wait'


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

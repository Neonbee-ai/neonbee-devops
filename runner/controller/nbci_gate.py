#!/usr/bin/env python3
"""Phase 6 central PR gate: the nbci App turns a pull_request event into a repository_dispatch (event_type gate.event_type)
to neonbee-devops, which starts the central gate.yml (it runs from the default branch). No checks:write is needed: the verdict is
the conclusion of that workflow run. The run-name embeds `<prefix> repo#pr@sha`; the merge paths list gate.yml runs (actions:read),
accept only event=repository_dispatch runs of that exact name+sha started by the nbci App, latest wins, and refuse a gated repo's
PR unless the run succeeded. The controller mirrors the verdict in ONE PR comment (pull_requests:write), updated in place.

Every value comes from ci/policy.json `gate` (via nbci_policy). Pure functions (tested in tests/test_nbci_gate.py) plus a
small CLI used by .github/workflows/gate.yml:
  validate REPO PR SHA          -> exit 1 on an input that is not the exact expected shape
  conclusion UNIT SECURITY BUILD-> success only when all three job results are 'success'
Shared helpers (name/sha regexes, dedupe) come from nbci_deploy so the two hooks cannot drift."""
import json, os, sys

import nbci_deploy as D


PER_PAGE = 100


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
    """(api path, body) of the repository_dispatch to the devops repo (contents:write is enough)."""
    g = _gate(policy)
    return 'repos/%s/dispatches' % policy['deploy']['devops_repo'], {
        'event_type': g['event_type'], 'client_payload': {'repo': pl['repo'], 'pr': str(pl['pr']), 'sha': pl['sha']}}


def run_name(policy, repo, pr, sha):
    """The run-name gate.yml sets from the validated payload; the merge paths match on it."""
    return '%s %s#%s@%s' % (_gate(policy)['run_name_prefix'], repo, pr, sha)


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
        log('DRY central gate', pl, '->', path, body['event_type'])
        return True
    try:
        gh(path, 'POST', body)
        log('central gate dispatched', pl)
        return True
    except Exception as e:
        log('central gate dispatch failed', pl, e)
        return False


def sweep(gh, pending, policy, now, dry, log, alert):
    """Follow the persisted `pending` PRs. The gate.yml runs are listed ONCE per pass. A finished run (success/failure) is
    mirrored in the PR comment and the PR is forgotten; a running one is announced once. No run from the nbci App after
    redispatch_after_s: dispatch again once; still none after another window: alert once and keep watching until pending_ttl_s
    (2026-12-02: a run found late, after the alert, never got its PR comment because the entry had been forgotten). A PR that closed
    or moved to a new head sha is dropped. Entries older than pending_ttl_s are dropped. Never raises."""
    g = _gate(policy)
    wait, owner = g['redispatch_after_s'], policy['deploy']['devops_repo'].split('/')[0]
    runs = None
    for k, e in list(pending.items()):
        try:
            disp = e.get('dispatched')
            since = e.get('first', now) if disp is None else disp
            if now - e.get('first', now) > g['pending_ttl_s']:
                del pending[k]
                continue
            if runs is None:
                runs = paged(gh, runs_path(policy), 'workflow_runs', policy)
            r = latest(runs, e['repo'], e['sha'], policy, e['pr'])
            if r and r.get('status') == 'completed':
                if upsert_comment(gh, owner, e['repo'], e['pr'], e['sha'], r, policy, dry, log):
                    del pending[k]
                continue
            if r:                                   # queued / in progress: say so once
                if not e.get('announced') and upsert_comment(gh, owner, e['repo'], e['pr'], e['sha'], r, policy, dry, log):
                    e['announced'] = True
                continue
            if e.get('alerted') or (disp is not None and now - disp < wait):
                continue                            # alerted: kept (not forgotten) so a LATE run still gets its comment
            pr = gh('repos/%s/%s/pulls/%s' % (owner, e['repo'], e['pr']))
            if pr.get('state') != 'open' or (pr.get('head') or {}).get('sha') != e['sha']:
                del pending[k]
                continue
            if disp is None or not e.get('redispatched'):
                if _dispatch(gh, e, policy, dry, log):
                    e['redispatched'] = disp is not None
                    e['dispatched'] = now
                continue
            alert('central gate: %s#%s has no %s run from the nbci App %ds after a second dispatch (head %s)' % (
                e['repo'], e['pr'], g['check_name'], now - since, e['sha'][:9]))
            e['alerted'] = True                     # a run may still appear (queued for hours): pending_ttl_s forgets it
        except Exception as ex:
            log('central gate sweep error', k, ex)


# ── verdict = the gate.yml run ──────────────────────────────────────────────────────────────────────
def conclusion(*results):
    """success only when every job result is 'success'; a cancelled run is 'cancelled', anything else 'failure'."""
    if results and all(r == 'success' for r in results):
        return 'success'
    return 'cancelled' if 'failure' not in results and 'cancelled' in results else 'failure'


def runs_path(policy):
    """REST path (actions:read) of the newest gate.yml runs triggered by repository_dispatch in the devops repo."""
    return 'repos/%s/actions/workflows/%s/runs?event=repository_dispatch&branch=%s&per_page=%d' % (
        policy['deploy']['devops_repo'], _gate(policy)['central_workflow'], _gate(policy)['run_branch'], PER_PAGE)


def paged(get, path, key, policy):
    """All items of a list endpoint, newest first, up to gate.max_pages pages (stops at the first short page)."""
    out = []
    for n in range(1, _gate(policy)['max_pages'] + 1):
        d = get('%s%spage=%d' % (path, '&' if '?' in path else '?', n))
        d = (d or {}).get(key, []) if key else (d or [])
        out += d
        if len(d) < PER_PAGE:
            break
    return out


def counts(r, repo, sha, policy, pr=None):
    """True when run `r` is a gate run of exactly repo@sha (and PR `pr` when given) that the nbci App started from the
    default branch. Only someone with write access to the devops repo can create such a run, so a PR author cannot spoof it:
    the run-name comes from the dispatch payload, never from PR text."""
    g = _gate(policy)
    name = r.get('display_title') or ''          # `name` of a run is the WORKFLOW name; the run-name is `display_title`
    pre = '%s %s#' % (g['run_name_prefix'], repo)
    if not name.startswith(pre) or not name.endswith('@' + sha):
        return False
    num = name[len(pre):-len(sha) - 1]
    if not num.isdigit() or (pr is not None and num != str(pr)):
        return False
    return (r.get('event') == 'repository_dispatch' and r.get('head_branch') == g['run_branch'] and r.get('run_attempt') == 1
            and (r.get('actor') or {}).get('login') == g['actor_login']
            and (r.get('triggering_actor') or {}).get('login') == g['actor_login'])   # a human re-run changes triggering_actor / run_attempt


def latest(runs, repo, sha, policy, pr=None):
    mine = [r for r in runs if counts(r, repo, sha, policy, pr)]
    return max(mine, key=lambda r: r.get('id', 0)) if mine else None


def run_state(runs, repo, sha, policy, pr=None):
    """'success' | 'pending' | 'failure' | 'missing' for the gate on exactly `sha` (latest counted run wins). A run of
    another sha, another actor, another event or without the exact name never counts."""
    r = latest(runs, repo, sha, policy, pr)
    if not r:
        return 'missing'
    if r.get('status') != 'completed':
        return 'pending'
    return 'success' if r.get('conclusion') == 'success' else 'failure'


def fetch_state(get, repo, sha, policy, pr=None):
    """Gate state of a PR head from the gate.yml runs (never the rollup, never a PR-authored comment). Non-gated repos: None."""
    if not gated(policy, repo):
        return None
    return run_state(paged(get, runs_path(policy), 'workflow_runs', policy), repo, sha, policy, pr)


def comment_body(policy, sha, r):
    g = _gate(policy)
    state = 'running' if r.get('status') != 'completed' else ('passed' if r.get('conclusion') == 'success' else 'failed (%s)' % (r.get('conclusion') or 'unknown'))
    return '%s\n**%s** %s on `%s` - [run](%s)' % (g['comment_marker'], g['check_name'], state, sha[:9], r.get('html_url') or '')


def upsert_comment(gh, owner, repo, pr, sha, r, policy, dry, log):
    """Create or update the ONE gate comment of a PR. Only a comment of the nbci App itself (marker + actor_login) is
    updated: a PR author's comment carrying the marker is never touched. Returns True on success. Never raises."""
    g = _gate(policy)
    body = comment_body(policy, sha, r)
    if dry:
        log('DRY gate comment', repo, pr, body.split('\n')[1])
        return True
    try:
        base = 'repos/%s/%s/issues' % (owner, repo)
        mine = [c for c in paged(gh, '%s/%s/comments?per_page=%d' % (base, pr, PER_PAGE), None, policy)
                if g['comment_marker'] in (c.get('body') or '') and (c.get('user') or {}).get('login') == g['actor_login']]
        if mine:
            gh('%s/comments/%s' % (base, mine[0]['id']), 'PATCH', {'body': body})
        else:
            gh('%s/%s/comments' % (base, pr), 'POST', {'body': body})
        return True
    except Exception as e:
        log('central gate comment failed', repo, pr, e)
        return False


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
    elif cmd == 'conclusion':
        print(conclusion(*argv[2:]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv))

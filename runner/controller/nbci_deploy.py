#!/usr/bin/env python3
"""Phase 5 central deploy: the nbci App turns a push into a repository_dispatch (event_type deploy.event_type) to neonbee-devops
which starts the central deploy.yml (contents:write is enough; no actions:write needed).

Every value comes from ci/policy.json `deploy` (via nbci_policy). Pure functions (tested in tests/test_nbci_deploy.py)
plus a small CLI used by .github/workflows/deploy.yml:
  resolve <repo> <branch>        -> JSON: effective mode, kind, service values for that branch, retry values
  stage <kind> <src> <out>       -> build the artifact tree (FE: dist contents; BE: dist + prod node_modules)
  verify <kind> <out>            -> exit 1 when the artifact is not complete
  validate REPO BRANCH SHA | abi-check A B | pm2-pids N | pm2-reloaded N 'pids'  -> workflow helpers
  get KEY | exports              -> one value / vite env exports from env CFG (the resolved config)
Canary: repository_dispatch always runs the workflow from the default branch (main), so the canary is the policy pilot
list (`deploy.central_pilot`): only those repos are ever dispatched and a bad central change never touches the other ~80
repos. Old per-repo workflows keep deploying (rollback path)."""
import base64, json, os, re, shutil, subprocess, sys, urllib.request
import nbci_deploy_kinds as K     # nextjs kinds + per-service target VM (kept apart to keep this module's hooks small)

ZERO = '0' * 40
# qa (staging) and main (prod) run the central path as DRY-RUN only: the live HA standby + S3 release steps are not written.
# Going live there later needs a code change here AND services.<repo>.<branch>.live_allow=true AND the branch in live_branches.
NEVER_LIVE = ('qa', 'main')
LIVE_ALLOW_BRANCHES = ('qa', 'main')    # branches that need the explicit per-repo + per-branch live_allow (default off)
HA_HOST_SECRET = 'HA_VM_IP'             # prod HA standby VM (old neonbee-deploy-prod: second target for target_vm prod)
HA_FOR_HOSTS = ('PROD_SERVER_IP',)      # primary VMs whose services are mirrored on the HA standby (main only)
RELEASE_BUCKET_VAR = 'NB_RELEASE_BUCKET'   # S3 release bucket (repo/org variable, same as neonbee-deploy-s3-release.yml)
RE_ENV_KEY, RE_SECRET_NAME, RE_MEM = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$'), re.compile(r'^[A-Z][A-Z0-9_]*$'), re.compile(r'^[1-9][0-9]*[KMG]$')
ENV_SUFFIX = {'develop': 'dev', 'qa': 'staging', 'main': 'prod'}
NODE_ENV = {'develop': 'development', 'qa': 'staging', 'main': 'production'}
PORT_BAND = {'develop': 6000, 'qa': 7000, 'main': 8000}
# KEY written to the service .env <- secret names tried in order (first non-empty wins). Same sources as the old
# neonbee-deploy-backend (dev + staging) and neonbee-deploy-prod env blocks; every other env secret is listed per service
# in policy services.<repo>.extra_env_secrets.
BASE_ENV_SECRETS = {
    'develop': {'SUPABASE_URL': ['SUPABASE_URL_DEV', 'SUPABASE_URL'], 'SUPABASE_KEY': ['SUPABASE_ANON_KEY_DEV', 'SUPABASE_ANON_KEY'],
                'SUPABASE_ANON_KEY': ['SUPABASE_ANON_KEY_DEV', 'SUPABASE_ANON_KEY'],
                'SUPABASE_SERVICE_KEY': ['SUPABASE_SERVICE_KEY_DEV', 'SUPABASE_SERVICE_KEY'],
                'SUPABASE_SERVICE_ROLE_KEY': ['SUPABASE_SERVICE_KEY_DEV', 'SUPABASE_SERVICE_KEY'],
                'JWT_SECRET': ['JWT_SECRET_DEV', 'JWT_SECRET'], 'CORS_ORIGINS': ['CORS_ORIGINS_DEV'], 'ENCRYPTION_KEY': ['ENCRYPTION_KEY']},
    'qa': {'SUPABASE_URL': ['SUPABASE_URL_STAGING'], 'SUPABASE_KEY': ['SUPABASE_ANON_KEY_STAGING'], 'SUPABASE_ANON_KEY': ['SUPABASE_ANON_KEY_STAGING'],
           'SUPABASE_SERVICE_KEY': ['SUPABASE_SERVICE_KEY_STAGING'], 'SUPABASE_SERVICE_ROLE_KEY': ['SUPABASE_SERVICE_KEY_STAGING'],
           'JWT_SECRET': ['JWT_SECRET_STAGING'], 'CORS_ORIGINS': ['CORS_ORIGINS_STAGING'], 'ENCRYPTION_KEY': ['ENCRYPTION_KEY']},
    'main': {'SUPABASE_URL': ['SUPABASE_URL'], 'SUPABASE_KEY': ['SUPABASE_ANON_KEY'], 'SUPABASE_ANON_KEY': ['SUPABASE_ANON_KEY'],
             'SUPABASE_SERVICE_KEY': ['SUPABASE_SERVICE_KEY'], 'SUPABASE_SERVICE_ROLE_KEY': ['SUPABASE_SERVICE_KEY'],
             'JWT_SECRET': ['JWT_SECRET'], 'CORS_ORIGINS': ['CORS_ORIGINS_PROD'], 'ENCRYPTION_KEY': ['ENCRYPTION_KEY']}}
_TEST_ONLY = {'ANTHROPIC_API_KEY': ['ANTHROPIC_API_KEY_DEV', 'ANTHROPIC_API_KEY'], 'AWS_ACCESS_KEY_ID': ['AWS_ACCESS_KEY_ID_DEV', 'AWS_ACCESS_KEY_ID'],
              'AWS_SECRET_ACCESS_KEY': ['AWS_SECRET_ACCESS_KEY_DEV', 'AWS_SECRET_ACCESS_KEY']}   # dev/staging use a separate key (test spend apart from prod)
SECRET_ALIASES = {'develop': _TEST_ONLY, 'qa': dict(_TEST_ONLY, STOREFRONT_JWT_SECRET=['STOREFRONT_JWT_SECRET_STAGING']), 'main': {}}
# Secrets reach the deploy steps ONLY as an explicit allow-list: each step maps exactly the names it needs as
# NBS_<NAME>: ${{ secrets.<NAME> }} (never toJSON(secrets): that hands every secret, incl. the App key and SSH keys, to the
# step, and GitHub refuses to start such a run - 2026-12-04 action_required with zero jobs). Tests keep the map == needed_secrets().
SECRET_ENV_PREFIX = 'NBS_'
# control-plane secrets never go into a service .env (repo code on the VM reads it)
NEVER_IN_SERVICE_ENV = frozenset({'NBCI_APP_PRIVATE_KEY', 'CONTABO_SSH_KEY', 'DIGITALOCEAN_SSH_KEY', 'PULSE_TOKEN',
                                  'AQA_AUTOFIX_ANTHROPIC_KEY', 'PAT_TOKEN', 'SERVER_IP', 'PROD_SERVER_IP'})


def needed_secrets(policy, step):
    """Secret names a deploy step may see: 'env' (service .env), 'cf' (Cloudflare purge) or 'swagger' (catalog publish)."""
    d = _deploy(policy)
    if step == 'cf':
        return {d['cf_purge']['zone_secret'], d['cf_purge']['token_secret']}
    if step == 'swagger':
        return {d['swagger']['token_secret']}
    names = {n for b in BASE_ENV_SECRETS.values() for srcs in b.values() for n in srcs}
    for svc in d['services'].values():
        for key in svc.get('extra_env_secrets', []):
            names.update(n for al in SECRET_ALIASES.values() for n in al.get(key, [key]))
        for scope in [svc] + [svc.get(b, {}) for b in ('develop', 'qa', 'main')]:
            names.update(scope.get('env_secret_map', {}).values())
    return names


def secrets_from_env(environ):
    """{NAME: value} from the step's NBS_<NAME> env vars (empty values dropped, like an unset secret)."""
    return {k[len(SECRET_ENV_PREFIX):]: v for k, v in environ.items() if k.startswith(SECRET_ENV_PREFIX) and v}
BE_EXCLUDES = ['.env*', '.slot', 'dist-prev', '.nb-ecosystem.*.json', 'ecosystem.config*', 'logs', 'uploads']     # VM-owned files an artifact sync must never delete


def _deploy(policy):
    return policy['deploy']


def branch_of(push):
    ref = push.get('ref') or ''
    return ref[len('refs/heads/'):] if ref.startswith('refs/heads/') else ''


def old_deploy_disabled(policy, repo):
    """The owner's declaration that the repo's old reusable-deploy caller is switched off (policy deploy.services.<repo>)."""
    return bool(_deploy(policy)['services'].get(repo, {}).get('old_deploy_disabled') is True)


def live_conflicts(policy):
    """live_repos that have NOT declared their old deploy disabled: two deploy paths on one VM. Must be empty."""
    d = _deploy(policy)
    return sorted(r for r in d['live_repos'] if not old_deploy_disabled(policy, r))


def live_allowed(policy, repo, branch):
    """qa/main need the owner's explicit per-repo + per-branch allow (services.<repo>.<branch>.live_allow is true); default off."""
    if branch not in LIVE_ALLOW_BRANCHES:
        return True
    return _deploy(policy)['services'].get(repo, {}).get(branch, {}).get('live_allow') is True


def effective_mode(policy, repo, branch):
    """live only when ALL of: policy mode live, repo in live_repos AND its old deploy declared disabled, branch live-capable
    (in live_branches, not NEVER_LIVE) and, on qa/main, the per-repo + per-branch live_allow."""
    d = _deploy(policy)
    ok = (d['mode'] == 'live' and repo in d['live_repos'] and old_deploy_disabled(policy, repo)
          and branch in d['live_branches'] and branch not in NEVER_LIVE and live_allowed(policy, repo, branch))
    return 'live' if ok else 'dry-run'


RE_REPO, RE_SHA = re.compile(r'^[A-Za-z0-9._-]+$'), re.compile(r'^[0-9a-f]{40}$')


def validate_inputs(repo, branch, sha):
    """Dispatch payload values reach shell and checkout: refuse anything but the exact expected shapes. Returns error list."""
    errs = []
    if not RE_REPO.match(repo or '') or repo in ('.', '..'):
        errs.append('repo')
    if branch not in ('develop', 'qa', 'main'):
        errs.append('branch')
    if not RE_SHA.match(sha or ''):
        errs.append('sha')
    return errs


def actor_ok(login, policy):
    """A repository_dispatch deploy counts only when the nbci App triggered it (policy deploy.actor_login). A manual
    workflow_dispatch is owner-only (needs write access) and is not checked here."""
    return bool(login) and login == _deploy(policy)['actor_login']


def abi_match(runner, vm):
    """Native modules built on the runner run on the VM only with the same node ABI (process.versions.modules)."""
    r, v = str(runner).strip(), str(vm).strip()
    return bool(r) and r == v


def pm2_pids(jlist, name):
    """(pids, all_online) for the pm2 app `name` out of `pm2 jlist` JSON text."""
    apps = [a for a in json.loads(jlist or '[]') if a.get('name') == name]
    return sorted(a.get('pid') or 0 for a in apps), bool(apps) and all((a.get('pm2_env') or {}).get('status') == 'online' for a in apps)


def reload_ok(prev_pids, jlist, name):
    """A reload counts only when every instance is online on a NEW pid (no old process still serving)."""
    pids, online = pm2_pids(jlist, name)
    return online and all(p and p not in set(prev_pids) for p in pids)


def plan(push, policy):
    """The dispatch for one push event, or None. `push` is a GitHub push payload (+ `_repo`)."""
    d = _deploy(policy)
    repo = push.get('_repo') or (push.get('repository') or {}).get('name', '')
    branch, sha = branch_of(push), push.get('after') or ''
    if repo not in d['central_pilot'] or branch not in d['central_branches']:
        return None
    if push.get('deleted') or not sha or sha == ZERO:
        return None
    return {'repo': repo, 'sha': sha, 'branch': branch, 'mode': effective_mode(policy, repo, branch)}


def dispatch_request(pl, policy):
    """(api path, body) of the repository_dispatch to the devops repo (payload is validated again by deploy.yml)."""
    d = _deploy(policy)
    return 'repos/%s/dispatches' % d['devops_repo'], {
        'event_type': d['event_type'], 'client_payload': {'repo': pl['repo'], 'sha': pl['sha'], 'branch': pl['branch']}}


def fresh(seen, pl, now, window_s):
    """Webhook redelivery guard: True once per (repo, branch, sha) inside window_s. Mutates and prunes `seen`."""
    for k in [k for k, t in seen.items() if now - t >= window_s]:
        del seen[k]
    key = '%s@%s@%s' % (pl['repo'], pl['branch'], pl['sha'])
    if key in seen:
        return False
    seen[key] = now
    return True


def last_key(repo, branch):
    return '%s@%s' % (repo, branch)


def stale_push(gh, org, pl, push, last_sha):
    """True when a webhook push must NOT be deployed because a newer head of its repo@branch was already dispatched
    (a late or out-of-order delivery, e.g. after the catch-up deployed the head). No API call when nothing was
    dispatched yet, the sha is the one dispatched, the push builds on it (`before` == last) or the push is a branch head
    read by the catch-up (`_head`). Otherwise ONE compare call last...sha: 'behind'/'identical' (sha is an ancestor of
    what is live) -> stale; 'ahead' or 'diverged' (force-push / rewritten history) -> deploy. Raises on an API error."""
    if not last_sha or last_sha == pl['sha'] or push.get('before') == last_sha or push.get('_head'):
        return False
    st = (gh('repos/%s/%s/compare/%s...%s?per_page=1' % (org, pl['repo'], last_sha, pl['sha'])) or {}).get('status')
    if st not in ('ahead', 'behind', 'identical', 'diverged'):
        raise ValueError('compare status %r' % (st,))
    return st in ('behind', 'identical')


def handle_pushes(gh, pushes, policy, seen, now, dry, log, last=None):
    """Dispatch the central deploy for each pilot push. Never raises (a failed dispatch must not stall the controller;
    the old per-repo workflow still deploys). Returns the plans acted on. `last` (controller state deploy_last) records
    the sha dispatched per repo@branch so the push catch-up never dispatches it a second time."""
    done = []
    last = {} if last is None else last
    for p in pushes:
        pl = plan(p, policy)
        if not pl or not fresh(seen, pl, now, _deploy(policy)['dedupe_s']):
            continue
        k = last_key(pl['repo'], pl['branch'])
        try:
            if stale_push(gh, _deploy(policy)['devops_repo'].split('/')[0], pl, p, last.get(k)):
                log('central deploy skipped: older than the head already dispatched', pl, last[k][:7])
                continue
        except Exception as e:
            # fail safe = no deploy: a skipped head is dispatched by the next push catch-up (head != last), while a
            # wrongly deployed older sha would roll back live code until the dedupe window expires
            log('central deploy skipped: ancestry check failed, catch-up will deploy the head', pl, str(e)[:200])
            seen.pop('%s@%s@%s' % (pl['repo'], pl['branch'], pl['sha']), None)
            continue
        path, body = dispatch_request(pl, policy)
        if dry:
            log('DRY central deploy', pl, '->', path, body['event_type'])
        else:
            try:
                gh(path, 'POST', body)
                log('central deploy dispatched', pl)
            except Exception as e:
                log('central deploy dispatch failed', pl, e)
                seen.pop('%s@%s@%s' % (pl['repo'], pl['branch'], pl['sha']), None)   # a retry may dispatch it again
                continue
        last[k] = pl['sha']
        done.append(pl)
    return done


# ── push catch-up ───────────────────────────────────────────────────────────────────────────────────
# The webhook is the only trigger for a push (push is not redelivered: old pushes would raise false BYPASS alerts).
# 2026-12-10 the receiver was down 06:17-17:09 UTC and a merge to so360-accounting-be develop was never deployed. The
# catch-up compares each live repo@branch head with the last sha dispatched and dispatches a missed head once.

def catchup_targets(policy):
    """(repo, branch) pairs a push would deploy LIVE. Dry-run pairs are not reconciled (a missed dry run deploys nothing)."""
    d = _deploy(policy)
    return [(r, b) for r in d['central_pilot'] for b in d['central_branches'] if effective_mode(policy, r, b) == 'live']


def catchup_action(last_sha, head):
    """'baseline' (first sight: record the head, never dispatch), 'none' (head already dispatched) or 'dispatch'."""
    if not last_sha:
        return 'baseline'
    return 'none' if last_sha == head else 'dispatch'


def head_sha(gh, org, repo, branch):
    """Branch head sha: one API call. Raises on an API error or an unexpected answer."""
    sha = ((gh('repos/%s/%s/git/ref/heads/%s' % (org, repo, branch)) or {}).get('object') or {}).get('sha') or ''
    if not RE_SHA.match(sha):
        raise ValueError('no head sha for %s@%s' % (repo, branch))
    return sha


def catchup(gh, policy, org, last, seen, now, dry, log):
    """Reconcile every live repo@branch head against `last`; dispatch a missed head through handle_pushes (same plan,
    same `seen` dedupe as a webhook push). Never raises per repo: one API error does not stop the others.
    Returns the plans dispatched for missed pushes (each one is a push the webhook lost)."""
    missed = []
    for repo, branch in catchup_targets(policy):
        k = last_key(repo, branch)
        try:
            head = head_sha(gh, org, repo, branch)
        except Exception as e:
            log('push catch-up: head lookup failed', k, str(e)[:200])
            continue
        act = catchup_action(last.get(k), head)
        if act == 'baseline':
            last[k] = head
            log('push catch-up: baseline', k, head[:7])
        elif act == 'dispatch':
            missed += handle_pushes(gh, [{'_repo': repo, 'ref': 'refs/heads/' + branch, 'after': head, '_head': True}], policy, seen, now, dry, log, last)
    return missed


def missed_text(pl):
    return 'missed push deployed by catch-up: %s %s %s (webhook lost; central deploy dispatched now)' % (pl['repo'], pl['branch'], pl['sha'][:7])


# ── deploy retry ────────────────────────────────────────────────────────────────────────────────────
# `last` is written when the dispatch is SENT, so a run that was dispatched but then cancelled before repo code ran
# looks deployed to the catch-up. 2026-12-10 four central runs lost `route` to its 5-min timeout on the overloaded
# controller VM; so360-chat-be develop fdbe8a0 (live) was never deployed and nothing retried it. The retry reads the
# newest central runs ONCE per reconcile (shared by every pair) and re-dispatches the last dispatched sha of a live
# repo@branch at most deploy.retry_max times when its run did not get past route/fetch (no repo code ran). A red in
# unit/security/build/deploy is a real failure: it already alerts and is never retried.
INFRA_JOBS = ('route', 'fetch')         # jobs that run no repo code: a failure/cancel there says nothing about the commit


def run_name(policy, repo, branch, sha):
    """The run-name deploy.yml sets from the dispatch payload (`run-name:`); the retry matches on it."""
    return '%s %s %s@%s' % (_deploy(policy)['run_name_prefix'], repo, branch, sha)


def runs_path(policy):
    """REST path (actions:read) of the newest central deploy runs started by repository_dispatch: ONE call per reconcile."""
    d = _deploy(policy)
    return 'repos/%s/actions/workflows/%s/runs?event=repository_dispatch&per_page=100' % (d['devops_repo'], d['central_workflow'])


def latest_run(runs, policy, repo, branch, sha):
    """Newest run of exactly repo@branch@sha started by the nbci App, or None (a run without the exact name never counts)."""
    name, actor = run_name(policy, repo, branch, sha), _deploy(policy)['actor_login']
    mine = [r for r in runs if (r.get('display_title') or '') == name and r.get('event') == 'repository_dispatch'
            and (r.get('actor') or {}).get('login') == actor]
    return max(mine, key=lambda r: r.get('id', 0)) if mine else None


def infra_only(jobs):
    """True when the run failed or was cancelled ONLY in route/fetch (no repo code ran). A run with no failed job is not."""
    bad = [j.get('name') for j in jobs if j.get('conclusion') not in ('success', 'skipped', None)]
    return bool(bad) and all(n in INFRA_JOBS for n in bad)


def retry_failed(gh, policy, last, tries, seen, now, dry, log):
    """For each live repo@branch, re-dispatch the last dispatched sha once its newest run ended without success in
    route/fetch only. `tries` (controller state deploy_retry) is {repo@branch@sha: {'n': retries sent, 'run': last run
    id judged}}: a run is judged once (one jobs call), so a real red or a give-up costs nothing on later reconciles.
    API calls: 1 list call when a live pair has a dispatched sha, + 1 jobs call per newly finished non-success run,
    + 1 POST per retry. Never raises. Returns (retried plans, given-up plans)."""
    pairs = [(r, b) for r, b in catchup_targets(policy) if last.get(last_key(r, b))]
    if not pairs:
        return [], []
    try:
        runs = (gh(runs_path(policy)) or {}).get('workflow_runs') or []
    except Exception as e:
        log('deploy retry: run list failed', str(e)[:200])
        return [], []
    cap, retried, gaveup = _deploy(policy)['retry_max'], [], []
    for repo, branch in pairs:
        sha = last[last_key(repo, branch)]
        key = '%s@%s@%s' % (repo, branch, sha)
        r = latest_run(runs, policy, repo, branch, sha)
        if not r or r.get('status') != 'completed' or r.get('conclusion') == 'success':
            continue
        t = tries.get(key) or {'n': 0, 'run': 0}
        if t['run'] == r.get('id'):
            continue                                    # judged already (retried, real red or given up)
        try:
            jobs = (gh('repos/%s/actions/runs/%d/jobs?filter=latest&per_page=100' % (_deploy(policy)['devops_repo'], r['id'])) or {}).get('jobs') or []
        except Exception as e:
            log('deploy retry: job list failed', key, str(e)[:200])
            continue
        pl = {'repo': repo, 'branch': branch, 'sha': sha, 'mode': 'live', 'run': r['id'], 'conclusion': r.get('conclusion'), 'n': t['n']}
        if not infra_only(jobs):
            tries[key] = {'n': t['n'], 'run': r['id']}  # real red: it alerts already, never retried
            continue
        if t['n'] >= cap:
            tries[key] = {'n': t['n'], 'run': r['id']}
            log('deploy retry: cap reached, not retried', key, r['id'])
            gaveup.append(pl)
            continue
        path, body = dispatch_request(pl, policy)
        if dry:
            log('DRY deploy retry', key, '->', path, body['event_type'])
        else:
            try:
                gh(path, 'POST', body)
            except Exception as e:
                log('deploy retry: dispatch failed', key, str(e)[:200])
                continue                                # not judged: the next reconcile tries again
        tries[key] = {'n': t['n'] + 1, 'run': r['id']}
        seen[key] = now                                 # a late webhook redelivery of this sha stays deduped
        log('deploy retry dispatched', key, 'after run', r['id'], r.get('conclusion'))
        retried.append(dict(pl, n=t['n'] + 1))
    for k in [k for k in tries if k.rsplit('@', 1)[0] not in last or last[k.rsplit('@', 1)[0]] != k.rsplit('@', 1)[1]]:
        del tries[k]                                    # a newer head was dispatched: forget the older sha
    return retried, gaveup


def retry_text(pl):
    return 'central deploy retried: %s %s %s (run %s ended %s before repo code ran; retry %d)' % (
        pl['repo'], pl['branch'], pl['sha'][:7], pl['run'], pl['conclusion'], pl['n'])


def gaveup_text(pl):
    return 'central deploy NOT deployed: %s %s %s (run %s ended %s before repo code ran again after %d retry; not retried, needs a look)' % (
        pl['repo'], pl['branch'], pl['sha'][:7], pl['run'], pl['conclusion'], pl['n'])


# ── artifact layout ─────────────────────────────────────────────────────────────────────────────────
def layout(kind):
    """What the artifact holds. FE: the contents of dist/ (rsynced onto the nginx root). BE: dist/ + package files +
    production node_modules, built on the runner so the VM runs ZERO npm (rule 0: no installs on VMs)."""
    if kind == 'backend':
        return {'copy': ['dist', 'package.json', 'package-lock.json'], 'prod_deps': True, 'root_files': ['package.json', 'package-lock.json'],
                'must_exist': ['dist', 'package.json', 'package-lock.json', 'node_modules'], 'excludes': BE_EXCLUDES}
    if kind == 'vite-mfe':
        return {'copy': [], 'flat_dist': True, 'prod_deps': False, 'must_exist': ['index.html'], 'excludes': []}
    if K.is_kind(kind):
        return K.layout(kind)
    raise ValueError('unknown kind %r' % kind)


def devdep_leaks(pkg, installed):
    """devDependencies names that sit in the artifact's node_modules although they are not production dependencies."""
    dev, prod = set(pkg.get('devDependencies', {})), set(pkg.get('dependencies', {}))
    return sorted((dev - prod) & set(installed))


def stage(kind, src, out):
    if K.is_kind(kind):
        return K.stage(kind, src, out)
    lay = layout(kind)
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out)
    if lay.get('flat_dist'):
        shutil.copytree(os.path.join(src, 'dist'), out, dirs_exist_ok=True)
        return out
    for name in lay['copy']:
        s, t = os.path.join(src, name), os.path.join(out, name)
        shutil.copytree(s, t) if os.path.isdir(s) else shutil.copy2(s, t)
    if lay['prod_deps']:     # clean prod-only install inside the artifact dir, never the build tree
        cmd = ['npm', 'ci', '--omit=dev', '--legacy-peer-deps', '--no-audit', '--no-fund']
        subprocess.run(cmd, cwd=out, check=True)
    return out


def verify(kind, out):
    """Missing paths (empty list = complete)."""
    return [m for m in layout(kind)['must_exist'] if not os.path.exists(os.path.join(out, m))]


def remote_dir(service_dir, branch):
    """Dev VM keeps the service under /github/neonbee-dev (old workflow: Deploy to Dev), staging (qa) under /github/neonbee-staging."""
    if branch not in ('develop', 'qa'):
        return service_dir
    suffix = ENV_SUFFIX[branch]
    if service_dir.startswith('/github/neonbee/'):
        return '/github/neonbee-%s/' % suffix + service_dir[len('/github/neonbee/'):]
    return service_dir.rstrip('/') + '-' + suffix


def prev_dir(repo, branch, kind, target):
    """Rollback snapshot. A frontend's lives OUTSIDE the nginx web root (a sibling -prev dir would be publicly served)."""
    if kind in ('vite-mfe', 'vite-shell'):
        return '/var/lib/nbci-deploy/%s-%s-prev' % (repo, branch)
    return target.rstrip('/') + '-prev'


def parse_env_lines(text, lenient=False):
    """KEY=value lines (one per line; blank lines and # comments skipped) -> [(key, value)]. A bad key is refused;
    lenient=True (the VM's existing .env, which CI does not own) skips such lines with a stderr note (line number only)."""
    out = []
    for n, line in enumerate(str(text or '').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        k, sep, v = line.partition('=')
        if not sep or not RE_ENV_KEY.match(k.strip()):
            if lenient:
                print('::warning::existing VM .env line %d is not KEY=value; dropped from the merged .env' % n, file=sys.stderr)
                continue
            raise SystemExit('bad env line (need KEY=value): %r' % line.split('=')[0][:40])
        out.append((k.strip(), v))
    return out


def check_cfg(cfg):
    """Policy values reach env files, pm2 and curl: refuse anything but the exact expected shapes."""
    if cfg['kind'] == 'backend':
        n = cfg['pm2_instances']
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 16:
            raise SystemExit('pm2_instances must be an integer 1..16, got %r' % (n,))
        if not RE_MEM.match(str(cfg['pm2_max_memory'])):
            raise SystemExit('pm2_max_memory must look like 400M, got %r' % (cfg['pm2_max_memory'],))
        for name in cfg['extra_env_secrets']:
            if not RE_SECRET_NAME.match(str(name)) or name in NEVER_IN_SERVICE_ENV:
                raise SystemExit('bad secret name in extra_env_secrets: %r' % (name,))
        # env_secret_map {ENV_VAR: SOURCE_SECRET}: a per-service value for an env var the service already receives
        for key, src in (cfg.get('env_secret_map') or {}).items():
            if key not in cfg['extra_env_secrets']:
                raise SystemExit('env_secret_map key %r is not in this service\'s extra_env_secrets' % (key,))
            if not RE_SECRET_NAME.match(str(src)) or src in NEVER_IN_SERVICE_ENV:
                raise SystemExit('bad secret name in env_secret_map: %r' % (src,))
        parse_env_lines(cfg['extra_env'])
    elif cfg.get('cf_purge_urls', '') != '':
        if cfg['cf_purge_urls'] != 'all' and not all(re.match(r'^https://[A-Za-z0-9._~:/?#@!$&()*+=%-]+$', u) for u in cfg['cf_purge_urls'].split(',')):
            raise SystemExit('cf_purge_urls must be "all" or comma-separated https URLs with no spaces/quotes')


def resolve(repo, branch, policy):
    d = _deploy(policy)
    if repo not in d['central_pilot'] or branch not in d['central_branches']:
        raise SystemExit('%s@%s is not in deploy.central_pilot / central_branches' % (repo, branch))
    svc = d['services'][repo]
    per = dict(svc.get(branch, {}))
    cfg = {k: v for k, v in svc.items() if k not in ('develop', 'main', 'qa')}
    cfg.update(per)
    cfg.update({'repo': repo, 'branch': branch, 'mode': effective_mode(policy, repo, branch),
                'env_target': ENV_SUFFIX[branch],
                'ci_attempts': policy['retries']['npm_ci_attempts'], 'ci_backoff_s': policy['retries']['npm_ci_backoff_s'],
                'health_checks': policy['retries']['health_checks'], 'health_sleep_s': policy['retries']['health_check_sleep_s']})
    if cfg['kind'] == 'backend':
        cfg['target_dir'] = remote_dir(cfg['service_dir'], branch)
        cfg.setdefault('pm2_name', '%s-%s' % (cfg['service_name'], ENV_SUFFIX[branch]))
        # old reusable defaults: neonbee-deploy-backend 1 / 400M (dev, staging), neonbee-deploy-prod 2 / 500M
        cfg.setdefault('pm2_instances', 2 if branch == 'main' else 1)
        cfg.setdefault('pm2_max_memory', '500M' if branch == 'main' else '400M')
        cfg.setdefault('extra_env', '')
        cfg.setdefault('extra_env_secrets', [])
        cfg['publish_swagger'] = bool(cfg.get('publish_swagger')) and branch == 'main'     # old: prod caller only
    elif K.is_kind(cfg['kind']):
        K.resolve_kind(cfg, branch, remote_dir)
    else:
        cfg['target_dir'] = cfg['nginx_root']
        cfg.setdefault('cf_purge_urls', '')
        if branch != 'main':
            cfg['cf_purge_urls'] = ''                                                       # old: only the prod workflow purges
    cfg['prev_dir'] = prev_dir(repo, branch, cfg['kind'], cfg['target_dir'])
    cfg['excludes'] = layout(cfg['kind'])['excludes']
    check_cfg(cfg)
    cfg = K.resolve_host(cfg, branch)
    if branch == 'main':
        # prod HA standby (second target, same artifact) + S3 release copy: planned only (dry-run), see NEVER_LIVE
        cfg['ha_host_secret'] = HA_HOST_SECRET if (cfg['server_ip_secret'] in HA_FOR_HOSTS and cfg.get('ha_standby') is not False) else ''
        cfg['release_bucket_var'] = RELEASE_BUCKET_VAR
        # contacting the HA VM (ssh probe + rsync --dry-run) is opt-in: it may be the VM serving prod (owner OK needed)
        cfg['ha_probe'] = bool(cfg['ha_host_secret']) and d.get('ha_probe') is True
        # contacting the prod primary VM at all (ssh-keyscan, ssh probe, rsync --dry-run) is opt-in too: owner OK needed
        cfg['prod_probe'] = d.get('prod_probe') is True
    return cfg


def vm_contact(cfg):
    """True when the deploy job may open a network connection to the target VM. develop/qa always (unchanged);
    main (prod) only when policy deploy.prod_probe is true (default false: plan only, no VM contact)."""
    return cfg.get('branch') != 'main' or cfg.get('prod_probe') is True


def prod_vm_plan(cfg):
    """Plan printed instead of contacting the prod VM (main, deploy.prod_probe false): secret NAMES, dirs and
    excludes only - never a secret value or address."""
    if vm_contact(cfg):
        return ''
    keys = ['CONTABO_SSH_KEY', 'DIGITALOCEAN_SSH_KEY'] + ([cfg['ssh_key_secret']] if cfg.get('ssh_key_secret') else [])
    out = ['### prod VM (plan only - policy deploy.prod_probe is false: no ssh / ssh-keyscan / rsync to the VM)',
           'kind: %s  mode: %s' % (cfg.get('kind', ''), cfg.get('mode', '')),
           'target VM secret: %s' % cfg.get('server_ip_secret', ''),
           'ssh key secrets: %s' % ', '.join(keys)]
    if cfg.get('kind') == 'vite-shell':
        out += ['target %s: %s (prev %s)' % (t['name'], t['nginx_root'], t.get('prev_dir', '')) for t in cfg.get('targets', [])]
    else:
        out += ['target dir: %s' % cfg.get('target_dir', ''), 'prev dir: %s' % cfg.get('prev_dir', ''),
                'excludes: %s' % K.rsync_filters(cfg.get('excludes', []))]
    return '\n'.join(out) + '\n'


def ha_probe_script(cfg):
    """Shell for the HA standby probe (ssh + rsync --dry-run, host from env NBS_HA_VM_IP), or '' when deploy.ha_probe is
    off (the default): then the main step only prints the plan and contacts no VM."""
    if cfg.get('branch') != 'main' or not cfg.get('ha_probe') or not cfg.get('ha_host_secret'):
        return ''
    tgt, ex = cfg['target_dir'], K.rsync_filters(cfg['excludes'])
    return '\n'.join([
        'set -u',
        '[ -n "${NBS_HA_VM_IP:-}" ] || { echo "::warning::secret %s not visible to neonbee-devops - HA probe skipped"; exit 0; }' % cfg['ha_host_secret'],
        'ssh-keyscan -H "$NBS_HA_VM_IP" >> ~/.ssh/known_hosts 2>/dev/null',
        'ssh -o BatchMode=yes "root@$NBS_HA_VM_IP" true || { echo "::warning::SSH probe to the HA standby failed"; exit 0; }',
        "rsync -az --delete --dry-run %s --itemize-changes --stats artifact/ \"root@$NBS_HA_VM_IP:%s/\" > rsync-ha.out || echo \"::warning::HA rsync --dry-run failed\"" % (ex, tgt),
        "grep -E '^(Number of|Total)' rsync-ha.out || true", ''])


def release_key(cfg, sha):
    """S3 object key of the release tarball (same layout as neonbee-deploy-s3-release.yml: <service>/<sha>.<ext>)."""
    if cfg.get('branch') != 'main':
        raise SystemExit('S3 release is main (prod) only, not %r' % cfg.get('branch'))
    if not RE_SHA.match(sha or ''):
        raise SystemExit('release_key needs a 40-hex sha')
    return '%s/%s.tar.gz' % (cfg.get('service_name') or cfg['repo'], sha)


def live_guard(cfg):
    """'' when the resolved config may run its live steps; else the reason to refuse BEFORE anything touches a VM."""
    if cfg.get('mode') != 'live':
        return ''
    if cfg.get('branch') in NEVER_LIVE:
        return 'live deploy on %s is not written (HA standby / S3 release / staging live path): dry-run only' % cfg['branch']
    return ''


def secret_value(secrets, key, branch):
    """First non-empty secret among the sources of `key` for the branch (dev/staging prefer *_DEV / *_STAGING)."""
    for n in SECRET_ALIASES[branch].get(key, [key]):
        v = (secrets or {}).get(n)
        if v:
            return v
    return ''


def _newline(name):
    raise SystemExit('secret %s holds a newline: refusing to write it into a .env' % name)


def render_env(cfg, secrets, sha):
    """The service .env the old deploy wrote: fixed header, base secrets, the service's extra_env_secrets (by NAME), then
    extra_env lines. Empty values are dropped (old: sed '/=$/d'). Returns (text, keys, missing) - `missing` are secret names
    the policy asks for that this run cannot see (module-repo-only secrets): never silently ignored, strict mode fails on them."""
    b, pairs, missing = cfg['branch'], [], []
    pairs += [('NODE_ENV', NODE_ENV[b]), ('RELEASE_SHA', sha), ('SERVICE_PORT_BAND', str(PORT_BAND[b])), ('PORT', str(cfg['port']))]
    wanted = list(BASE_ENV_SECRETS[b].items()) + [(n, None) for n in cfg['extra_env_secrets']]
    smap = cfg.get('env_secret_map') or {}
    for key, srcs in wanted:
        if srcs is None and key in smap:
            # per-service value: ONLY the mapped secret, never an alias or the shared name (it holds another service's value)
            v = (secrets or {}).get(smap[key])
            if not v:
                raise SystemExit('secret %s (env_secret_map for %s) is missing or empty: refusing to write the .env' % (smap[key], key))
            if '\n' in v or '\r' in v:
                _newline(smap[key])
            pairs.append((key, v))
            continue
        v = secret_value(secrets, key, b) if srcs is None else next((secrets.get(n) for n in srcs if (secrets or {}).get(n)), '')
        name = key if srcs is None else srcs[-1]
        if not v:
            missing.append(name)
            continue
        if key == 'FIREBASE_SERVICE_ACCOUNT':          # multi-line JSON -> base64 for safe .env transport (Core decodes ..._B64)
            if 'service_account' not in v:
                missing.append(key)
                continue
            key, v = 'FIREBASE_SERVICE_ACCOUNT_B64', base64.b64encode(v.encode()).decode()
        if '\n' in v or '\r' in v:
            _newline(name)
        pairs.append((key, v))
    pairs += parse_env_lines(cfg['extra_env'])
    final = {}
    for k, v in pairs:
        final[k] = v
    final = {k: v for k, v in final.items() if v != ''}
    return ''.join('%s=%s\n' % kv for kv in final.items()), list(final), sorted(set(missing))


def merge_env(ci_text, existing_text):
    """The old merge: every CI key wins; keys only the VM's existing .env has are kept."""
    ci = parse_env_lines(ci_text)
    keys = {k for k, _ in ci}
    keep = [(k, v) for k, v in parse_env_lines(existing_text, lenient=True) if k not in keys]
    return ''.join('%s=%s\n' % kv for kv in ci + keep)


def pm2_plan(jlist, name, instances):
    """'reload' when the app runs with exactly `instances` online workers (rolling swap), else 'start' (absent or a different
    instance count: delete + start with --instances, like the old non-reload path)."""
    apps = [a for a in json.loads(jlist or '[]') if a.get('name') == name]
    online = [a for a in apps if (a.get('pm2_env') or {}).get('status') == 'online']
    return 'reload' if apps and len(apps) == len(online) == int(instances) else 'start'


def cf_purge_body(urls):
    """Cloudflare purge_cache body: everything, or the listed files."""
    return {'purge_everything': True} if urls == 'all' else {'files': [u for u in urls.split(',') if u]}


def http_json(method, url, headers, body=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=dict(headers, **{'Content-Type': 'application/json'}), method=method)
    with urllib.request.urlopen(req, timeout=30) as r:      # nosec - fixed https endpoints from policy
        return json.loads(r.read().decode() or '{}')


def cf_purge(cfg, secrets, policy, http=http_json, log=print):
    """Soft step (never fails the deploy, like the old one). Dry-run only prints what would be purged."""
    urls = cfg.get('cf_purge_urls') or ''
    if not urls:
        return 'none'
    body = cf_purge_body(urls)
    c = _deploy(policy)['cf_purge']
    if cfg['mode'] != 'live':
        log('dry-run: would purge %s' % json.dumps(body))
        return 'dry-run'
    zone, tok = (secrets or {}).get(c['zone_secret']), (secrets or {}).get(c['token_secret'])
    if not zone or not tok:
        log('No CF credentials (%s / %s), skipping' % (c['zone_secret'], c['token_secret']))
        return 'no-credentials'
    try:
        ok = http('POST', 'https://api.cloudflare.com/client/v4/zones/%s/purge_cache' % zone, {'Authorization': 'Bearer ' + tok}, body).get('success') is True
    except Exception as e:      # noqa: BLE001 - soft by design; the message never carries the token
        log('CF purge failed (deploy still succeeded): %s' % type(e).__name__)
        return 'failed'
    log('Cloudflare cache purged' if ok else 'CF purge failed (deploy still succeeded)')
    return 'purged' if ok else 'failed'


def swagger_publish(cfg, secrets, policy, fetch, http=http_json, log=print):
    """Soft step: store the live service's swagger JSON as a snapshot file on the catalog repo (neura catalog auto-regen).
    `fetch(path)` returns the JSON text served by the service on the VM, or ''. Never fails the deploy."""
    if not cfg.get('publish_swagger'):
        return 'none'
    c = _deploy(policy)['swagger']
    if cfg['mode'] != 'live':
        log('dry-run: would publish %s swagger to %s/%s/%s.json' % (cfg['pm2_name'], c['repo'], c['dir'], cfg['pm2_name']))
        return 'dry-run'
    tok = (secrets or {}).get(c['token_secret'])
    if not tok:
        log('no %s - skipping swagger publish' % c['token_secret'])
        return 'no-token'
    doc = next((t for t in (fetch(p) for p in c['paths']) if t and t.lstrip().startswith('{')), '')
    if not doc:
        log('no swagger JSON served - skipping')
        return 'no-doc'
    api = 'https://api.github.com/repos/%s/contents/%s/%s.json' % (c['repo'], c['dir'], cfg['pm2_name'])
    h = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json'}
    try:
        try:
            sha = http('GET', api + '?ref=' + c['branch'], h).get('sha')
        except Exception:      # noqa: BLE001 - no snapshot yet
            sha = None
        body = {'branch': c['branch'], 'message': 'chore(catalog): %s swagger snapshot from prod deploy' % cfg['pm2_name'],
                'content': base64.b64encode(doc.encode()).decode()}
        if sha:
            body['sha'] = sha
        http('PUT', api, h, body)
    except Exception as e:      # noqa: BLE001
        log('snapshot publish failed (soft): %s' % type(e).__name__)
        return 'failed'
    log('snapshot published: %s/%s.json' % (c['dir'], cfg['pm2_name']))
    return 'published'


def link_shell(workspace):
    """Serve so360-shell-fe at both depths module repos use. Flat repos (help-fe) reach
    ../so360-shell-fe from their root, nested ones (insight-fe, signal-fe, ...) reach
    ../../so360-shell-fe. The repo sits at <ws>/app and the shell at <ws>/so360-shell-fe,
    so the nested style needs <ws>/../so360-shell-fe -> <ws>/so360-shell-fe (the old
    reusable workflow linked _work/so360-shell-fe for the same reason)."""
    real = os.path.join(os.path.abspath(workspace), 'so360-shell-fe')
    if not os.path.isdir(real):
        return None
    outer = os.path.join(os.path.dirname(os.path.abspath(workspace)), 'so360-shell-fe')
    if os.path.islink(outer):
        os.unlink(outer)            # left by an earlier job: never inherit it
    elif os.path.exists(outer):
        raise RuntimeError('%s is a real directory; refusing to build against it' % outer)
    os.symlink(real, outer)
    return outer


def inject_ci_stubs(app_dir, workspace):
    """Repos that build without the shell (so360-sso-fe: file:../so360-shell-fe/packages/theme,
    no needs_shell_packages) leave node_modules/@so360/<p> as a dangling link after the install.
    The old reusable workflow copied the repo's .ci-stubs/@so360/* over it; do the same here,
    per stub name only (other @so360 entries stay). No-op when the shell is checked out (the
    real packages win) or the repo has no stubs. Returns the injected package names."""
    if os.path.isdir(os.path.join(os.path.abspath(workspace), 'so360-shell-fe')):
        return []
    src = os.path.join(os.path.abspath(app_dir), '.ci-stubs', '@so360')
    if not os.path.isdir(src):
        return []
    dst = os.path.join(os.path.abspath(app_dir), 'node_modules', '@so360')
    os.makedirs(dst, exist_ok=True)
    done = []
    for name in sorted(os.listdir(src)):
        if '/' in name or '..' in name or not os.path.isdir(os.path.join(src, name)):
            raise RuntimeError('refusing stub name %r' % name)
        tgt = os.path.join(dst, name)
        if os.path.islink(tgt):
            os.unlink(tgt)          # the install's link (dangling without the shell)
        elif os.path.lexists(tgt):
            shutil.rmtree(tgt)
        shutil.copytree(os.path.join(src, name), tgt)
        done.append('@so360/' + name)
    return done


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'link-shell':     # link-shell WORKSPACE
        print(link_shell(argv[2]) or 'no so360-shell-fe checkout, nothing linked')
        return 0
    if cmd == 'inject-stubs':   # inject-stubs APP WORKSPACE
        done = inject_ci_stubs(argv[2], argv[3])
        print('\n'.join('injected ' + n for n in done) or 'no .ci-stubs, nothing injected')
        return 0
    if cmd == 'resolve':
        import nbci_policy
        print(json.dumps(resolve(argv[2], argv[3], nbci_policy.POLICY)))
    elif cmd == 'get':          # get KEY  (reads the resolved config from env CFG)
        v = json.loads(os.environ['CFG']).get(argv[2], '')
        print(K.rsync_filters(v) if argv[2] == 'excludes' else v)
    elif cmd == 'exports':      # shell `export` lines for the vite env of the resolved config (env CFG)
        import shlex
        for line in str(json.loads(os.environ['CFG']).get('vite_env', '')).splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                print('export %s=%s' % (shlex.quote(k), shlex.quote(v)))
    elif cmd == 'validate':     # validate REPO BRANCH SHA
        errs = validate_inputs(argv[2], argv[3], argv[4])
        if errs:
            print('invalid dispatch input: %s' % ', '.join(errs), file=sys.stderr)
            return 1
    elif cmd == 'check-actor':  # check-actor LOGIN  (repository_dispatch only)
        import nbci_policy
        if not actor_ok(argv[2], nbci_policy.POLICY):
            print('repository_dispatch deploy not triggered by the nbci App', file=sys.stderr)
            return 1
    elif cmd == 'abi-check':    # abi-check RUNNER VM
        if not abi_match(argv[2], argv[3]):
            print('node ABI mismatch: runner %s vs VM %s - native modules would not load' % (argv[2], argv[3]), file=sys.stderr)
            return 1
    elif cmd == 'pm2-pids':     # pm2-pids NAME  (pm2 jlist JSON on stdin)
        print(' '.join(str(p) for p in pm2_pids(sys.stdin.read(), argv[2])[0]))
    elif cmd == 'pm2-reloaded':  # pm2-reloaded NAME "prev pids"  (jlist on stdin)
        prev = [int(x) for x in argv[3].split()]
        return 0 if reload_ok(prev, sys.stdin.read(), argv[2]) else 1
    elif cmd == 'pm2-plan':     # pm2-plan NAME INSTANCES  (jlist on stdin) -> reload | start
        print(pm2_plan(sys.stdin.read(), argv[2], argv[3]))
    elif cmd == 'env-render':   # env-render OUT [--strict]  (cfg in env CFG, secrets in env NBS_<NAME>, sha in env IN_SHA); prints NAMES only
        cfg, sec = json.loads(os.environ['CFG']), secrets_from_env(os.environ)
        text, keys, missing = render_env(cfg, sec, os.environ['IN_SHA'])
        fd = os.open(argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        print('env keys (%d): %s' % (len(keys), ' '.join(keys)))
        if missing:
            print('secrets not visible to this run (%d): %s' % (len(missing), ' '.join(missing)))
            if '--strict' in argv:
                print('live deploy refused: the .env would be incomplete (move these secrets to org level or the devops repo)', file=sys.stderr)
                return 1
    elif cmd == 'env-merge':    # env-merge CI EXISTING OUT
        merged = merge_env(open(argv[2]).read(), open(argv[3]).read())
        fd = os.open(argv[4], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(merged)
    elif cmd == 'cf-purge':     # cfg in env CFG, secrets in env NBS_<NAME>
        import nbci_policy
        cf_purge(json.loads(os.environ['CFG']), secrets_from_env(os.environ), nbci_policy.POLICY)
    elif cmd == 'swagger-publish':   # swagger-publish SSH_TARGET  (cfg in env CFG, secrets in env NBS_<NAME>)
        import nbci_policy
        cfg, sw = json.loads(os.environ['CFG']), nbci_policy.POLICY['deploy']['swagger']

        def fetch(path):    # curl on the VM itself: the service port is not exposed
            r = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=%d' % sw['ssh_connect_s'], argv[2],
                                'curl -sf -m %d http://127.0.0.1:%d%s' % (sw['fetch_s'], int(cfg['port']), path)],
                               capture_output=True, text=True, timeout=sw['fetch_s'] * 3)
            return r.stdout if r.returncode == 0 else ''
        swagger_publish(cfg, secrets_from_env(os.environ), nbci_policy.POLICY, fetch)
    elif cmd == 'release-key':  # release-key SHA  (cfg in env CFG)
        print(release_key(json.loads(os.environ['CFG']), argv[2]))
    elif cmd == 'ha-probe-script':   # cfg in env CFG -> shell on stdout ('' unless deploy.ha_probe is true)
        print(ha_probe_script(json.loads(os.environ['CFG'])), end='')
    elif cmd == 'vm-contact':   # vm-contact  (cfg in env CFG) -> true/false
        print('true' if vm_contact(json.loads(os.environ['CFG'])) else 'false')
    elif cmd == 'prod-vm-plan':   # prod-vm-plan  (cfg in env CFG) -> plan text ('' when VM contact is allowed)
        print(prod_vm_plan(json.loads(os.environ['CFG'])), end='')
    elif cmd == 'live-guard':   # live-guard  (cfg in env CFG) -> exit 1 with the reason when live steps must not run
        why = live_guard(json.loads(os.environ['CFG']))
        if why:
            print(why, file=sys.stderr)
            return 1
    elif cmd == 'stage':
        print(stage(argv[2], argv[3], argv[4]))
    elif cmd == 'verify':
        miss = verify(argv[2], argv[3])
        if miss:
            print('artifact incomplete, missing: %s' % ', '.join(miss), file=sys.stderr)
            return 1
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv))

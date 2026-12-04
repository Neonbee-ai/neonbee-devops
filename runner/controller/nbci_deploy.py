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
import json, os, re, shutil, subprocess, sys
import nbci_deploy_kinds as K     # nextjs kinds + per-service target VM (kept apart to keep this module's hooks small)

ZERO = '0' * 40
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


def effective_mode(policy, repo, branch):
    """live only when ALL of: policy mode live, repo in live_repos AND its old deploy declared disabled, branch live-capable."""
    d = _deploy(policy)
    ok = (d['mode'] == 'live' and repo in d['live_repos'] and old_deploy_disabled(policy, repo)
          and branch in d['live_branches'])
    return 'live' if ok else 'dry-run'


RE_REPO, RE_SHA = re.compile(r'^[A-Za-z0-9._-]+$'), re.compile(r'^[0-9a-f]{40}$')


def validate_inputs(repo, branch, sha):
    """Dispatch payload values reach shell and checkout: refuse anything but the exact expected shapes. Returns error list."""
    errs = []
    if not RE_REPO.match(repo or '') or repo in ('.', '..'):
        errs.append('repo')
    if branch not in ('develop', 'main'):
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


def handle_pushes(gh, pushes, policy, seen, now, dry, log):
    """Dispatch the central deploy for each pilot push. Never raises (a failed dispatch must not stall the controller;
    the old per-repo workflow still deploys). Returns the plans acted on."""
    done = []
    for p in pushes:
        pl = plan(p, policy)
        if not pl or not fresh(seen, pl, now, _deploy(policy)['dedupe_s']):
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
        done.append(pl)
    return done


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
    """Dev VM keeps the service under /github/neonbee-dev (old workflow: Deploy to Dev)."""
    if branch != 'develop':
        return service_dir
    if service_dir.startswith('/github/neonbee/'):
        return '/github/neonbee-dev/' + service_dir[len('/github/neonbee/'):]
    return service_dir.rstrip('/') + '-dev'


def prev_dir(repo, branch, kind, target):
    """Rollback snapshot. A frontend's lives OUTSIDE the nginx web root (a sibling -prev dir would be publicly served)."""
    if kind == 'vite-mfe':
        return '/var/lib/nbci-deploy/%s-%s-prev' % (repo, branch)
    return target.rstrip('/') + '-prev'


def resolve(repo, branch, policy):
    d = _deploy(policy)
    if repo not in d['central_pilot'] or branch not in d['central_branches']:
        raise SystemExit('%s@%s is not in deploy.central_pilot / central_branches' % (repo, branch))
    svc = d['services'][repo]
    per = dict(svc.get(branch, {}))
    cfg = {k: v for k, v in svc.items() if k not in ('develop', 'main', 'qa')}
    cfg.update(per)
    cfg.update({'repo': repo, 'branch': branch, 'mode': effective_mode(policy, repo, branch),
                'env_target': 'dev' if branch == 'develop' else 'prod',
                'ci_attempts': policy['retries']['npm_ci_attempts'], 'ci_backoff_s': policy['retries']['npm_ci_backoff_s'],
                'health_checks': policy['retries']['health_checks'], 'health_sleep_s': policy['retries']['health_check_sleep_s']})
    if cfg['kind'] == 'backend':
        cfg['target_dir'] = remote_dir(cfg['service_dir'], branch)
        cfg.setdefault('pm2_name', '%s-%s' % (cfg['service_name'], 'dev' if branch == 'develop' else 'prod'))
    elif K.is_kind(cfg['kind']):
        K.resolve_kind(cfg, branch, remote_dir)
    else:
        cfg['target_dir'] = cfg['nginx_root']
    cfg['prev_dir'] = prev_dir(repo, branch, cfg['kind'], cfg['target_dir'])
    cfg['excludes'] = layout(cfg['kind'])['excludes']
    return K.resolve_host(cfg, branch)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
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

"""Deploy -> AQA trigger of the nb-ci controller: pure decisions (no I/O), unit-tested in tests/test_nbci.py.
A successful deploy workflow_run (Dev = develop, a preview = pr-<branch>, main = prod QA orgs only) buys ONE
AQA Spot VM. The VM create contract (service account, startup source, flags) lives in ci/aqa.json and the
trigger stays held until `contract_ready` is true."""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nbci_policy as P  # noqa: E402

PULSE_RE = re.compile(r'^\s*Pulse:\s*(.+?)\s*$', re.I | re.M)
ID_RE = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?', re.I)


def slug(branch):
    return re.sub(r'[^a-z0-9]+', '-', branch.lower()).strip('-')[:40]


def deploy_env(run, cfg):
    """AQA environment for a finished workflow_run, or None when it is not a successful deploy."""
    if run.get('conclusion') != 'success' or run.get('event') not in ('push', 'workflow_dispatch', 'pull_request', 'workflow_run'):
        return None
    name = (run.get('name') or '').lower()
    if not any(w.lower() in name for w in cfg.get('deploy_workflows', ['deploy'])):
        return None
    if any(w.lower() in name for w in cfg.get('ignore_workflows', ['teardown', 'rollback'])):
        return None
    br = run.get('head_branch') or ''
    if 'preview' in name or br.startswith(('feat/', 'fix/')):
        return 'pr-' + slug(br) if br else None      # feat/** and fix/** pushes deploy a preview at pr-<branch-slug>
    if br == 'develop':
        return 'dev'
    if br == 'main':
        return 'prod'
    return None


def red_deploy_env(run, cfg):
    """'dev' | 'prod' when a finished workflow_run is a FAILED deploy of develop/main (previews are not alerted), else None."""
    if run.get('conclusion') != 'failure':
        return None
    env = deploy_env(dict(run, conclusion='success'), cfg)
    return env if env in ('dev', 'prod') else None


def pulse_ids(messages):
    """Pulse task ids from `Pulse: <id>[, <id>]` commit trailers (`Pulse: none` and junk are ignored), de-duplicated in order."""
    out = []
    for m in messages:
        for line in PULSE_RE.findall(m or ''):
            for i in ID_RE.findall(line):
                if i.lower() not in out:
                    out.append(i.lower())
    return out


BUNDLE_DIRS = ('aqa/', 'engine/', 'comb-beeline/e2e/lib/', 'comb-beeline/e2e/journeys/')
BUNDLE_FILES = ('comb-beeline/e2e/package.json',)
BUNDLE_SKIP = ('node_modules', 'sessions', '.aqa-state')


def bundle_path(member):
    """Path inside the AQA bundle for one member of a GitHub tarball (`<owner>-<repo>-<sha>/...`), or None.
    Same selection as neonbee-qa aqa/bundle.sh: aqa/, engine/, e2e lib + journeys + package.json, minus
    node_modules, sessions, .aqa-state and *.test.mjs."""
    rel = member.split('/', 1)[1] if '/' in member else ''
    if not rel or rel.endswith('.test.mjs') or any(p in BUNDLE_SKIP for p in rel.split('/')):
        return None
    if rel in BUNDLE_FILES or any(rel.startswith(d) or rel + '/' == d for d in BUNDLE_DIRS):
        return rel.rstrip('/')
    return None


def gs_split(uri):
    """('bucket', 'object/path') from gs://bucket/object/path."""
    b, _, o = uri[5:].partition('/')
    return b, o


def dedupe_key(repo, sha, kit_sha='', env=''):
    """repo[@env]@sha[@kit_sha]: one AQA run per repo+env+sha. The env is part of the key so the same sha deployed to dev (develop)
    and later to prod (main) is two runs, never one skipped as a duplicate. A neonbee-qa change (new kit sha) allows ONE fresh
    replay of an already-replayed deploy. Without env/kit (legacy callers, lookup failed) those parts are left out."""
    k = '%s@%s@%s' % (repo, env, sha) if env else '%s@%s' % (repo, sha)
    return '%s@%s' % (k, kit_sha) if kit_sha else k


def last_key(repo, env=''):
    """Key of the last-replay result map: (repo, env), so a green dev replay never hides a red prod one (and vice versa)."""
    return '%s@%s' % (repo, env) if env else repo


REQUEUE_BACKOFF_MIN = tuple(P.get('aqa.requeue_backoff_min'))    # env_unhealthy (exit 5): re-queue after each, then one alert


def requeue_plan(retries, now, backoff=REQUEUE_BACKOFF_MIN):
    """(not_before, retries+1) for the next re-queue of an env_unhealthy deploy, or None when the backoff is exhausted."""
    return None if retries >= len(backoff) else (now + backoff[retries] * 60, retries + 1)


def requeue_event(ev, retries, not_before):
    """The original deploy event, held until not_before; carries the retry count so the next exit 5 backs off further."""
    return dict(ev, retries=retries, not_before=not_before)


def unrecord(state, key, today):
    """Undo record(): the deploy may trigger again and the attempt does not consume the daily cap."""
    state.get('done', {}).pop(key, None)
    days = state.get('days', {})
    if days.get(today, 0) > 0:
        days[today] -= 1


def kit_for(ev, last, kit_sha, env=''):
    """The kit sha that goes into this event's dedupe key. A neonbee-qa change re-replays an already-replayed deploy only when
    the repo's LAST replay was not green, or the event is a manual backfill; green repos keep the legacy repo@sha key
    (so one kit merge never re-runs every recent deploy and burns the daily cap)."""
    if not kit_sha:
        return ''
    repo, last = ev.get('repo'), last or {}
    lk = last_key(repo, env) if last_key(repo, env) in last else repo       # legacy per-repo entries still count until replaced
    return kit_sha if ev.get('backfill') or (lk in last and last[lk] != 'pass') else ''


def record_last(last, repo, env, what):
    """Store the last replay result under (repo, env) and drop the legacy per-repo entry (it belongs to no env)."""
    last[last_key(repo, env)] = what
    if env:
        last.pop(repo, None)


def cap_for(ev, cap):
    """Daily cap for this event: a manual backfill (a human ran `nbci.py aqa ...`) is exempt; automatic events keep the cap."""
    return 10 ** 9 if ev.get('backfill') else cap


def may_trigger(state, key, today, cap, legacy='', target='', target_cap=0):
    """(ok, reason): one AQA VM per repo+env+sha ever, and at most `cap` per UTC day. `legacy` = the pre-env key of the same deploy
    (dedupe_key without env): a run recorded under it before the rollout still counts as done, so the new key format causes no replay storm."""
    if key in state.get('done', {}) or (legacy and legacy in state.get('done', {})):
        return False, 'duplicate'
    if state.get('days', {}).get(today, 0) >= cap:
        return False, 'daily cap'
    if target and target_cap and state.get('tdays', {}).get(today, {}).get(target, 0) >= target_cap:
        return False, 'target cap'                 # per (repo, env): the global cap cannot be used up by a few repos
    return True, ''


def target_of(ev, cfg):
    """(repo, env) key of a pending deploy event: the unit the per-target daily cap and the fairness order count in."""
    return last_key(ev['repo'], deploy_env(ev['run'], cfg) or '')


def order_pending(pending, state, cfg):
    """Least-recently-run target first (never-run = 0), so when the daily cap runs out it is the busy repos that wait. Stable."""
    tlast = state.get('tlast', {})
    return sorted(pending, key=lambda ev: tlast.get(target_of(ev, cfg), 0))


def record(state, key, today, now, target=''):
    state.setdefault('done', {})[key] = now
    days = state.setdefault('days', {})
    days[today] = days.get(today, 0) + 1
    if target:
        td = state.setdefault('tdays', {}).setdefault(today, {})
        td[target] = td.get(target, 0) + 1
        state.setdefault('tlast', {})[target] = now
    for k in [k for k, t in state['done'].items() if now - t > 14 * 86400]:
        del state['done'][k]
    for d in [d for d in days if d < today][:-7]:
        del days[d]
    td_all = state.get('tdays', {})
    for d in [d for d in td_all if d < today]:
        del td_all[d]


def aqa_env(env):
    """The AQA VM knows dev|prod only: a preview (pr-<slug>) counts as dev with its own base host."""
    return 'prod' if env == 'prod' else 'dev'


def base_url(env, domain='skyoffice360.com'):
    return 'https://%s.%s' % (env, domain) if env.startswith('pr-') else ''


def sizing(n_tasks, ci_waiting=0):
    """(machine, workers): e2-standard-2 up to 5 tasks, then 4 and 8 vCPU with aqa-workers = nproc. While CI jobs
    wait for a VM the AQA VM stays e2-standard-2 (the 2 vCPU AQA reserve), so AutoQA never takes CI's quota."""
    if n_tasks <= 5 or ci_waiting > 0:
        return 'e2-standard-2', None
    return ('e2-standard-4', 4) if n_tasks <= 15 else ('e2-standard-8', 8)


def vm_name(env, sha, n=1):
    return 'aqa-%s-%s-%d' % (aqa_env(env), sha[:8], n)


def pass_stage(env, cfg):
    return (cfg.get('pass_stage') or {}).get('pr' if env.startswith('pr-') else aqa_env(env), '')


def metadata(env, sha, bundle, ids, commits, evidence, stage, repo='', workers=None, shard='', dry=False, backfill=False, gh_token=''):
    items = {'aqa-env': aqa_env(env), 'aqa-sha': sha, 'aqa-bundle': bundle, 'aqa-tasks': ','.join(ids), 'aqa-commits': commits if isinstance(commits, str) else ','.join(commits),
             'aqa-evidence': evidence, 'aqa-pass-stage': stage, 'aqa-repo': repo, 'aqa-base': base_url(env),
             'aqa-workers': str(workers) if workers else '', 'aqa-shard': shard, 'aqa-dry': '1' if dry else '',
             'aqa-backfill': '1' if backfill else '',
             P.get('aqa.gh_token.metadata_key'): gh_token}   # gh_token: repo-scoped contents:read, 1h; vm-startup.sh exports it as GH_TOKEN for aqa/gh.mjs. Never log `items`.
    # backfill: a human replayed an old deploy on purpose; neonbee-qa never reopens a closed bug for it
    return [{'key': k, 'value': v} for k, v in items.items() if v != '']


def gh_token_for(gh, repo, log):
    """Repo-scoped read-only installation token for one AQA VM, or '' when it cannot be minted (the VM then falls back to
    the aqa-GH_TOKEN secret if it exists, else unauthenticated note-only). Scope + permissions come from policy aqa.gh_token.
    The token is returned to the caller only: this function logs the repo and the error class, never the token."""
    if not repo:
        return ''
    try:
        return gh.scoped_token(repo, dict(P.get('aqa.gh_token.permissions')))
    except Exception as e:
        log('aqa gh token not minted', repo, str(e)[:80])
        return ''



def vm_body(cfg, name, zone, items, stem):
    """Instance body from the AQA contract in ci/aqa.json: Spot, no static IP, boot disk deleted with the VM.
    Hard life = ci/policy.json vm.max_run_s.aqa_vm (GCE maxRunDuration)."""
    sa = cfg.get('service_account')
    meta = list(items)
    machine = cfg.get('machine', 'e2-standard-2')
    if cfg.get('startup_script'):
        meta.append({'key': 'startup-script', 'value': cfg['startup_script']})
    return {'name': name, 'machineType': 'zones/%s/machineTypes/%s' % (zone, machine),
            'labels': {stem: '1', 'nb-class': 'aqa'},
            'scheduling': {'provisioningModel': 'SPOT', 'instanceTerminationAction': 'DELETE', 'automaticRestart': False,
                           'onHostMaintenance': 'TERMINATE', 'maxRunDuration': {'seconds': P.get('vm.max_run_s.aqa_vm')}},
            'disks': [{'boot': True, 'autoDelete': True, 'initializeParams': {
                'sourceImage': cfg.get('image', 'projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64'),   # stock Ubuntu: vm-startup.sh is written for it; the nb-ci-runner image powers off when it finds no JIT config
                'diskSizeGb': str(cfg.get('disk_gb', 30)), 'diskType': 'zones/%s/diskTypes/%s' % (zone, cfg.get('disk_type', 'pd-balanced')), 'labels': {stem: '1'}}}],
            'networkInterfaces': [{'network': 'global/networks/default', 'accessConfigs': [{'type': 'ONE_TO_ONE_NAT', 'name': 'External NAT'}]}],
            'serviceAccounts': [{'email': sa, 'scopes': cfg.get('scopes', ['https://www.googleapis.com/auth/cloud-platform'])}] if sa else [],
            'metadata': {'items': meta}}


def recent_deploy_events(runs, now, window_s=7200):
    """Reconcile safety net for missed/lost workflow_run webhooks: successful runs of one repo finished inside the
    window, as trigger events (the repo+sha dedupe makes repeats harmless)."""
    import calendar, time as _t
    out = []
    for r in runs or []:
        if r.get('conclusion') != 'success':
            continue
        try: t = calendar.timegm(_t.strptime(r.get('updated_at') or '', '%Y-%m-%dT%H:%M:%SZ'))
        except ValueError: continue
        if now - t < window_s:
            out.append({'repo': (r.get('repository') or {}).get('name', ''), 'run': {k: r.get(k) for k in (
                'id', 'name', 'event', 'conclusion', 'head_branch', 'head_sha', 'workflow_id', 'html_url')}})
    return out


def merge_pending(pending, extra, done, kit_sha='', last=None, cfg=None):
    """pending + extra, one event per repo+env+sha+kit, skipping those that already had their AQA run. cfg = AQA config (derives each event's env)."""
    seen, out = set(done or {}), []
    for e in list(pending) + list(extra):
        env = (deploy_env(e['run'], cfg) or '') if cfg is not None else ''
        sha, kit = e['run'].get('head_sha') or '', kit_for(e, last, kit_sha, env)
        k = dedupe_key(e['repo'], sha, kit, env)
        if k in seen or dedupe_key(e['repo'], sha, kit) in seen:
            continue
        seen.add(k); out.append(e)
    return out


def gate_blocks(check_runs):
    """Reason AQA must not run for a sha, from its check runs: the newest 'Gate' (reusable 'gate / Gate' or 'Gate')
    failed, was cancelled, or has not finished. '' = no Gate exists (nothing to wait for) or it passed."""
    gates = sorted([c for c in check_runs if c.get('name') in ('gate / Gate', 'Gate')], key=lambda c: c.get('id', 0))
    if not gates:
        return ''
    g = gates[-1]
    if g.get('status') != 'completed':
        return 'gate pending'
    return '' if g.get('conclusion') == 'success' else 'gate %s' % g.get('conclusion')


AUTOFIX_STATES = ('bug', 'infra', 'spec_error', 'quarantined', 'missing_spec')
AUTOFIX_KEEP = ('title', 'verdict', 'reason', 'error', 'url', 'pageText', 'spec', 'src')


def summary_from_tgz(data):
    """out/summary.json from an AQA evidence.tgz (bytes) -> dict, {} when absent. Reads only that member."""
    import io, tarfile
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as t:
            m = next((m for m in t.getmembers() if m.isfile() and m.name.lstrip('./') == 'out/summary.json'), None)
            return json.loads(t.extractfile(m).read()) if m else {}
    except Exception:
        return {}


def autofix_payload(run, res, summary, max_cases=80, max_bytes=60000):
    """repository_dispatch client_payload for neonbee-devops aqa-autofix after a red Dev replay, or None.
    Only Dev (Live runs are never auto-fixed), only when result.json counts a non-pass state. Pure."""
    if not isinstance(res, dict) or (run or {}).get('env') != 'dev' or not any(int(res.get(k) or 0) for k in AUTOFIX_STATES):
        return None
    cases = []
    for s in (summary or {}).get('summary') or []:
        for c in s.get('cases') or []:
            if c.get('verdict') in ('pass', 'flaky'):
                continue
            row = {k: (str(c[k])[:300] if isinstance(c[k], str) else c[k]) for k in AUTOFIX_KEEP if c.get(k) is not None}
            row.setdefault('src', str(s.get('id') or '')[:8])
            cases.append(row)
    p = {'repo': run.get('repo', ''), 'sha': run.get('sha', ''), 'env': 'dev', 'evidence': run.get('evidence', ''),
         'tasks': list(run.get('tasks') or [])[:10], 'cases': cases[:max_cases]}
    while len(json.dumps(p)) > max_bytes and p['cases']:
        p['cases'].pop()
    return p

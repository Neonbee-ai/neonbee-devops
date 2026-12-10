"""Continuous merge train (develop) + gated promotion develop -> main, for the nb-ci controller (API-only: gh + GCS).

Train: every open non-draft PR to develop in the train orgs whose checks are all green and that is mergeable merges
by itself (`gh pr merge --squash --match-head-commit <sha>`, never --admin). No label, no deadline. Skips: repo
neonbee-devops, labels hold / do-not-merge / needs-migration, any database/migrations or *.sql file, drafts,
conflicts, red or pending checks. Up to `cap` PRs merge per tick in parallel, at most one per repo (a second merge
in the same repo would race the first one's new develop head), Shell (so360-shell-fe) first.

Promote (switch nbci-promote-main, default off): develop head D of a repo goes to main only when AutoQA on Dev
recorded a fully green result.json for exactly D (gs://.../replay/dev/<D>/result.json; see aqa_verdict_why: cases > 0,
zero fail/infra/spec-error/quarantined/missing_spec/blocked_by_cf, exit 3/4 never green), the Pulse project has 0 open
P0/P1 tasks, and the develop->main PR checks are all green. not_tested, failed, missing or another sha never promote. After the main merge the Live AutoQA result for the main sha must pass,
else one alert (nbci_alert -> Pulse alert task + Teams). Pure decisions are module functions; I/O goes through the
`GH` / `Store` objects so tests inject fakes."""
import json, os, re, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nbci_gate as G
import nbci_policy
from concurrent.futures import ThreadPoolExecutor

E = os.environ.get
FIRST_REPO = 'so360-shell-fe'
SKIP_REPOS = {'neonbee-devops'}
HOLD_LABELS = {'hold', 'do-not-merge', 'needs-migration'}
# never merged by the train (canaries / hand-held PRs), plus MT_SKIP_PRS="repo#n,repo#n"
SKIP_PRS = {'so360-accounting-fe#127', 'so360-accounting-fe#128', 'neonbee-website#12'} | \
    {x.strip() for x in (os.environ.get('MT_SKIP_PRS') or '').split(',') if x.strip()}
CLEAN = ('CLEAN', 'HAS_HOOKS')
LIVE_WAIT_S = 90 * 60            # no Live AQA result this long after the main merge -> alert


def log(*a):
    print(time.strftime('[%H:%M:%S]'), *a, flush=True)


# ── pure decisions ────────────────────────────────────────────────────────────────────────────────
def plan(env):
    """(train?, promote?, why) from /etc/merge-train.env values."""
    train = (env.get('MT_TRAIN') or 'develop').strip().lower() == 'develop'
    promote = (env.get('MT_PROMOTE') or 'off').strip().lower() == 'on'
    return train, promote and train, 'merge train %s, promote main %s' % ('develop' if train else 'off', 'on' if promote and train else 'off')


def is_migration(path):
    return bool(re.search(r'(^|/)database/migrations/', path) or path.lower().endswith('.sql'))


def checks_state(rollup):
    """'green' | 'pending' | 'failed' | 'none' from a gh statusCheckRollup."""
    items = rollup or []
    if not items:
        return 'none'
    done_ok = pending = failed = 0
    for c in items:
        if c.get('__typename') == 'StatusContext':
            st = c.get('state')
            if st in ('PENDING', 'EXPECTED'): pending += 1
            elif st == 'SUCCESS': done_ok += 1
            else: failed += 1
        elif c.get('status') != 'COMPLETED':
            pending += 1
        elif c.get('conclusion') in ('SUCCESS', 'SKIPPED', 'NEUTRAL'):
            done_ok += 1
        else:
            failed += 1
    return 'failed' if failed else 'pending' if pending else 'green'


def pr_verdict(repo, pr, files, policy=None, gate=None):
    """(eligible, reason) for one open PR. Gated repos (policy gate.central_pilot) also need `gate` (G.fetch_state of the exact head sha: central gate.yml run) == success."""
    policy = policy or nbci_policy.POLICY
    if repo in SKIP_REPOS:
        return False, 'repo %s is merged by hand' % repo
    if '%s#%s' % (repo, pr.get('number')) in SKIP_PRS:
        return False, 'PR held by hand (SKIP_PRS)'
    if pr.get('state') != 'OPEN' or pr.get('baseRefName') != 'develop':
        return False, 'not an open PR to develop'
    if pr.get('isDraft'):
        return False, 'draft'
    held = HOLD_LABELS & {l.get('name', '').lower() for l in pr.get('labels') or []}
    if held:
        return False, 'label ' + ','.join(sorted(held))
    mig = [f for f in files if is_migration(f)]
    if mig:
        return False, 'migration/sql: ' + ', '.join(mig[:3])
    cs = checks_state(pr.get('statusCheckRollup'))
    if cs != 'green':
        return False, 'checks ' + cs
    gok, gwhy = G.merge_ok(repo, gate, policy)
    if not gok:
        return False, gwhy
    if pr.get('mergeable') != 'MERGEABLE' or pr.get('mergeStateStatus') not in CLEAN:
        return False, 'not mergeable: %s/%s' % (pr.get('mergeable'), pr.get('mergeStateStatus'))
    return True, 'green'


def order_prs(items):
    """items: dicts with repo + createdAt. Shell first, then oldest first."""
    return sorted(items, key=lambda i: (i['repo'] != FIRST_REPO, i.get('createdAt') or ''))


def pick(items, cap):
    """Ordered eligible items -> the ones that merge this tick: one per repo, at most cap."""
    out, seen = [], set()
    for i in order_prs(items):
        if i['repo'] in seen:
            continue
        seen.add(i['repo']); out.append(i)
        if len(out) >= cap:
            break
    return out


COUNT_KEYS = ('cases', 'pass', 'flaky', 'fail', 'bug', 'infra', 'spec_error', 'quarantined', 'missing_spec', 'blocked_by_cf')
MUST_BE_ZERO = ('fail', 'bug', 'infra', 'spec_error', 'quarantined', 'missing_spec', 'blocked_by_cf')


def aqa_verdict_why(res, sha):
    """(verdict, reason). verdict: 'passed' | 'not_tested' | 'failed' | 'missing' | 'stale'.
    Strict (Cloud-only loop): green ONLY when exit 0, state pass, cases > 0 and zero fail/bug/infra/spec-error/quarantined/
    missing_spec/blocked_by_cf. Exit 3 (Pulse writes spooled) and 4 (not tested) are never green. A result without the
    per-state counts (an older replay) is never green either: a pass nobody can verify does not promote."""
    if not isinstance(res, dict) or not res:
        return 'missing', 'no result.json'
    if res.get('sha') and res['sha'] != sha:
        return 'stale', 'result is for another sha'
    try: code = int(res['exit']) if 'exit' in res else None
    except (TypeError, ValueError): code = -1
    if res.get('state') == 'not_tested' or code == 4:
        return 'not_tested', 'not tested (exit 4 / state not_tested)'
    if code is None and res.get('state') in ('passed', 'pass'):
        code = 0
    if code != 0:
        return 'failed', 'exit %s' % res.get('exit')              # includes 3: Pulse writes still spooled
    if res.get('state') not in ('pass', 'passed'):
        return 'failed', 'state %s' % res.get('state')
    for k in COUNT_KEYS:
        if not isinstance(res.get(k), int) or isinstance(res.get(k), bool):
            return 'failed', 'result has no %s count' % k
    if res['cases'] <= 0:
        return 'not_tested', '0 cases executed'
    bad = ['%s=%s' % (k, res[k]) for k in MUST_BE_ZERO if res[k]]
    return ('failed', ', '.join(bad)) if bad else ('passed', '%d cases' % res['cases'])


def aqa_verdict(res, sha):
    return aqa_verdict_why(res, sha)[0]


def is_open_p01(status, priority, tags):
    """An open (not done) task counts as P0/P1 when tagged P0/P1 or its priority is Critical/Urgent/P0/P1."""
    if (status or '').lower() in ('done', 'released'):
        return False
    t = {x.strip().lower() for x in (tags or '').split(',')}
    return bool(t & {'p0', 'p1'}) or (priority or '').strip().lower() in ('critical', 'urgent', 'p0', 'p1')


P01_LINE = re.compile(r'^\[(?P<status>[a-z_]+)\]\s*·\s*(?P<id>[0-9a-f]{8})\s*·.*·\s*(?P<prio>[A-Za-z0-9]+)(?:\s*·\s*tags:(?P<tags>\S*))?\s*$')
P01_STATUSES = ('not_started', 'ready', 'in_progress', 'in_review')
P01_DAYS, P01_PAGES = 30, 15


def count_open_p01(call, project='f0df5df0', now=None):
    """Open P0/P1 tasks of the Pulse project updated in the last P01_DAYS days: (count, ids). `call(tool, args)` returns
    text. Raises when a status has more than P01_PAGES x 200 tasks in the window or Pulse fails: the caller fails closed."""
    since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime((now or time.time()) - P01_DAYS * 86400))
    ids = []
    for status in P01_STATUSES:
        cursor = None
        for _ in range(P01_PAGES + 1):
            args = {'project_id': project, 'status': status, 'limit': 200, 'updated_after': since, 'max_chars': 20000,
                    'fields': ['status', 'id', 'title', 'priority', 'tags']}
            if cursor: args['cursor'] = cursor
            text = call('list_my_tasks', args)
            for line in text.splitlines():
                m = P01_LINE.match(line.strip())
                if m and is_open_p01(m.group('status'), m.group('prio'), m.group('tags')):
                    ids.append(m.group('id'))
            nxt = re.search(r'next_cursor=(\S+?)\]?\s*(?:\u2014|-|$)', text)
            if not nxt:
                break
            cursor = nxt.group(1)
        else:
            raise RuntimeError('more than %d pages of %s tasks' % (P01_PAGES, status))
    return len(ids), ids


def promote_gate(dev_verdict):
    """(ok, reason): only a real Dev pass promotes."""
    return (True, 'Dev AutoQA passed') if dev_verdict == 'passed' else (False, 'Dev AutoQA %s' % dev_verdict)


def live_check(rec, verdict, now):
    """'verified' | 'alert' | 'wait' for a promoted record {merged: epoch} given the Live AQA verdict."""
    if verdict == 'passed':
        return 'verified'
    if verdict in ('failed', 'not_tested', 'stale'):
        return 'alert'
    return 'alert' if now - rec['merged'] > LIVE_WAIT_S else 'wait'


# ── I/O ───────────────────────────────────────────────────────────────────────────────────────────
class GH:
    def __init__(self, orgs, extra_repos=()):
        self.orgs, self.extra = orgs, list(extra_repos)

    def run(self, *a):
        r = subprocess.run(('gh',) + a, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout).strip()[:400])
        return r.stdout

    def j(self, *a):
        return json.loads(self.run(*a) or 'null')

    def open_prs(self):
        out = []
        for o in self.orgs:
            for p in self.j('search', 'prs', '--owner', o, '--state', 'open', '--limit', '200', '--json', 'repository,number') or []:
                out.append((p['repository']['nameWithOwner'], p['number']))
        return out

    def view(self, repo, n):
        return self.j('pr', 'view', str(n), '-R', repo, '--json',
                      'number,state,isDraft,baseRefName,headRefOid,mergeable,mergeStateStatus,labels,statusCheckRollup,createdAt,url,mergeCommit')

    def gate_state(self, repo, sha, pr=None):
        """nb-gate state of exactly `sha` from the central gate.yml runs started by the nbci App (None for a non-gated repo). `repo` = owner/name."""
        return G.fetch_state(lambda p: self.j('api', p), repo.split('/')[-1], sha, nbci_policy.POLICY, pr)

    def files(self, repo, n):
        return [x for x in self.run('api', '--paginate', 'repos/%s/pulls/%s/files?per_page=100' % (repo, n), '-q', '.[].filename').split('\n') if x]

    def merge(self, repo, n, sha, method):
        try:
            self.run('pr', 'merge', str(n), '-R', repo, '--' + method, '--match-head-commit', sha)   # never --admin
            return True, ''
        except RuntimeError as e:
            return False, str(e).split('\n')[0]

    def repos(self):
        if self.extra:
            return self.extra
        out = []
        for o in self.orgs:
            out += ['%s/%s' % (o, r['name']) for r in self.j('repo', 'list', o, '--no-archived', '--limit', '300', '--json', 'name') or []
                    if r['name'].startswith('so360-') and r['name'] not in SKIP_REPOS]
        return out

    def develop_state(self, repo):
        """(develop head sha, commits develop is ahead of main, files changed) or None when a branch is missing."""
        try:
            c = self.j('api', 'repos/%s/compare/main...develop' % repo)
        except RuntimeError:
            return None
        return c['commits'][-1]['sha'] if c.get('commits') else None, c.get('ahead_by', 0), [f['filename'] for f in c.get('files', [])]

    def develop_head(self, repo):
        return self.run('api', 'repos/%s/commits/develop' % repo, '-q', '.sha').strip()

    def promo_pr(self, repo):
        l = self.j('pr', 'list', '-R', repo, '--base', 'main', '--head', 'develop', '--state', 'open', '--json', 'number')
        return l[0]['number'] if l else None

    def open_promo_pr(self, repo, body):
        self.run('pr', 'create', '-R', repo, '--base', 'main', '--head', 'develop', '--title',
                 'release: develop -> main (AutoQA Dev passed)', '--body', body)


class Store:
    """AQA results (GCS), alerts and the small state file."""
    def __init__(self, gcp, home, bucket_tpl, alert, pulse=None):
        self.gcp, self.home, self.tpl, self._alert, self._pulse = gcp, home, bucket_tpl, alert, pulse

    def open_p01(self):
        """(count, ids) of open P0/P1 Pulse tasks; raises when Pulse cannot be read (promotion then holds)."""
        if not self._pulse:
            raise RuntimeError('no Pulse client')
        return count_open_p01(self._pulse().call)

    def aqa_result(self, env, sha):
        b, _, path = (self.tpl.format(env=env, sha=sha, repo='')[5:]).partition('/')
        try:
            return self.gcp.storage_json(b, path.rstrip('/') + '/result.json')
        except RuntimeError as e:
            if ' 404 ' in str(e):
                return None
            raise

    def alert(self, text):
        self._alert(text)

    def load(self):
        try:
            return json.load(open(os.path.join(self.home, 'state.json')))
        except (OSError, ValueError):
            return {'promoted': {}, 'alerted': {}}

    def save(self, st):
        os.makedirs(self.home, exist_ok=True)
        p = os.path.join(self.home, 'state.json')
        json.dump(st, open(p + '.tmp', 'w')); os.replace(p + '.tmp', p)


# ── ticks ─────────────────────────────────────────────────────────────────────────────────────────
def train_tick(gh, cap=10, dry=False):
    """Merge the eligible develop PRs; returns [(repo, n, sha)] merged (or, dry, that would merge)."""
    def look(rn):
        repo, n = rn
        try:
            pr = gh.view(repo, n)
            if pr.get('baseRefName') != 'develop' or repo.split('/')[-1] in SKIP_REPOS:
                return None
            green = checks_state(pr.get('statusCheckRollup')) == 'green'
            ok, why = pr_verdict(repo.split('/')[-1], pr, gh.files(repo, n) if green else [],
                                 gate=gh.gate_state(repo, pr['headRefOid'], pr.get('number')) if green and G.gated(nbci_policy.POLICY, repo.split('/')[-1]) else None)
            log('pr', repo, n, 'ok' if ok else 'skip: ' + why)
            return {'repo': repo, 'n': n, 'sha': pr['headRefOid'], 'createdAt': pr.get('createdAt')} if ok else None
        except Exception as e:
            log('pr error', repo, n, str(e)[:120]); return None
    with ThreadPoolExecutor(max_workers=cap) as ex:
        cands = [c for c in ex.map(look, gh.open_prs()) if c]
    for c in cands:                      # pick() orders on the bare repo name
        c['full'] = c['repo']; c['repo'] = c['repo'].split('/')[-1]
    chosen = pick(cands, cap)

    def go(c):
        if dry:
            log('DRY merge', c['full'], c['n']); return c
        ok, why = gh.merge(c['full'], c['n'], c['sha'], 'squash')
        log('merged' if ok else 'merge refused', c['full'], c['n'], why)
        return c if ok else None
    with ThreadPoolExecutor(max_workers=cap) as ex:
        return [(c['full'], c['n'], c['sha']) for c in ex.map(go, chosen) if c]


def promote_tick(gh, store, now=None, dry=False):
    """Promote every repo whose develop head has a real Dev AQA pass; verify Live for earlier promotions."""
    now = now or time.time()
    st = store.load(); acts = []; p01 = None
    for repo, rec in list(st['promoted'].items()):                     # Live check of earlier promotions
        if rec.get('done'):
            continue
        v = aqa_verdict(store.aqa_result('prod', rec['main_sha']), rec['main_sha'])
        what = live_check(rec, v, now)
        if what == 'verified':
            rec['done'] = 'verified'; acts.append((repo, 'live verified'))
        elif what == 'alert':
            rec['done'] = 'alerted'; acts.append((repo, 'live ' + v))
            if not dry:
                store.alert('Live AutoQA %s for %s@%s after promotion develop->main (Live may be broken; evidence replay/prod/%s)' % (v, repo, rec['main_sha'][:8], rec['main_sha'][:12]))
    for repo in gh.repos():
        try:
            ds = gh.develop_state(repo)
            if not ds or not ds[1]:
                continue
            head, _, files = ds
            if any(is_migration(f) for f in files):
                log('promote skip', repo, 'migration/sql in develop..main'); continue
            if st['promoted'].get(repo, {}).get('dev_sha') == head:
                continue
            v, v_why = aqa_verdict_why(store.aqa_result('dev', head), head)
            ok, why = promote_gate(v)
            if not ok:
                log('promote hold', repo, why, v_why); continue
            if p01 is None:                                            # once per tick, only when a repo is otherwise ready
                try: p01 = store.open_p01()
                except Exception as e: p01 = (-1, [str(e)[:80]])
            if p01[0] != 0:
                log('promote hold', repo, 'open P0/P1 in Pulse: %s' % ('unreadable (%s)' % p01[1][0] if p01[0] < 0 else '%d (%s)' % (p01[0], ','.join(p01[1][:5])))); continue
            n = gh.promo_pr(repo)
            if not n:
                acts.append((repo, 'open PR'))
                if not dry: gh.open_promo_pr(repo, 'Promotes develop %s: Dev AutoQA result "passed" for this exact sha.' % head)
                continue
            pr = gh.view(repo, n)
            if pr['headRefOid'] != head or checks_state(pr.get('statusCheckRollup')) != 'green' or pr.get('mergeStateStatus') not in CLEAN:
                log('promote wait', repo, 'PR checks/head'); continue
            gok, gwhy = G.merge_ok(repo.split('/')[-1], gh.gate_state(repo, head, n) if G.gated(nbci_policy.POLICY, repo.split('/')[-1]) else None, nbci_policy.POLICY)
            if not gok:
                log('promote wait', repo, gwhy); continue
            if dry:
                acts.append((repo, 'would merge #%s' % n)); continue
            ok, why = gh.merge(repo, n, head, 'merge')
            if not ok:
                log('promote merge refused', repo, why); continue
            after = gh.view(repo, n)
            st['promoted'][repo] = {'dev_sha': head, 'main_sha': (after.get('mergeCommit') or {}).get('oid', ''), 'merged': now, 'n': n}
            acts.append((repo, 'promoted #%s' % n))
        except Exception as e:
            log('promote error', repo, str(e)[:160])
    if not dry:
        store.save(st)
    return acts


def main():
    train, promote, why = plan(os.environ)
    log(why)
    if not train:
        return 0
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from nbci_io import GCP
    import nbci_alert, nb_pulse
    orgs = [o for o in (E('MT_ORGS') or 'Neonbee-ai').split(',') if o]
    gh = GH(orgs, [r for r in (E('MT_REPOS') or '').split(',') if r])
    dry = E('DRY') == '1'
    done = train_tick(gh, int(E('MT_CAP') or 10), dry)
    log('train merged %d' % len(done))
    if promote:
        gcp = GCP(E('GCP_PROJECT', 'gen-lang-client-0521938031'))
        store = Store(gcp, E('MT_HOME', '/var/lib/merge-train'), E('MT_EVIDENCE') or 'gs://neonbee-aqa-0521938031/replay/{env}/{sha}',
                      lambda t: nbci_alert.send(t, gcp, dry),
                      pulse=lambda: nb_pulse.MCP(E('PULSE_MCP_URL') or 'https://pulse.moonhive.in/mcp', gcp.secret('nbci-pulse-token').strip()))
        for a in promote_tick(gh, store, dry=dry):
            log('promote', *a)
    return 0


if __name__ == '__main__':
    sys.exit(main())

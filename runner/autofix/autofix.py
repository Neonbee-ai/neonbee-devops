#!/usr/bin/env python3
"""AQA auto-fix orchestrator (Pulse c37bea05), run by .github/workflows/aqa-autofix.yml. Never prints a secret.

  plan     payload.json (from the controller's repository_dispatch, or workflow_dispatch) -> plan.json + job outputs:
           tiers per case, kill switch, daily cap, attempts per bug (<= MAX_ATTEMPTS), Pulse bug ids per case
  pulse    comment on / move Pulse tasks:  autofix.py pulse <task> <stage|-> <message>
  teams    one Teams message (NBCI_TEAMS_WEBHOOK; empty = skip)
  body     the draft PR body for one product repo: autofix.py body plan.json <repo>

Env: AQA_AUTOFIX (on|off|dry, default off), AQA_AUTOFIX_DAILY_USD (30), AQA_AUTOFIX_RUN_USD (product 6 + kit 2),
PULSE_TOKEN, GH_TOKEN (cross-repo, read PRs), GITHUB_TOKEN (this repo's runs), GITHUB_OUTPUT."""
import hashlib, json, os, re, sys, time, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, '..', 'controller'))
import tiers  # noqa: E402

E = os.environ.get
ORG = 'Neonbee-ai'
MAX_ATTEMPTS = 2
LABEL = 'aqa-autofix'
PRODUCT_USD, KIT_USD, CLASSIFY_USD = float(E('AQA_AUTOFIX_PRODUCT_USD') or 6), float(E('AQA_AUTOFIX_KIT_USD') or 2), 0.2
REVIEW_STAGE = E('AQA_AUTOFIX_REVIEW_STAGE') or 'pr_develop'
PROD_TENANT_GUARD = re.compile(r'cacooon|abc org|3cf1c619|8317fe18', re.I)   # never acted on, whatever the tier


def case_key(title):
    return hashlib.sha1(str(title).encode()).hexdigest()[:10]


def switch(v):
    v = (v or 'off').strip().lower()
    return v if v in ('on', 'dry') else 'off'


def runs_allowed(daily_usd, run_usd):
    """How many agent runs fit the daily $ cap (each run can spend at most run_usd). Pure."""
    return max(0, int(daily_usd // run_usd)) if run_usd > 0 else 0


def attempts_of(prs, key):
    """Earlier auto-fix attempts for one case = PRs (any state) labelled aqa-autofix whose body carries its key."""
    return sum(1 for p in prs if LABEL in [l.get('name') for l in p.get('labels') or []]
               and ('aqa-autofix-case: ' + key) in (p.get('body') or ''))


def bug_ids(subtasks_text):
    """get_subtasks output -> {normalised case title: bug id} for open [AQA] bugs. Accepts the text list
    ('[status] · id · [AQA] title aqa:key · ...', any separator) or JSON ([{id,title,status}] or {tasks|subtasks:[...]})."""
    out, rows = {}, []
    try:
        j = json.loads(subtasks_text)
        rows = j if isinstance(j, list) else (j.get('tasks') or j.get('subtasks') or j.get('items') or [])
        rows = [(str(r.get('status') or ''), str(r.get('id') or '')[:8], str(r.get('title') or '')) for r in rows if isinstance(r, dict)]
    except (ValueError, TypeError, AttributeError):
        for line in (subtasks_text or '').splitlines():
            m = re.search(r'\b([0-9a-f]{8})(?:-[0-9a-f-]{27})?\b.*?(\[AQA\].*)$', line)
            st = re.search(r'\[(\w+)\]', line)
            if m:
                rows.append((st.group(1) if st else '', m.group(1), m.group(2)))
    for status, tid, title in rows:
        m = re.match(r'\[AQA\]\s*(.+?)\s+aqa:[0-9a-f]{6,}', title)
        if m and status.lower() not in ('done', 'cancelled', 'closed'):
            out[norm(m.group(1))] = tid
    return out


def norm(t):
    return re.sub(r'\W+', ' ', str(t)).strip().lower()


def build_plan(payload, task_tags=None, bugs=None, prs_by_repo=None, mode='off', allowed_runs=1):
    """Pure core of `plan`. -> dict with per-tier work, the reasons, and what was held back."""
    task_tags, bugs, prs_by_repo = task_tags or {}, bugs or {}, prs_by_repo or {}
    repo = payload.get('repo') or ''
    out = {'mode': mode, 'repo': repo, 'sha': payload.get('sha', ''), 'env': payload.get('env', ''),
           'evidence': payload.get('evidence', ''), 'product': {}, 'kit': [], 'human': [], 'unknown': [], 'held': []}
    if payload.get('env') == 'prod':
        out['held'].append('prod run: classification only, no agent acts on Live')
    for c in payload.get('cases') or []:
        if PROD_TENANT_GUARD.search(json.dumps(c)):
            out['human'].append(dict(c, tier='human', why='mentions a real tenant (Cacooon/ABC): never automated')); continue
        src = str(c.get('src') or (payload.get('tasks') or [''])[0])[:8]
        t, why = tiers.tier(c, {'tags': task_tags.get(src, [])})
        if t == 'skip':
            continue
        row = dict(c, tier=t, why=why, src=src, key=case_key(c.get('title')), bug=bugs.get(norm(c.get('title'))))
        if t == 'product':
            n = attempts_of(prs_by_repo.get(repo, []), row['key'])
            if n >= MAX_ATTEMPTS:
                out['human'].append(dict(row, tier='human', why='%d auto-fix attempts already: human' % n)); continue
            row['attempt'] = n + 1
            out['product'].setdefault(repo, []).append(row)
        elif t in ('spec', 'infra'):
            out['kit'].append(row)
        else:
            out[t].append(row)
    agents = len(out['product']) + (1 if out['kit'] else 0)
    if mode != 'on' or payload.get('env') == 'prod':
        out['held'].append('switch %s: no agent runs' % mode if mode != 'on' else 'prod')
        out['run_product'], out['run_kit'] = [], False
    elif agents > allowed_runs:
        out['held'].append('daily $ cap: %d agent runs left, %d wanted' % (allowed_runs, agents))
        keep = max(0, allowed_runs - (1 if out['kit'] else 0))
        out['run_product'] = sorted(out['product'])[:keep]; out['run_kit'] = bool(out['kit']) and allowed_runs > 0
    else:
        out['run_product'], out['run_kit'] = sorted(out['product']), bool(out['kit'])
    return out


HAIKU_TIERS = ('infra', 'spec', 'human')


def apply_haiku(plan, answers):
    """Move `unknown` rows to the tier Haiku suggested (infra|spec|human only: never product, which needs an
    AqaAssertion on a loaded page). Unanswered rows go to human. Pure; mutates and returns plan."""
    for x in plan.pop('unknown', []):
        t = str((answers or {}).get(x['title']) or '').lower()
        t = t if t in HAIKU_TIERS else 'human'
        x = dict(x, tier=t, why='haiku: ' + t if t != 'human' or x['title'] in (answers or {}) else 'unclassified: human')
        (plan['kit'] if t in ('infra', 'spec') else plan['human']).append(x)
    plan['unknown'] = []
    return plan


def summary(p):
    lines = ['AQA auto-fix plan for %s@%s (%s), switch %s' % (p['repo'], p['sha'][:8], p['env'], p['mode'])]
    for r, rows in sorted(p['product'].items()):
        lines += ['product -> draft PR %s (%s): %s' % (r, 'runs' if r in p.get('run_product', []) else 'held',
                                                       '; '.join('%s [bug %s, attempt %s]' % (x['title'][:70], x.get('bug') or '?', x.get('attempt')) for x in rows))]
    if p['kit']:
        lines.append('kit (infra %d / spec %d) -> neonbee-qa PR (%s)' % (sum(x['tier'] == 'infra' for x in p['kit']), sum(x['tier'] == 'spec' for x in p['kit']), 'runs' if p.get('run_kit') else 'held'))
        lines += ['  %s: %s (%s)' % (x['tier'], x['title'][:70], x['why'][:80]) for x in p['kit'][:12]]
    lines += ['human: %s (%s)' % (x['title'][:70], x['why'][:80]) for x in p['human']]
    lines += ['unknown: %s' % x['title'][:70] for x in p['unknown']]
    lines += ['held: ' + h for h in p['held']]
    return '\n'.join(lines)


# ── IO ────────────────────────────────────────────────────────────────────────────────────────────────
def gh(path, token=None):
    r = urllib.request.Request('https://api.github.com/' + path, headers={
        'Authorization': 'Bearer ' + (token or E('GH_TOKEN') or ''), 'Accept': 'application/vnd.github+json', 'User-Agent': 'nb-autofix'})
    with urllib.request.urlopen(r, timeout=30) as f:
        return json.loads(f.read() or b'{}')


def pulse():
    import nb_pulse
    return nb_pulse.MCP(E('PULSE_MCP_URL') or 'https://pulse.moonhive.in/mcp', (E('PULSE_TOKEN') or '').strip())


def runs_today():
    today = time.strftime('%Y-%m-%d', time.gmtime())
    try:
        d = gh('repos/%s/actions/workflows/aqa-autofix.yml/runs?created=%%3E%%3D%s&per_page=100' % (E('GITHUB_REPOSITORY') or ORG + '/neonbee-devops', today), E('GITHUB_TOKEN'))
        return sum(1 for r in d.get('workflow_runs', []) if r.get('id') != int(E('GITHUB_RUN_ID') or 0) and r.get('conclusion') != 'skipped')
    except Exception as e:
        print('runs_today unreadable (%s): treating the cap as reached' % str(e)[:80]); return 10 ** 6


def cmd_plan(src, dst):
    payload = json.load(open(src))
    mode = switch(E('AQA_AUTOFIX'))
    srcs = sorted({str(c.get('src') or '')[:8] for c in payload.get('cases') or []} | {str(t)[:8] for t in payload.get('tasks') or []} - {''})
    tags, bugs = {}, {}
    p = pulse() if E('PULSE_TOKEN') else None
    for s in srcs:
        if not p:
            break
        try:
            t = p.call('get_task', {'task_id': s})
            m = re.search(r'^Tags:\s*(.+)$', t, re.M); tags[s] = [x.strip() for x in m.group(1).split(',')] if m else []
            if re.search(r'^Priority:\s*Critical', t, re.M | re.I) or re.search(r'Priority:\s*Critical', t):
                tags[s].append('critical')
            raw = p.call('get_subtasks', {'parent_task_id': s, 'limit': 200, 'max_chars': 20000})
            found = bug_ids(raw); bugs.update(found)
            print('pulse %s: %d open AQA bugs mapped%s' % (s, len(found), '' if found else '; raw head: ' + re.sub(r'\s+', ' ', raw[:160])))
        except Exception as e:
            print('pulse read %s failed: %s' % (s, str(e)[:120]))
    repo = payload.get('repo') or ''
    prs = {}
    try:
        prs[repo] = gh('repos/%s/%s/pulls?state=all&per_page=100' % (ORG, repo)) if repo else []
    except Exception as e:
        print('PR list failed (%s): attempts unknown, product held' % str(e)[:80]); mode = 'dry' if mode == 'on' else mode
    per_run = PRODUCT_USD + KIT_USD + CLASSIFY_USD
    allowed = runs_allowed(float(E('AQA_AUTOFIX_DAILY_USD') or 30), per_run) - runs_today()
    plan = build_plan(payload, tags, bugs, prs, mode, max(0, allowed) * 2)   # one workflow run = <= 1 product + 1 kit agent
    json.dump(plan, open(dst, 'w'), indent=1)
    print(summary(plan))
    o = E('GITHUB_OUTPUT')
    if o:
        with open(o, 'a') as f:
            f.write('product=%s\nkit=%s\nhuman=%s\nunknown=%s\n' % (json.dumps(plan['run_product']), 'true' if plan['run_kit'] else 'false',
                                                       'true' if plan['human'] else 'false', 'true' if plan['unknown'] else 'false'))


def cmd_haiku(src):
    """Ask Haiku (claude CLI at $CLAUDE_BIN, <= $0.20) to tier the rows no rule matched; rewrites plan.json."""
    import subprocess
    p = json.load(open(src))
    if not p.get('unknown'):
        return
    rows = [{k: x.get(k) for k in ('title', 'verdict', 'error', 'url', 'pageText')} for x in p['unknown']]
    q = ('Classify each failed browser test case as exactly one of: infra (credentials, login, seed data, persona '
         'permissions, network, Cloudflare), spec (the test itself is wrong: selector, route, wait), human (security, '
         'tenant isolation, permissions/RBAC, data loss, payments). Reply with ONLY a JSON object {title: tier}.\n' + json.dumps(rows))
    ans = {}
    try:
        r = subprocess.run([E('CLAUDE_BIN') or 'claude', '-p', q, '--model', 'haiku', '--max-budget-usd', str(CLASSIFY_USD),
                            '--output-format', 'json', '--tools', ''], capture_output=True, text=True, timeout=300)
        txt = json.loads(r.stdout).get('result', '')
        ans = json.loads(txt[txt.index('{'):txt.rindex('}') + 1])
    except Exception as e:
        print('haiku classify failed (%s): unknown -> human' % str(e)[:100])
    json.dump(apply_haiku(p, ans), open(src, 'w'), indent=1)
    print(summary(p))


def cmd_pulse(task, stage, msg):
    p = pulse()
    p.call('add_comment', {'task_id': task, 'message': msg})
    p.call('log_progress', {'task_id': task, 'message': msg[:500]})
    if stage and stage != '-':
        try:
            p.call('update_task_status', {'task_id': task, 'status': stage})
        except Exception as e:
            print('stage move %s -> %s failed: %s' % (task, stage, str(e)[:160]))


def cmd_teams(msg):
    hook = E('NBCI_TEAMS_WEBHOOK')
    if hook:
        urllib.request.urlopen(urllib.request.Request(hook, data=json.dumps({'text': '[aqa-autofix] ' + msg}).encode(),
                                                      headers={'Content-Type': 'application/json'}), timeout=20)


def cmd_body(src, repo):
    p = json.load(open(src)); rows = p['product'].get(repo, [])
    res = p['evidence'].rstrip('/') + '/result.json'
    out = ['Draft fix for AutoQA failures on `%s@%s` (%s). **Never auto-merged: a human reviews and merges.**' % (repo, p['sha'][:8], p['env']), '',
           'Evidence: `%s` (summary.json in evidence.tgz next to it)' % res, '', '| Pulse bug | AQA case | Failure | Attempt |', '|---|---|---|---|']
    out += ['| %s | %s | %s | %s/%d |' % (x.get('bug') or '-', x['title'], (x.get('error') or '').splitlines()[0][:120].replace('|', '/'), x.get('attempt'), MAX_ATTEMPTS) for x in rows]
    out += ['', 'After the merge the Dev replay reruns these cases and closes the bugs (neonbee-qa #45/#46).', '']
    out += ['aqa-autofix-case: %s' % x['key'] for x in rows]
    ids = sorted({x['bug'] for x in rows if x.get('bug')} | {x['src'] for x in rows if x.get('src')})
    out += [''] + ['Pulse: %s' % i for i in ids]
    print('\n'.join(out))


if __name__ == '__main__':
    a = sys.argv[1:]
    {'plan': lambda: cmd_plan(a[1], a[2]), 'pulse': lambda: cmd_pulse(a[1], a[2], a[3]),
     'teams': lambda: cmd_teams(a[1]), 'haiku': lambda: cmd_haiku(a[1]), 'body': lambda: cmd_body(a[1], a[2])}[a[0]]()

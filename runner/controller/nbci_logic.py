"""Pure decision logic of the nb-ci controller (no I/O). Unit-tested in tests/test_nbci.py.
Every lifecycle/time value comes from ci/policy.json via nbci_policy (never a literal here)."""
import json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nbci_policy as P  # noqa: E402


def ts(s):
    """RFC 3339 -> unix seconds, honouring the offset. GCE creationTimestamp is local to the API
    (e.g. 2026-11-26T11:41:13.922-08:00); reading it as UTC aged every new VM by 8 h, so the
    controller deleted runner VMs ~30 s after creating them."""
    import calendar
    base = calendar.timegm(time.strptime(s[:19], '%Y-%m-%dT%H:%M:%S'))
    m = re.search(r'([+-])(\d\d):?(\d\d)$', s[19:])
    return base - (1 if m.group(1) == '+' else -1) * (int(m.group(2)) * 3600 + int(m.group(3)) * 60) if m else base

DEAD = ('TERMINATED', 'STOPPED', 'SUSPENDED')
NO_JOB_S = P.get('vm.no_job_grace_s')            # a VM whose runner has not started a job this long after boot is deleted
NO_JOB_STARTUP_S = P.get('vm.startup_grace_s')   # boot=startup: provision.sh runs first (apt, Node, runner, Playwright), ~5-8 min
BACKSTOP_S = P.get('vm.backstop_s')               # controller deletes a VM this long after its limit (GCE should have)
MAX_RUN_S = P.get('vm.max_run_s.job_vm')          # single-job VM: GCE maxRunDuration
PACKED_MAX_RUN_S = P.get('vm.max_run_s.packed_vm')  # packed VM: GCE maxRunDuration (hard life)
MAX_VM_S = PACKED_MAX_RUN_S - BACKSTOP_S          # packed VM soft life: the controller deletes it here, busy or not
SETTLE_S = P.get('vm.settle_s')                  # a refilled slot's JIT config younger than this is never scrubbed
JOB_MAX_S = P.get('vm.job_max_s')                 # no slot takes a job after MAX_VM_S - JOB_MAX_S, so a started job finishes
AQA_MAX_RUN_S = P.get('vm.max_run_s.aqa_vm')      # AQA VM: GCE maxRunDuration
AQA_MAX_S = AQA_MAX_RUN_S + BACKSTOP_S            # reaper for an aqa-* VM GCE did not delete
BUILDER_MAX_RUN_S = P.get('vm.max_run_s.builder')
IDLE_ALERT_EXTRA_S = P.get('vm.idle_alert_extra_s')
BAD_RUN = {'failure', 'cancelled', 'timed_out', 'action_required', 'startup_failure', 'stale'}


def load(path):
    return json.load(open(path))


def lower(xs):
    return {x.lower() for x in xs}


def class_for(job_labels, classes):
    """First class whose labels contain all of the job's runs-on labels; None = not ours (e.g. macOS)."""
    want = lower(job_labels)
    for c in classes:
        if want <= lower(c['labels']):
            return c
    return None


DEPLOY_RUNNER_LABEL = 'nb-deploy-v2'


def late_deploy_runner_jobs(jobs, now, after_s=900):
    """Queued jobs asking for the one deploy runner (nb-deploy-v2, on the controller VM) older than after_s. No VM class
    serves that label by design, so the scaler never buys capacity for it: a dead / OOM-killed runner must be noticed here."""
    return [j for j in jobs if DEPLOY_RUNNER_LABEL in lower(j['labels']) and now - j['created'] > after_s]


def hourly_usd(c, prices):
    """Real per-hour price of one VM of class c (cores + RAM + external IPv4 + its disk)."""
    if c.get('host') == 'controller':
        return 0.0
    if c.get('price'):
        core_p, ram_p = c['price']['core'], c['price']['ram']
        return c['vcpu'] * core_p + c['ram_gb'] * ram_p + prices['ip_spot' if c['spot'] else 'ip_std'] + c.get('disk_gb', 30) * prices['pd_balanced_gb_month'] / 730.0
    core, ram, ip = (('spot_core', 'spot_ram_gb', 'ip_spot') if c['spot'] else ('std_core', 'std_ram_gb', 'ip_std'))
    disk = c.get('disk_gb', 30) * prices['pd_balanced_gb_month'] / 730.0
    return c['vcpu'] * prices[core] + c['ram_gb'] * prices[ram] + prices[ip] + disk


def spend_state(spent, cap):
    """'ok' | 'warn50' | 'warn80' | 'capped' for today's spend against the daily cap."""
    if cap <= 0:
        return 'ok'
    r = spent / cap
    return 'capped' if r >= 1 else 'warn80' if r >= 0.8 else 'warn50' if r >= 0.5 else 'ok'


def may_start(c, spend, free_vcpu, reserve_deploy, held_for_gate=0):
    """Priority deploy > gate > packed legacy lane > AutoQA inside one quota. Deploy may use every free vCPU and
    ignores the spend cap (a pipeline that already passed its gate must be able to finish); other classes keep
    reserve_deploy vCPUs free and stop at the cap. held_for_gate: vCPU of gate/untrusted VMs refused earlier in the
    same pass for want of room; the legacy lane leaves that free too, so a legacy backlog can never take the room a
    queued PR gate is waiting for (2026-12-03: gate run 47162533043 queued 11 min behind legacy VMs, room=15)."""
    if c['priority'] == 0:
        if c.get('spot'):       # packed legacy CI lane (priority 0, Spot): ignores the spend cap, never takes the deploy reserve
            return free_vcpu - reserve_deploy - held_for_gate >= c['vcpu']
        return free_vcpu >= c['vcpu']
    return spend != 'capped' and free_vcpu - reserve_deploy >= c['vcpu']


def legacy_lane(c):
    """The packed Spot legacy CI lane (priority 0, Spot). It ranks after the gate classes when VMs are bought."""
    return c.get('priority', 9) == 0 and bool(c.get('spot'))


def gate_hold(c, spend, could_run):
    """vCPU a refused VM of class c holds back from the legacy lane for the rest of the pass: only a gate-side class
    (priority >= 1) that was refused for room alone (not the spend cap, minutes cap or a missing image)."""
    return c['vcpu'] if c.get('priority', 9) >= 1 and spend != 'capped' and could_run else 0


def autoqa_allowance(free_vcpu, reserve_deploy, waiting_ci_vcpu):
    return max(0, free_vcpu - reserve_deploy - waiting_ci_vcpu)


def plan(waiting, pending_by_class, classes):
    """One VM per waiting job, minus VMs already booting for that class. Deploy first."""
    need = {}
    for j in waiting:
        c = class_for(j['labels'], classes)
        if c and c.get('host') != 'controller':
            need[c['name']] = need.get(c['name'], 0) + 1
    out = []
    for c in sorted(classes, key=lambda c: c.get('priority', 9)):
        n = need.get(c['name'], 0) - pending_by_class.get(c['name'], 0)
        out += [c] * max(0, n)
    return out


def pending_by_class(vms, runners, now, grace_s=NO_JOB_S):
    """VMs that are supply for waiting jobs: every live VM (PROVISIONING/STAGING/RUNNING) of the class whose
    runner is not busy. A VM's runner is registered at create time (offline until boot finishes), so a
    registered-but-offline VM inside the boot grace counts too; counting only unregistered VMs bought a
    second and third VM for one job."""
    out = {}
    for v in vms:
        if v['status'] not in ('PROVISIONING', 'STAGING', 'RUNNING'):
            continue
        r = runners.get(v['name'])
        if r and r.get('busy'):
            continue
        booting = now - v['created'] < grace_s
        if r is None or booting or (r.get('status') == 'online'):
            out[v['cls']] = out.get(v['cls'], 0) + 1
    return out


SERVE_WINDOW_S = P.get('routing.serve_window_s')


def cap_creates(want, waiting, served, now, window_s=SERVE_WINDOW_S):
    """Hard cap: at most one create per queued job per window; a packed VM (class 'slots' > 1) serves that many
    jobs. served: {job_id: unix time a VM was bought for it}. Returns (want trimmed to the unserved jobs, the job
    ids those creates will serve)."""
    open_ids = [j['id'] for j in waiting if now - served.get(str(j['id']), 0) >= window_s]
    out, ids = [], []
    for c in want:
        if len(ids) >= len(open_ids):
            break
        out.append(c); ids += open_ids[len(ids):len(ids) + slots_of(c)]
    return out, ids


LIFETIME = 'older than max lifetime'


def vm_verdict(vm, runner, job_done, now, no_job_s=NO_JOB_S, max_s=None, aqa_max_s=AQA_MAX_S):
    """Why to delete one runner VM, or None. vm: {status, created}; runner: GitHub runner or None;
    job_done: the controller saw workflow_job completed for this VM's runner. max_s: hard lifetime
    (GCE maxRunDuration should already have deleted it; this is the backstop, busy or not).
    aqa-* VMs (label nb-class=aqa) use aqa_max_s instead: a replay legitimately outlives the CI job lifetime."""
    if vm['status'] in DEAD:
        return 'stopped (%s): disk still bills' % vm['status']
    if vm.get('cls') == 'aqa' or str(vm.get('name', '')).startswith('aqa-'):
        # AQA VMs have no runner: the VM deletes itself at exit; the reaper removes a TERMINATED one (above) and any older than aqa_max_s
        return 'aqa VM older than %d min' % (aqa_max_s // 60) if now - vm['created'] >= aqa_max_s else None
    if max_s and now - vm['created'] >= max_s:
        return LIFETIME + ' (%d min)' % ((now - vm['created']) // 60)
    if job_done:
        return 'job completed'
    if runner and runner.get('busy'):
        return None
    if now - vm['created'] >= no_job_s:
        return 'no job %ds after boot' % (now - vm['created'])
    return None


def classify_gce_error(text):
    t = text.lower()
    if 'billing' in t or 'payment' in t or 'accountdisabled' in t or 'account_disabled' in t:
        return 'billing'
    if 'quota' in t:
        return 'quota'
    if 'alreadyexists' in t or 'already exists' in t or '-> 409' in t:
        return 'exists'
    if 'zone_resource_pool_exhausted' in t or 'does not have enough resources' in t or 'stockout' in t:
        return 'stockout'
    return 'api'


def gcp_failing(attempts):
    kinds = {k for _, k in attempts}
    hard = sorted(kinds & {'billing', 'quota', 'api'})
    if hard:
        return hard[0]
    if len({z for z, k in attempts if k == 'stockout'}) >= 2:
        return 'stockout'
    return None


def fallback_next(on, oldest_wait_s, failing, vm_started, after_s=120):
    if vm_started:
        return False
    if failing and oldest_wait_s >= after_s:
        return True
    return on


def percentile(xs, p):
    if not xs:
        return 0
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1))))]


# ── release train ──────────────────────────────────────────────────────────────────────────────────
OK = {'success', 'skipped', 'neutral'}
GATE_CHECK = re.compile(r'(^|/ )Gate$')




def checks_verdict(check_runs):
    latest = {}
    for c in check_runs:
        if c['name'] not in latest or c['id'] > latest[c['name']]['id']:
            latest[c['name']] = c
    cs = list(latest.values())
    if any(c['status'] == 'completed' and c['conclusion'] not in OK for c in cs):
        return 'red'
    if any(c['status'] != 'completed' for c in cs):
        return 'pending'
    if not any(GATE_CHECK.search(c['name']) for c in cs):
        return 'no-gate'
    return 'green'


def train_action(pr, behind_by, verdict, group_open=True):
    """merge | update | wait | hold:<why> | eject:<why> for the head-of-line PR."""
    labels = {l['name'] for l in pr.get('labels', [])}
    if pr.get('draft'):
        return 'eject:draft'
    if not pr.get('_pulse_ok'):     # set by nb_release from nb_pulse.task_ids / missing_trailers
        return 'eject:every commit needs a "Pulse: <id>" trailer ("Pulse: none" for chore/docs/ci)'
    if 'needs-migration' in labels and 'migration-applied' not in labels:
        return 'hold:needs-migration (add migration-applied once the migration is applied)'
    if not group_open:
        return 'hold:release order (an earlier manifest group is not merged + green yet)'
    if pr.get('mergeable') is False or pr.get('mergeable_state') == 'dirty':
        return 'eject:merge conflict with base'
    if behind_by > 0:
        return 'update'
    if verdict == 'red':
        return 'eject:a check failed on the head commit'
    if verdict in ('pending', 'no-gate') or pr.get('mergeable') is None:
        return 'wait'
    return 'merge'


def main_green(runs):
    return bool(runs) and all(r['status'] == 'completed' and r['conclusion'] not in BAD_RUN for r in runs)


def group_of(repo, manifest):
    gs = manifest['groups']
    for i, g in enumerate(gs):
        if repo in g.get('repos', []):
            return i
    for i, g in enumerate(gs):
        if g.get('match') and re.search(g['match'], repo):
            return i
    return next(i for i, g in enumerate(gs) if g.get('default'))


def open_group(pending_repos, manifest):
    """Lowest group index that still has work. pending_repos: repos whose release item still blocks
    (see release_blocking)."""
    return min((group_of(r, manifest) for r in pending_repos), default=None)


def bypass(push, train_shas, bot_logins, allowed):
    """A push to main/develop that the train did not make -> reason string, else None. Detection only:
    the Free plan cannot prevent it."""
    ref = push.get('ref', '')
    if ref not in ('refs/heads/main', 'refs/heads/develop') or push.get('deleted'):
        return None
    who = (push.get('sender') or {}).get('login', '')
    if who in bot_logins or who in allowed:
        return None
    if push.get('after') in train_shas:
        return None
    return '%s pushed %s to %s outside the merge train' % (who or '?', (push.get('after') or '')[:9], ref[11:])


# ── isolation, retries, failure reporting (design v3.1) ───────────────────────────────────────────
def repo_mode(repo_var, org_var):
    """NB_CI_MODE per repo: a repo variable overrides the org one; anything but 'auto' is legacy."""
    v = (repo_var or '').strip() or (org_var or '').strip()
    return 'auto' if v == 'auto' else 'legacy'


def fallback_target(current_custom, fb_labels, on):
    """The fallback runner keeps its own labels; only fb_labels are added (on) or taken away (off)."""
    cur = set(current_custom)
    return sorted(cur | set(fb_labels)) if on else sorted(cur - set(fb_labels))


CODE_RE = re.compile(r'error TS\d+|##\[error\]Error:|Test Suites:.*\bfailed|\bTests:\s+\d+ failed|\bFAIL\s+\S+|'
                     r'\bELIFECYCLE\b|error Command failed|Cannot find module|SyntaxError:|AssertionError|npm ERR! Test failed')
INFRA_MARKERS = ('The runner has received a shutdown signal', 'The self-hosted runner lost communication',
                 'Communication with the server has been lost', 'lost communication with the server',
                 'Could not resolve host', 'Temporary failure resolving', 'getaddrinfo EAI_AGAIN', 'ECONNRESET',
                 'Connection reset by peer', 'Connection timed out', 'ssh: connect to host', 'No space left on device',
                 'Cannot allocate memory', '502 Bad Gateway', '503 Service Unavailable', '429 Too Many Requests',
                 'curl: (56)', 'curl: (7)', 'curl: (28)', 'Broken pipe', 'No route to host', 'preempted',
                 'Kex_exchange_identification', 'banner exchange')
ANSI = re.compile('\x1b\\[[0-9;]*[A-Za-z]')


def classify_log(text, conclusion='failure', runner_gone=False):
    """'code' | 'infra' | 'unknown'. A compile/test error anywhere means the code is at fault, whatever
    network noise is also in the log. A job whose runner vanished (Spot preemption, VM deleted) is infra."""
    t = ANSI.sub('', text or '')
    if CODE_RE.search(t):
        return 'code'
    if runner_gone or any(m in t for m in INFRA_MARKERS):
        return 'infra'
    return 'unknown'


def should_retry(kind, run_attempt):
    """Flaky infra is retried exactly once and is not a code failure; a second failure counts."""
    return kind == 'infra' and int(run_attempt or 1) == 1


def log_excerpt(text, n=20):
    """<= n lines around the first error (or the tail), secrets already masked by GitHub as ***."""
    lines = [ANSI.sub('', l)[:300] for l in (text or '').splitlines()]
    idx = next((i for i, l in enumerate(lines) if CODE_RE.search(l) or '##[error]' in l), None)
    if idx is None:
        return '\n'.join(lines[-n:])
    lo = max(0, idx - n // 2)
    return '\n'.join(lines[lo:lo + n])


def bug_key(task_id, check):
    return '%s|%s' % (task_id, check)


def pick_train(cands):
    """Independent per repo+base. cands: [(number, action)] oldest first. Every ejectable PR is ejected
    (never blocks the rest); the oldest merge-ready PR merges; if none is ready, ONLY the oldest PR that
    is behind is updated (one CI re-run at a time). waiting / held PRs block nobody."""
    out = [(n, a) for n, a in cands if a.startswith('eject:')]
    ready = [n for n, a in cands if a == 'merge']
    if ready:
        out.append((ready[0], 'merge'))
    else:
        behind = [n for n, a in cands if a == 'update']
        if behind:
            out.append((behind[0], 'update'))
    return out


def release_blocking(item, now, stale_s=7200):
    """Manifest order only couples PRs of the same release branch (release/*), and a stuck, held,
    ejected or red item stops blocking after stale_s, so one bad repo never freezes the release."""
    return item['branch'].startswith('release/') and item['state'] in ('queued', 'inflight') and now - item['since'] < stale_s


STOCK_IMAGE = 'projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64'


def effective_boot(mode, image_link):
    """'image' only when the family image resolved (image_link is not the stock Ubuntu image); otherwise 'startup',
    so a missing/not-yet-baked nb-ci-runner family boots stock Ubuntu + provision.sh instead of failing."""
    return 'image' if mode == 'image' and image_link and image_link != STOCK_IMAGE else 'startup'


def boot_plan(mode, family_link, provision_sh, jit, slots=None, slots_sh=''):
    """How a job VM boots. 'image': the prebuilt nb-ci-runner family, metadata = the JIT config only.
    'startup': stock ubuntu-2404 (no custom image) that runs runner/image/provision.sh as its
    startup-script, then starts the one-job runner; any provisioning error powers the VM off (the
    controller deletes it). slots = [(i, runner name, JIT config)] -> a packed VM: always stock ubuntu +
    startup script (provision.sh, then runner/image/slots.sh starts one nb-slot@i service per slot), metadata
    jit-<i> (the slot's next one-job config) and slot-<i> (its runner name). Returns (sourceImage, metadata items)."""
    hdr = '#!/bin/bash\nexport NB_STARTUP=1\ntrap poweroff ERR\n'
    if slots:
        items = [{'key': 'jit-%d' % i, 'value': j} for i, _, j in slots] + \
                [{'key': 'slot-%d' % i, 'value': n} for i, n, _ in slots]
        script = hdr + provision_sh + '\nexport NB_SLOTS=%d\n' % len(slots) + slots_sh + '\n'
        return STOCK_IMAGE, items + [{'key': 'startup-script', 'value': script}]
    items = [{'key': 'jit', 'value': jit}]
    if mode != 'startup':
        return family_link, items
    script = (hdr + provision_sh + '\nsystemctl start --no-block nb-runner.service\n')
    return STOCK_IMAGE, items + [{'key': 'startup-script', 'value': script}]


CACHE_SA = {'ro': 'https://www.googleapis.com/auth/devstorage.read_only',
            'rw': 'https://www.googleapis.com/auth/devstorage.read_write'}


def service_accounts(c, project):
    """npm-cache bucket access for a job VM: class sa 'ro' (gate: PR code runs there, so it can never write the
    cache) or 'rw' (deploy: runs only after the gate, on develop/main). No sa = no service account at all."""
    k = c.get('sa')
    if not k:
        return []
    return [{'email': 'nbci-cache-%s@%s.iam.gserviceaccount.com' % (k, project), 'scopes': [CACHE_SA[k]]}]


LIVE = ('PROVISIONING', 'STAGING', 'RUNNING')


def churn_verdict(vms, runners, queued_by_class, since, now, window_s=P.get('poll.reconcile_s'), cap=P.get('guard.max_vms'), grace_s=0, keep=()):
    """Auto-stop verdict for the controller-side guard. Parallel gate/deploy VMs are normal: a class only
    counts as churning when it has more idle (runner not busy) live VMs than queued jobs of that class, and has
    had for more than one reconcile window. More than `cap` live nbci VMs trips at once. `since` is the guard's
    own state {class: first-seen-over-supplied time}. keep: warm-floor VM names (never churn). Returns a reason or None."""
    live = [v for v in vms if v['status'] in LIVE and not v.get('builder') and v.get('cls') != 'aqa' and v['name'] not in keep]
    if len(live) > cap:
        return '%d live nbci VMs (cap %d)' % (len(live), cap)
    idle = {}
    for v in live:
        if any(r.get('busy') for r in vm_runners(v, runners)):
            continue
        if grace_s and now - v.get('created', now) < grace_s:
            continue            # still booting (startup mode provisions ~10 min); the reaper owns a VM that never takes a job
        idle[v['cls']] = idle.get(v['cls'], 0) + 1
    over = {c: n - queued_by_class.get(c, 0) for c, n in idle.items() if n > queued_by_class.get(c, 0)}
    for c in list(since):
        if c not in over:
            del since[c]
    for c in over:
        since.setdefault(c, now)
    for c, t in since.items():
        if now - t > window_s:
            return 'class %s: %d idle VM(s) beyond its %d queued job(s) for %ds' % (c, over[c], queued_by_class.get(c, 0), now - t)
    return None


def excess_idle_vms(vms, runners, queued_by_class, now, cap=P.get('guard.max_vms'), grace_s=0, keep=()):
    """VMs the guard deletes when the churn verdict trips: per class the idle (no busy runner, past the boot
    grace) live VMs beyond its queued jobs, then, if the fleet is still over `cap`, more idle ones. Busy and
    booting VMs and warm-floor VMs (keep) are never picked. Newest first (the least-used). Returns [vm]."""
    live = [v for v in vms if v['status'] in LIVE and not v.get('builder') and v.get('cls') != 'aqa' and v['name'] not in keep]
    idle = [v for v in live if not any(r.get('busy') for r in vm_runners(v, runners))
            and not (grace_s and now - v.get('created', now) < grace_s)]
    idle.sort(key=lambda v: -v.get('created', 0))
    pick, per = [], {}
    for v in idle:
        per[v['cls']] = per.get(v['cls'], 0) + 1
    left = dict(per)
    for v in idle:
        if left[v['cls']] > queued_by_class.get(v['cls'], 0):
            pick.append(v); left[v['cls']] -= 1
    for v in idle:
        if len(live) - len(pick) <= cap:
            break
        if v not in pick:
            pick.append(v)
    return pick


def trips_exceeded(trips, now, max_trips=3, window_s=1800):
    """Repeated-trip breaker: `trips` is the guard's own list of trip times (pruned in place to the window).
    True when it holds max_trips or more, i.e. deleting excess VMs is not curing the churn, so stop nbci."""
    trips[:] = [t for t in trips if now - t <= window_s]
    return len(trips) >= max_trips


UNREGISTERED_S = NO_JOB_STARTUP_S + P.get('vm.unregistered_extra_s')   # guard backstop: > the boot grace, so a provisioning VM is never reaped


def unregistered_vms(vms, runners, seen, now, after_s=UNREGISTERED_S):
    """Guard backstop, independent of the controller: live nbci VMs that have had no runner online or busy for
    more than after_s (counted from boot, or from the last guard pass that saw one), e.g. a VM that never
    registered, or a packed VM whose one-job slots were never refilled because nbci was down. Those VMs bill
    and can never take a job: delete + alert. seen: the guard's own {vm name: last time a runner was live},
    pruned to live VMs. Builders and AQA VMs have their own reapers. Returns [(vm, reason)]."""
    live = [v for v in vms if v['status'] in LIVE and not v.get('builder') and v.get('cls') != 'aqa']
    names = {v['name'] for v in live}
    for k in [k for k in seen if k not in names]:
        del seen[k]
    out = []
    for v in live:
        if any(r.get('busy') or r.get('status') == 'online' for r in vm_runners(v, runners)):
            seen[v['name']] = now
            continue
        last = max(seen.get(v['name'], 0), v.get('created', now))
        if now - last > after_s:
            out.append((v, 'no runner online for %ds' % (now - last)))
    return out


def aqa_reap_verdict(vm, now, max_s):
    """Any aqa-* VM (ours or the AQA agent's), except managed-instance-group members (their group owns them):
    TERMINATED -> delete (a stopped VM's disk bills); older than max_s -> delete. vm: {status, created, mig}."""
    if vm.get('mig'):
        return None
    if vm['status'] in DEAD:
        return 'stopped (%s)' % vm['status']
    if now - vm['created'] >= max_s:
        return 'older than %d min' % (max_s // 60)
    return None


def vm_minutes(vms, dt_s):
    """VM-minutes consumed since the last pass by live VMs (any class, AQA included)."""
    return sum(dt_s / 60.0 for v in vms if v['status'] in LIVE)


def minutes_gate(used, cap):
    """True while VMs may still start today; False at/after the cap. Callers exempt deploy-priority classes
    with minutes_room()."""
    return cap <= 0 or used < cap


def minutes_room(c, vm_room):
    """May class c start under the daily VM-minutes cap? Deploy-priority classes (priority 0, not spot: deploy,
    legacy-prod) always may, like they ignore the $ cap in may_start: a pipeline past its gate must finish."""
    return True if (c.get('priority') == 0 and not c.get('spot')) else bool(vm_room)


def alert_key(text):
    """Dedupe key of one incident: the text with numbers and ids blanked, so 'queued 16 min' and 'queued 17 min'
    of the same job are one incident only if the caller also passes a job id."""
    return re.sub(r'[0-9a-f]{7,40}|\d+(\.\d+)?', '#', text.lower())[:120]


# workflow_job: the queued-job poll is the truth (old 'queued' events would look like live demand); push: old pushes
# would raise false BYPASS alerts. Redelivered workflow_run older than 2 h is ignored by the receiver.
REDELIVER_EVENTS = ('workflow_run', 'pull_request', 'check_suite', 'check_run')


def redeliver_ids(deliveries, now, seen, max_age_s=86400):
    """Webhook deliveries to redeliver: failed (status_code not 2xx), not a redelivery itself, younger than
    max_age_s, one attempt per GUID (seen = GUIDs already retried). deliveries: GitHub /app/hook/deliveries."""
    ok_guids = {d['guid'] for d in deliveries if 200 <= int(d.get('status_code') or 0) < 300}
    out = []
    for d in deliveries:
        if d.get('redelivery') or d['guid'] in ok_guids or d['guid'] in seen or d.get('event') not in REDELIVER_EVENTS:
            continue
        if now - ts(d['delivered_at']) > max_age_s:
            continue
        out.append(d['id']); seen.add(d['guid'])
    return out


def dns_plan(resolved, ip):
    """(webhook url host to use, whether to request a DNS update). resolved: IPs the fixed host resolves to."""
    return ('fixed', False) if ip in resolved else ('sslip', True)


def image_build_due(age_d, max_age_d, last_try, now, retry_s=20 * 3600):
    """Weekly rebuild: due when the newest image is older than max_age_d and no build was tried in retry_s
    (a failing build is not retried every hour)."""
    return age_d > max_age_d and now - (last_try or 0) >= retry_s


def aqa_outcome(result, gone_s, grace_s=900):
    """AQA verdict from <evidence>/result.json once the VM is gone. result: parsed JSON, None (404) or {'_err': ...}.
    'pass' (exit 0) | 'env_unhealthy' (exit 5) | 'not_tested' (exit 4 / state not_tested) | 'failed (exit N)' | 'wait' (no result yet, inside grace) | 'ended without a result'."""
    if isinstance(result, dict) and 'exit' in result:
        try: code = int(result['exit'])
        except (TypeError, ValueError): code = -1
        if result.get('state') == 'env_unhealthy' or code == 5:
            return 'env_unhealthy'              # the env sentinel judged the environment unhealthy: re-queue with backoff, never a bug/autofix
        if result.get('state') == 'not_tested' or code == 4:
            return 'not_tested'                 # 0 cases executed: never a pass (alerted like a failure)
        return 'pass' if code == 0 else 'failed (exit %s)' % result['exit']
    return 'wait' if gone_s < grace_s else 'ended without a result'


# ── packing (v4): N runner slots per VM, VM reuse, quota-driven scale-up, sweeper ─────────────────
IDLE_S = P.get('vm.idle_delete_s')   # a packed VM with no busy slot this long is deleted (VM + disk)
SLOT_RE = re.compile(r'^(?P<vm>.+)-s(?P<i>\d+)-[0-9a-z]+$')


def slots_of(c):
    """Runner slots per VM of class c: 1 = today's one-job VM; > 1 = a packed, reused VM."""
    return max(1, int((c or {}).get('slots', 1)))


def packed(c):
    return slots_of(c) > 1


def untrusted_violations(classes, label, fallback_labels=()):
    """Names of classes that break the untrusted-lane isolation, which the controller then refuses to serve (fail closed):
    the class carrying `label` must be single-use (not packed), have no service account, carry no other lane label, and no
    other class or the fallback runner may carry `label`. A missing class is not a violation (no VM, the job just waits)."""
    carrying = [c for c in classes if label in c['labels']]
    bad = [c['name'] for c in carrying if packed(c) or c.get('sa') or c.get('host') == 'controller'
           or {x.lower() for x in c['labels']} & {'nb-auto', 'nb-ci', 'nb-deploy', 'nb-deploy-v2', 'nb-ctl', 'runner-vm', 'nb-pool', 'nb-route'}]
    if len(carrying) > 1:
        bad += [c['name'] for c in carrying]
    if label in fallback_labels:
        bad += [c['name'] for c in carrying]
    # small-VM variants (size_variants) inherit the labels but take their own slots/sa from the 'small' block: the
    # variant must be as isolated as its base. Reported under the base name (the class the controller refuses).
    bad += [v['size_of'] for v in size_variants(carrying) if packed(v) or v.get('sa')]
    return sorted(set(bad))


def slot_name(vm, i, now):
    """Runner name of slot i's next job: unique per refill, <= 64 chars, maps back to its VM (vm_of)."""
    n, out = int(now * 10) % (36 ** 6), ''
    while True:
        n, d = divmod(n, 36); out = '0123456789abcdefghijklmnopqrstuvwxyz'[d] + out
        if not n:
            break
    return '%s-s%d-%s' % (vm, i, out)


def vm_of(runner_name, vm_names):
    """The VM a runner lives on: the VM itself (one-job VM) or the VM of a slot runner; None = no live VM."""
    if runner_name in vm_names:
        return runner_name
    m = SLOT_RE.match(runner_name or '')
    return m.group('vm') if m and m.group('vm') in vm_names else None


def vm_runners(vm, runners):
    """Runners registered for one VM: its slot runners (packed) or the runner named after it."""
    names = vm.get('slot_names') or {}
    if names:
        return [runners[n] for n in names.values() if n in runners]
    r = runners.get(vm['name'])
    return [r] if r else []


def capacity(quota, aqa_live=None, reserve=None):
    """Free room for CI VMs from LIVE quota usage, not a constant. quota: {metric: (limit, usage)} for
    CPUS_ALL_REGIONS / CPUS / IN_USE_ADDRESSES / INSTANCES / SSD_TOTAL_GB (+ optional cap MAX_VCPU). The AQA
    reserve (default 1 VM: 4 vCPU + 1 IP) stays free, less what AQA VMs already hold (they are in the usage)."""
    reserve = reserve or {'vcpu': 4, 'ips': 1}
    aqa_live = aqa_live or {}

    def free(*ms):
        xs = [int(quota[m][0] - quota[m][1]) for m in ms if m in quota]
        return max(0, min(xs)) if xs else 0
    # E2_CPUS is not used: live usage stays 0 with e2 VMs running (2026-11-27), e2 vCPUs count against CPUS
    out = {'vcpu': free('CPUS_ALL_REGIONS', 'CPUS'), 'ips': free('IN_USE_ADDRESSES'),
           'instances': free('INSTANCES'), 'ssd_gb': free('SSD_TOTAL_GB')}
    if 'MAX_VCPU' in quota:
        out['vcpu'] = max(0, min(out['vcpu'], int(quota['MAX_VCPU'][0] - quota['CPUS_ALL_REGIONS'][1])))
    out['vcpu'] = max(0, out['vcpu'] - max(0, reserve.get('vcpu', 0) - aqa_live.get('vcpu', 0)))
    out['ips'] = max(0, out['ips'] - max(0, reserve.get('ips', 0) - aqa_live.get('ips', 0)))
    return out


def fits(c, room):
    """One VM of class c fits the room (vCPU, one external IP, one instance, its pd-balanced disk)."""
    return room['vcpu'] >= c['vcpu'] and room['ips'] >= 1 and room['instances'] >= 1 and \
        room.get('ssd_gb', 10 ** 6) >= c.get('disk_gb', 30)


def take(c, room):
    return dict(room, vcpu=room['vcpu'] - c['vcpu'], ips=room['ips'] - 1, instances=room['instances'] - 1,
                ssd_gb=room.get('ssd_gb', 10 ** 6) - c.get('disk_gb', 30))


def refill_open(vm, c, now, max_s, job_max_s):
    """A packed VM takes new jobs only while a job started now still ends before its hard lifetime."""
    return packed(c) and now - vm['created'] < max_s - job_max_s


def free_slots(vm, c, runners, now, max_s, job_max_s):
    """Supply one live VM offers to waiting jobs: packed = slots not busy while refill is open (else its idle
    registered runners); one-job VM = 1 while its runner is not busy."""
    if vm['status'] not in LIVE:
        return 0
    rs = vm_runners(vm, runners)
    busy = sum(1 for r in rs if r.get('busy'))
    if packed(c):
        if refill_open(vm, c, now, max_s, job_max_s):
            return max(0, slots_of(c) - busy)
        return sum(1 for r in rs if not r.get('busy') and r.get('status') == 'online')
    return 0 if busy else 1


ROUTE_SPILL_S = P.get('routing.route_spill_s')
OVERFLOW_WAIT_S = P.get('routing.overflow_wait_s')
EXTERNAL_PREFIXES = tuple(P.get('routing.external_runner_prefixes'))


def external_runner(name, prefixes=EXTERNAL_PREFIXES):
    """A persistent runner the controller does not own (contabo-ci-*: no VM, no JIT). Never deregistered, relabelled
    or swept; only counted as capacity by overflow_jobs."""
    return bool(name) and bool(prefixes) and name.startswith(tuple(prefixes))


def runner_labels(r):
    return lower(l['name'] if isinstance(l, dict) else l for l in r.get('labels', []))


def overflow_jobs(waiting, runners, now, wait_s=OVERFLOW_WAIT_S, prefixes=EXTERNAL_PREFIXES):
    """GCP is overflow only (2026-12-10): the waiting jobs a VM may be bought for. A job qualifies once it has waited
    >= wait_s AND no online, idle external runner carrying all its labels is left for it; each idle external runner
    absorbs one job (oldest first), so a burst beyond the external pool still overflows. runners: the org runner list
    the pass already fetched (no extra API call). Order of `waiting` is kept."""
    idle = [runner_labels(r) for r in runners if external_runner(r.get('name'), prefixes)
            and r.get('status') == 'online' and not r.get('busy')]
    absorbed = set()
    for j in sorted(waiting, key=lambda j: j.get('created', now)):
        if now - j.get('created', now) < wait_s:
            continue
        want = lower(j['labels'])
        k = next((i for i, labs in enumerate(idle) if want <= labs), None)
        if k is not None:
            idle.pop(k); absorbed.add(id(j))
    return [j for j in waiting if now - j.get('created', now) >= wait_s and id(j) not in absorbed]


def legacy_stale(r, live_vm_names, stale_prefixes):
    """HANDS_OFF=0 sweep: an offline, idle registration with a legacy prefix whose VM is gone. Never the controller's
    nb-ctl runners and never an external runner (contabo-ci-* matches the legacy 'contabo' prefix but is persistent)."""
    n = r['name']
    return r.get('status') == 'offline' and not r.get('busy') and n.startswith(tuple(stale_prefixes)) and \
        vm_of(n, live_vm_names) is None and not n.startswith('nbci-ctl-') and not external_runner(n)


def aqa_max_live(cfg_max, ci_waiting):
    """AQA never starves CI: while CI jobs wait for a VM, AQA keeps only its reserved VM (quota.reserve_aqa)
    (2026-11-27: 3 aqa VMs live, 0 CI VMs, 16 jobs waiting)."""
    return min(cfg_max, 1) if ci_waiting > 0 else cfg_max


def spill_class(job_labels, classes):
    """First VM class (not the controller) whose labels also cover a controller job's labels, or None."""
    want = lower(job_labels)
    return next((c for c in classes if c.get('host') != 'controller' and want <= lower(c['labels'])), None)


def demand_class(j, classes, now=None, spill_s=ROUTE_SPILL_S):
    """The VM class a waiting job is demand for (plan_packed's rule): its own class, or for a controller job waiting
    >= spill_s the packed class that also carries its label. None = no VM serves it."""
    c = class_for(j['labels'], classes)
    if c and c.get('host') == 'controller' and now is not None and now - j.get('created', now) >= spill_s:
        c = spill_class(j['labels'], classes)
    return c if c and c.get('host') != 'controller' else None


def serve_plan(want, waiting, served, now, classes, window_s=SERVE_WINDOW_S):
    """cap_creates by class (Pulse b4a3b772): each create is paired only with unserved jobs of its own class (a small
    variant serves its base's jobs), at most slots_of(c) of them; a create with no such job is dropped. Returns
    (want, one id list per kept create); the caller marks a create's ids served only when THAT create succeeds.
    2026-12-04 08:58: a legacy-prod-s VM popped the ids of two gate jobs whose VMs were refused for room, so they
    looked served (want=0) until the stuck-job sweep 17 min later."""
    open_jobs = [j for j in waiting if now - served.get(str(j['id']), 0) >= window_s]
    taken, out, per = set(), [], []
    for c in want:
        base = c.get('size_of', c['name'])
        mine = [j['id'] for j in open_jobs
                if j['id'] not in taken and (demand_class(j, classes, now) or {}).get('name') == base][:slots_of(c)]
        if mine:
            taken.update(mine); out.append(c); per.append(mine)
    return out, per


SMALL_SUFFIX = '-s'


def size_variants(classes):
    """The small-VM variant of every class with a 'small' block (Pulse 652ffcd8, right-sizing 2026-11-27): same labels,
    priority, Spot policy and service account as its base; its own machine / vcpu / ram_gb / slots / disk_gb; name
    <base>-s and size_of=<base>. Variants are NOT in the class list, so class_for never maps a job to one: only
    size_plan buys them, and a VM of a variant serves exactly its base's jobs (same runner labels)."""
    out = []
    for c in classes:
        s = c.get('small')
        if s:
            v = {k: x for k, x in c.items() if k not in ('small', '_doc')}
            v.update({k: x for k, x in s.items() if k not in ('max_jobs', 'max_vms', '_doc')})
            v.update(name=c['name'] + SMALL_SUFFIX, size_of=c['name'])
            out.append(v)
    return out


def base_class(name, byname):
    """Class a VM's jobs belong to: the base for a small variant (legacy-s -> legacy), else the name itself."""
    return (byname.get(name) or {}).get('size_of', name)


def size_plan(c, n, live_small=0):
    """VMs to buy for n unmet jobs of class c. Without a 'small' block: ceil(n / slots) VMs of c (unchanged).
    With one: full big VMs for every complete big-VM load, and the remainder r on small VMs while r <= small.max_jobs
    and the class's live + new small VMs stay <= small.max_vms; a larger remainder (or too many small VMs already
    live) buys one more big VM instead. Rule: pack onto big VMs only when the queue fills them; a trickle of 1-few
    jobs (route/notify spill, lint, one Security / build-deploy) gets a VM a quarter of the size. max_jobs is the
    cost break-even (USD/h of ceil(r / small slots) small VMs <= one big VM), max_vms bounds the external IPs
    small VMs can hold (IN_USE_ADDRESSES = 8 is the real ceiling)."""
    import math
    if n <= 0:
        return []
    big = slots_of(c)
    s = c.get('small')
    if not s:
        return [c] * int(math.ceil(n / float(big)))
    sv = size_variants([c])[0]
    k, r = divmod(n, big)
    ns = int(math.ceil(r / float(slots_of(sv)))) if r else 0
    if r and r <= s.get('max_jobs', slots_of(sv)) and live_small + ns <= s.get('max_vms', 1):
        return [c] * k + [sv] * ns
    return [c] * int(math.ceil(n / float(big)))


def plan_packed(waiting, supply_by_class, classes, now=None, spill_s=ROUTE_SPILL_S, live_by_class=None):
    """VMs to buy: per class, size_plan(waiting jobs - free slots). Deploy (priority 0, standard) first.
    A controller job (route/notify) waiting >= spill_s counts as demand for the packed class that also carries
    its label, so a backlog behind the 2 controller runners buys slots (2026-11-27: 16 queued, want=0).
    supply_by_class / live_by_class are keyed by VM class: a small variant's free slots are its base's supply."""
    need = {}
    live_by_class = live_by_class or {}
    for j in waiting:
        c = demand_class(j, classes, now, spill_s)
        if c:
            need[c['name']] = need.get(c['name'], 0) + 1
    out = []
    # deploy (priority 0, standard) > gate classes (priority >= 1) > packed Spot legacy lane: the create loop buys in
    # this order, so a queued PR gate gets the room before a legacy backlog does
    for c in sorted(classes, key=lambda c: (legacy_lane(c), c.get('priority', 9), bool(c.get('spot')))):
        sn = c['name'] + SMALL_SUFFIX
        n = need.get(c['name'], 0) - supply_by_class.get(c['name'], 0) - supply_by_class.get(sn, 0)
        out += size_plan(c, n, live_by_class.get(sn, 0))
    return out


def pool_verdict(vm, c, rs, last_busy, now, idle_s=IDLE_S, grace_s=NO_JOB_STARTUP_S, max_s=MAX_VM_S):
    """Why to delete one packed VM, or None. rs: its registered slot runners; last_busy: last time any slot was
    seen busy or finished a job (None = never). A busy slot keeps the VM except past the hard lifetime."""
    if vm['status'] in DEAD:
        return 'stopped (%s): disk still bills' % vm['status']
    if now - vm['created'] >= max_s:
        return LIFETIME + ' (%d min)' % ((now - vm['created']) // 60)
    if any(r.get('busy') for r in rs):
        return None
    if last_busy is None:
        return 'no job %ds after boot' % (now - vm['created']) if now - vm['created'] >= grace_s else None
    return 'idle %ds' % (now - last_busy) if now - last_busy >= idle_s else None


def slot_actions(vm, c, runners, done, issued, now, max_s, job_max_s, settle_s=SETTLE_S, grace_s=NO_JOB_STARTUP_S):
    """Per packed VM: (slots to refill with a fresh JIT config, slots whose JIT config can be scrubbed).
    A slot needs a new config once its one-job runner finished (done event) or is gone from GitHub (ephemeral
    runners deregister after their job), or never came online within the boot grace, and only while refill is
    open. issued: {runner name: unix time its config was generated}; a config younger than settle_s is never
    replaced (listing lag)."""
    refill, scrub = [], []
    names = vm.get('slot_names') or {}
    jits = vm.get('slot_jits') or set()
    for i in range(1, slots_of(c) + 1):
        n = names.get(i)
        r = runners.get(n) if n else None
        if r and (r.get('busy') or r.get('status') == 'online') and i in jits:
            scrub.append(i)
        finished = n is None or n in done or (r is None and now - issued.get(n, 0) >= settle_s)
        # a config that never came online (runner failed to start) is replaced once the boot grace is over
        stuck = r is not None and not r.get('busy') and r.get('status') != 'online' and \
            now - vm['created'] >= grace_s and now - issued.get(n, 0) >= grace_s
        finished = finished or stuck
        if finished and refill_open(vm, c, now, max_s, job_max_s):
            refill.append(i)
    return refill, scrub


def sweep_verdict(vm, runners, now, idle_s=IDLE_S, grace_s=NO_JOB_STARTUP_S, aqa_max_s=AQA_MAX_S):
    """Sweeper for VMs the pool logic does not own (no nbci label: other code, a lost state, the AQA agent):
    nbci-* / aqa-* only, never the controller or MIG members. Deleted when stopped, or (with a registered
    runner) no runner busy and older than grace + idle; without a runner, aqa-* after aqa_max_s, nbci-* after
    grace. vm: {name, status, created, mig}; runners: the registrations that map to this VM."""
    n = vm['name']
    if n == 'nbci-controller' or vm.get('mig') or not n.startswith(('nbci-', 'aqa-')):
        return None
    if vm['status'] in DEAD:
        return 'stopped (%s)' % vm['status']
    age = now - vm['created']
    if runners:
        return None if any(r.get('busy') for r in runners) or age < grace_s + idle_s else 'no busy runner %ds' % age
    if n.startswith('aqa-'):
        return 'older than %d min' % (aqa_max_s // 60) if age >= aqa_max_s else None
    return 'unowned nbci VM, no runner, %ds old' % age if age >= grace_s + idle_s else None


def deregister_runners(gh, org, runners, log=lambda *a: None):
    """DELETE each runner registration. GitHub answers 422 when the runner is busy: then the VM must be kept this
    pass (deleting it would kill a live job). Returns True when the VM may be deleted, False if any 422 came back.
    Other errors are logged and do not block the delete (the registration goes stale on its own)."""
    ok = True
    for r in runners:
        if external_runner(r.get('name')):
            continue            # persistent contabo-ci-*: not ours, never deregistered
        try:
            gh('orgs/%s/actions/runners/%s' % (org, r['id']), 'DELETE')
        except RuntimeError as e:
            if ' -> 422 ' in str(e):
                log('sweep', r.get('name'), 'runner busy (422): keeping VM this pass')
                ok = False
            else:
                log('sweep', r.get('name'), 'deregister failed: %s' % str(e)[:120])
    return ok


def created_despite_timeout(err, compute, zone, name):
    """create_vm: a wait_op timeout does not mean the insert failed; the VM may still come up. True when err is a
    timeout and the instance exists in this zone (GET), so the caller must not buy a second one in another zone.
    A 404 means it does not exist; any other GET failure is treated as 'may exist' (a stray VM is swept, a duplicate bills)."""
    if 'timed out' not in str(err):
        return False
    try:
        return bool(compute('/zones/%s/instances/%s' % (zone, name)))
    except RuntimeError as e:
        return ' 404 ' not in str(e)


def images_to_delete(imgs):
    """Images of the family to delete: everything but the newest (by creationTimestamp)."""
    return [i['name'] for i in sorted(imgs, key=lambda i: i['creationTimestamp'], reverse=True)[1:]]


def stale_runner(r, live_vm_names, now_unused=None):
    """An offline, idle nbci-*/aqa-* registration whose VM is gone. The controller's own nb-ctl runners never."""
    n = r['name']
    if r.get('busy') or r.get('status') != 'offline' or n.startswith('nbci-ctl-') or not n.startswith(('nbci-', 'aqa-')) \
            or external_runner(n):
        return False
    return vm_of(n, live_vm_names) is None



def vm_name_of(runner_name):
    """VM of a runner name without a live VM list (the VM may be gone): a slot runner's VM, else the name."""
    m = SLOT_RE.match(runner_name or '')
    return m.group('vm') if m else runner_name


def lost_vms(known, current, deleted_by_us, stopped, finished=lambda name: False):
    """VMs GCE took back: seen live last pass and now gone without a delete of ours, or found stopped (a Spot
    preemption with instanceTerminationAction DELETE passes through TERMINATED). aqa-* VMs delete themselves at exit:
    finished(name) is True when the replay wrote its result.json, so those are not preemptions."""
    gone = (set(known) - set(current) - set(deleted_by_us)) | (set(stopped) & set(known))
    return sorted(n for n in gone if not (n.startswith('aqa-') and finished(n)))


def preempt_retry(f, preempted, retried):
    """Re-run the failed jobs of a run once when the job died with its VM: the runner's VM was preempted (Spot)
    and the job ended failure/cancelled. Any repo mode; at most once per run (retried: {run id: time})."""
    return f.get('conclusion') in ('failure', 'cancelled') and vm_name_of(f.get('runner', '')) in preempted \
        and str(f.get('run')) not in retried and int(f.get('attempt') or 1) == 1


# ── self-heal, metrics and alert helpers (Pulse 652ffcd8) ────────────────────────────────────────────
STUCK_JOB_S = P.get('routing.stuck_job_s')   # a queued job older than this with a class we serve and no live VM of that class is re-bought


def stuck_jobs(waiting, served, live_classes, classes, now, stuck_s=STUCK_JOB_S):
    """Ids of queued jobs whose 'served' mark must be cleared so the next pass buys a VM again: older than stuck_s,
    served by one of our classes (not a controller-hosted one), a VM was already bought for them (mark present) yet
    no live VM of their class exists (it was preempted, died or never registered)."""
    out = []
    for j in waiting:
        c = class_for(j['labels'], classes)
        if not c or c.get('host') == 'controller' or now - j['created'] < stuck_s:
            continue
        if str(j['id']) in served and c['name'] not in live_classes:
            out.append(j['id'])
    return out


def orphan_disk(d, now, stem='nbci', min_age_s=600):
    """True for an unattached disk of ours (label stem=1) or named nbci-* / aqa-*, older than min_age_s."""
    mine = d.get('labels', {}).get(stem) == '1' or d['name'].startswith(('nbci-', 'aqa-'))
    return bool(mine and not d.get('users') and now - ts(d['creationTimestamp']) > min_age_s)


def minutes_warn80(used, cap):
    """True from 80 % of the daily VM-minutes cap up to (not including) the cap itself."""
    return cap > 0 and 0.8 * cap <= used < cap


def idle_overdue(vm, busy_at, now, idle_s, grace_s=IDLE_ALERT_EXTRA_S, boot_grace_s=NO_JOB_STARTUP_S):
    """A packed RUNNING VM that has had no busy slot for idle_s + grace_s (since its last busy time, else its
    creation) and is still there: the delete did not happen. Never inside the boot grace (provisioning VMs
    have no busy slot yet)."""
    if vm.get('status') != 'RUNNING' or vm.get('slots', 1) <= 1:
        return False
    if now - vm['created'] < boot_grace_s:
        return False
    since = max(busy_at or 0, 0) or vm['created']
    return now - since >= idle_s + grace_s


MEM_RE = re.compile(r'nbci-mem (\d\d:\d\d:\d\d) mem_total=(\d+) used=(\d+) avail=(\d+)(?: swap_used=(\d+))? load=([\d.]+) busy=(\d+)')


def parse_mem_lines(text):
    """Samples from serial console text: {t, total, used, avail, swap, load, busy} (MB, load, busy slots)."""
    out = []
    for m in MEM_RE.finditer(text or ''):
        out.append({'t': m.group(1), 'total': int(m.group(2)), 'used': int(m.group(3)), 'avail': int(m.group(4)),
                    'swap': int(m.group(5) or 0), 'load': float(m.group(6)), 'busy': int(m.group(7))})
    return out


def fold_peaks(peaks, samples):
    """Running peaks of one VM: {mem, load, swap, avail_pct_min}; samples from parse_mem_lines."""
    p = dict(peaks or {})
    for s in samples:
        p['mem'] = max(p.get('mem', 0), s['used']); p['load'] = max(p.get('load', 0.0), s['load'])
        p['swap'] = max(p.get('swap', 0), s['swap'])
        pct = 100.0 * s['avail'] / s['total'] if s['total'] else 100.0
        p['avail_pct_min'] = min(p.get('avail_pct_min', 100.0), pct)
    return p


def mem_pressure(samples, min_avail_pct=10.0, max_swap_mb=2048):
    """Reason string when the latest sample shows memory pressure (avail < 10 % of total or swap_used > 2048 MB)."""
    if not samples:
        return None
    s = samples[-1]
    if s['total'] and 100.0 * s['avail'] / s['total'] < min_avail_pct:
        return 'available memory %d of %d MB (< %d%%)' % (s['avail'], s['total'], min_avail_pct)
    if s['swap'] > max_swap_mb:
        return 'swap used %d MB (> %d)' % (s['swap'], max_swap_mb)
    return None


def acc_busy(stat, busy, dt_s):
    """Add dt_s seconds to a VM's busy or idle account (stat = {'busy_s', 'idle_s'})."""
    k = 'busy_s' if busy else 'idle_s'
    stat[k] = stat.get(k, 0) + max(0, dt_s)
    return stat


def vm_metric(stat, name, c, prices, now, spot_lost=False):
    """kind=vm record of a VM that is gone. stat: controller bookkeeping (created, slots, vcpu, busy_s, idle_s, jobs,
    peaks); c: its class dict."""
    created = stat.get('created', now)
    hrs = max(0, now - created) / 3600.0
    pk = stat.get('peaks') or {}
    return {'kind': 'vm', 'vm': name, 'class': c.get('name'), 'slots': stat.get('slots', 1), 'created': int(created),
            'deleted': int(now), 'busy_min': round(stat.get('busy_s', 0) / 60.0, 1), 'idle_min': round(stat.get('idle_s', 0) / 60.0, 1),
            'jobs': stat.get('jobs', 0), 'cost_usd': round(hourly_usd(dict(c, vcpu=stat.get('vcpu', c.get('vcpu', 0))), prices) * hrs, 4),
            'spot_lost': bool(spot_lost), 'peak_mem_mb': pk.get('mem'), 'peak_load': pk.get('load')}


def job_metric(j, cls_name, now):
    """kind=job record from a workflow_job completed webhook payload dict (created_at/started_at/completed_at epoch)."""
    started = j.get('started') or j['created']
    return {'kind': 'job', 'repo': j['repo'], 'job': j['name'], 'labels': j['labels'], 'class': cls_name,
            'runner': j.get('runner', ''), 'queued_s': int(max(0, started - j['created'])),
            'run_s': int(max(0, (j.get('completed') or now) - started)), 'conclusion': j.get('conclusion')}


def queue_metric(waiting, classes, now, live_vms, free_slots):
    by = {}
    for j in waiting:
        c = class_for(j['labels'], classes)
        k = c['name'] if c else 'other'
        by[k] = by.get(k, 0) + 1
    return {'kind': 'queue', 't': int(now), 'queued_by_class': by,
            'oldest_s': int(max([now - j['created'] for j in waiting] or [0])), 'live_vms': live_vms, 'free_slots': free_slots}


def metrics_path(kind, now):
    """metrics/nbci/<YYYY-MM-DD>/<kind>-<HHMM>.jsonl (UTC)."""
    g = time.gmtime(now)
    return 'metrics/nbci/%s/%s-%s.jsonl' % (time.strftime('%Y-%m-%d', g), kind, time.strftime('%H%M', g))


class MetricsBuffer:
    """Buffers records in memory; flush() uploads one object per kind (create-only) at most every interval_s and
    never raises: on failure the records go back (capped). upload(path, bytes) is injected (GCS in production)."""

    def __init__(self, upload, interval_s=300, cap=20000):
        self.upload, self.interval_s, self.cap = upload, interval_s, cap
        self.recs, self.last = [], 0.0
        import threading
        self.lock = threading.Lock()

    def add(self, rec, now=None):
        rec.setdefault('t', int(now or time.time()))
        with self.lock:
            self.recs.append(rec)
            if len(self.recs) > self.cap:
                del self.recs[:len(self.recs) - self.cap]

    def due(self, now):
        return bool(self.recs) and now - self.last >= self.interval_s

    def flush(self, now):
        with self.lock:
            if not self.due(now):
                return 0
            batch, self.recs, self.last = self.recs, [], now
        by = {}
        for r in batch:
            by.setdefault(r['kind'], []).append(r)
        sent, back = 0, []
        for kind, rs in by.items():
            try:
                self.upload(metrics_path(kind, now), ('\n'.join(json.dumps(r, separators=(',', ':')) for r in rs) + '\n').encode())
                sent += len(rs)
            except Exception:
                back += rs
        with self.lock:
            self.recs = (back + self.recs)[-self.cap:]
        return sent


def health_ok(heartbeat, started, now, healthz_code, active, max_age_s=180):
    """After an update: nbci active, /healthz 200 and a loop heartbeat written after the restart and < 3 min old."""
    return bool(active) and healthz_code == 200 and heartbeat >= started and now - heartbeat <= max_age_s


def pass_logged(journal):
    """True when the loop logged at least one full pass (nbci.py tick ends with a 'HH:MM:SS mode=...' line)."""
    return bool(re.search(r'^(\d\d:\d\d:\d\d )?mode=', journal or '', re.M))


def update_healthy(heartbeat, started, now, healthz_code, active, journal):
    """health_ok plus one full loop pass logged after the restart (journal = nbci log since the restart)."""
    return health_ok(heartbeat, started, now, healthz_code, active) and pass_logged(journal)


def checks_green(payload):
    """GitHub check-runs payload of a commit: green only if there is at least one run, all of them (the whole list
    fits in the page) completed with success/skipped/neutral. Pending, failed or none = not green."""
    runs = (payload or {}).get('check_runs') or []
    if not runs or (payload or {}).get('total_count', 0) > len(runs):
        return False
    return all(r.get('status') == 'completed' and r.get('conclusion') in ('success', 'skipped', 'neutral') for r in runs)


def commit_green(payload, events):
    """GitHub actions/runs payload (?head_sha=) of a commit: green only from workflow runs whose event is in `events`
    (policy drift.green_events: push / pull_request CI). repository_dispatch (aqa-autofix), workflow_dispatch and
    schedule runs never decide it, red or green. Needs >= 1 such run, all completed success/skipped/neutral, and the
    whole list on the page. Pending, failed or none = not green."""
    d = payload or {}
    runs = d.get('workflow_runs') or []
    if d.get('total_count', 0) > len(runs):
        return False
    ci = [r for r in runs if r.get('event') in set(events or ())]
    return bool(ci) and all(r.get('status') == 'completed' and r.get('conclusion') in ('success', 'skipped', 'neutral') for r in ci)


def update_action(ref, old, new, bad):
    """What the 10-min updater does. ref: nbci-ref metadata; old/new: current and fetched sha; bad: sha that failed
    health before. 'pinned' = ref is a sha (never auto-moves); 'skip' = nothing new or known bad; 'update'."""
    if re.fullmatch(r'[0-9a-f]{40}', ref or ''):
        return 'pinned'
    if not new or new == old or new == bad:
        return 'skip'
    return 'update'


# -- Warm floor: RETIRED (user 2026-12-01, "no warm CI/AutoQA VMs ever"). ci/runner-labels.json must not carry a
# "warm" entry (tests/test_nbci_warm.py enforces it) and bootstrap.sh removes the cron and pins WARM_FILE to 'off', so
# warm_on() is always False and every VM follows the 3-min idle delete (VM + disk). The helpers below stay only so an
# absent config is handled explicitly; with no config they keep nothing and buy nothing.
WARM_FILE = '/var/lib/nbci/warm'
WARM_ROTATE_S = 1800    # replace a warm VM this long before its refill closes (caller passes JOB_MAX_S + boot)


def warm_window(now, w):
    if not w or int(w.get('count', 0)) <= 0 or not w.get('class'):
        return False
    t = time.gmtime(now + 60 * int(w.get('tz_offset_min', 0)))
    if t.tm_wday not in w.get('days', [0, 1, 2, 3, 4, 5]):
        return False
    return w.get('start', '09:00') <= '%02d:%02d' % (t.tm_hour, t.tm_min) < w.get('end', '21:00')


def warm_on(now, w, flag):
    """Warm floor active only with a "warm" config AND the flag 'on' AND inside the window. No config -> False."""
    if not w:
        return False
    return (flag or '').strip() == 'on' and warm_window(now, w)


def _warm_live(vms, w):
    return [v for v in vms if v.get('cls') == w.get('class') and v.get('status') in LIVE and not v.get('builder')]


def warm_keep(vms, w):
    """Names the warm floor exempts from idle / no-job deletion: the youngest `count` live VMs of the class. Once a
    replacement (warm_want) exists, the old one is no longer among them and follows the normal 3-min idle delete;
    its refill is closed by then, so it could not take a job anyway. Never exempts from lifetime / stopped."""
    live = sorted(_warm_live(vms, w), key=lambda v: -v.get('created', 0))
    return {v['name'] for v in live[:int(w.get('count', 0))]}


def warm_want(vms, w, now, max_s, rotate_s=WARM_ROTATE_S):
    """Warm VMs to buy now: count minus live VMs of the class that still have more than rotate_s to live."""
    fresh = [v for v in _warm_live(vms, w) if now - v.get('created', now) < max_s - rotate_s]
    return max(0, int(w.get('count', 0)) - len(fresh))


def warm_exempt(why, name, keep):
    """pool_verdict reason after the warm floor: idle / no-job deletes are dropped for kept VMs, everything else stays."""
    if why and name in keep and (why.startswith('idle') or why.startswith('no job')):
        return None
    return why


def read_flag(path=WARM_FILE):
    try:
        with open(path) as f:
            return f.read(32)
    except OSError:
        return ''

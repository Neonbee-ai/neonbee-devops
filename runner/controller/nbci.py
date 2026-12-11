#!/usr/bin/env python3
"""nb-ci controller: the one always-on piece of Neonbee CI. Runs on a free-tier e2-micro (us-central1)
as systemd `nbci` behind Caddy (HTTPS for the GitHub App webhook at https://<ip>.sslip.io/gh).

Per job, one VM: a queued workflow_job (webhook, reconciled by slow polling) whose labels match a
class in ci/runner-labels.json gets one VM from image family nb-ci-runner with a one-job JIT runner:
Spot for gate/test classes, no VM class for the ship runner (nb-deploy-v2 is the one controller-VM runner).
Every VM: max-run-duration 90 min with DELETE, no service account, ephemeral IP, auto-delete disk.
Deleted when its job completes, when no job started 5 min after boot, or when stopped (a guest
shutdown only STOPS a VM and its disk keeps billing). Orphan nb-ci disks are swept every pass.
route/notify jobs (nb-route) run on 2 runners on this VM itself: no VM boot for 10-second jobs.

Budget: one 32-vCPU quota for CI + AutoQA, priority deploy > gate > AutoQA (AutoQA's allowance is
published as org variable NB_AUTOQA_VCPU_ALLOWANCE). Daily spend cap (ci/policy.json budget.daily_usd)
computed from real prices; Teams at 50/80/100 %; at 100 % only deploy VMs start.
No fallback runner: while GCP cannot start VMs (billing, quota, API, stock-out in 2+ zones) jobs wait and
Pulse is alerted; no Mac Mini ever gets CI labels. Off switch: org variable NB_CI_MODE=legacy -> no VMs,
no train merges; auto -> this design.

GitHub API budget (App: 5,000 + 50 x (54-20) = 6,700 calls/h; 304 answers are free):
  webhooks deliver jobs/PR/push events; reconcile every 5 min: repos (ETag) + 1 runs list per
  repo pushed in the last 2 h (ETag) ~= 12 x (1 + ~10) = ~130/h; runners list 120/h; per VM ~3 calls;
  train ~4 calls per event + a 10-min sweep of TRAIN_REPOS pull lists (ETag). Typical < 800/h, a
  54-repo release day < 3,000/h. Without webhooks the reconcile tightens to 60 s (~1,500/h). The
  governor (GitHub.low) pauses train sweeps and reports below 1,000 left.

Modes: loop | once | status | drain | build-image | set-hook. DRY_RUN=1 (default) changes nothing.
"""
import base64, hashlib, hmac, http.server, json, os, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nbci_logic as L
import nbci_ledger as LEDGER  # noqa: E402  the ONE shared daily-spend ledger (main + org-scaler)
import nbci_policy as P  # noqa: E402  the only source of lifecycle/time/cost values (ci/policy.json)
import nbci_aqa as A  # noqa: E402
import nb_release  # noqa: E402
import nb_pulse  # noqa: E402
import nbci_deploy as D  # noqa: E402  Phase 5 central deploy dispatch
import nbci_gate as GT  # noqa: E402  Phase 6 central PR gate dispatch
from nbci_io import GCP, GitHub, job_log, log, meta, req, teams  # noqa: E402

E = os.environ.get
ORG = E('ORG', 'Neonbee-ai')
PROJECT = E('GCP_PROJECT', 'gen-lang-client-0521938031')
REGION = E('GCP_REGION', 'us-central1')
ZONES = E('GCP_ZONES', 'us-central1-a,us-central1-b,us-central1-c,us-central1-f').split(',')
CFG = os.path.join(HERE, '..', '..', 'ci')
STATE_FILE = E('STATE_FILE', '/var/lib/nbci/state.json')
HEARTBEAT_FILE = E('HEARTBEAT_FILE', '/var/lib/nbci/heartbeat')
# Lifecycle/time/cost values: ci/policy.json only (nbci_policy); no env or metadata override (tests/test_policy_invariants.py).
# POL = the policy with this role's overrides (NBCI_ROLE is identity, not a knob: org-scaler reconcile/poll/boot/budget).
POL = P.load(role=E('NBCI_ROLE', 'main'))
POLL_S, RECONCILE_S = P.get('poll.poll_s', POL), P.get('poll.reconcile_s', POL)
CAP_USD = float(P.get('budget.daily_usd', POL))
MAX_RUN_S = L.MAX_RUN_S
# packed VMs (class "slots" > 1): reused while jobs flow, deleted after IDLE_S without a busy slot; hard lifetime
# vm.max_run_s.packed_vm (GCE maxRunDuration); the controller's soft limit MAX_VM_S is backstop_s earlier; no slot
# takes a new job after MAX_VM_S - JOB_MAX_S, so a job that starts always finishes before the hard limit
MAX_VM_S = L.MAX_VM_S
WARM_FILE = E('WARM_FILE', L.WARM_FILE)   # pinned 'off' by bootstrap.sh; warm pool retired 2026-12-01
JOB_MAX_S = L.JOB_MAX_S
IDLE_S = L.IDLE_S
# vm.boot: image (prebuilt family) | startup (stock ubuntu + provision.sh as startup-script, no image)
RUNNER_BOOT = P.get('vm.boot', POL)
IMAGE_FAMILY, IMAGE_MAX_AGE_D = E('IMAGE_FAMILY', 'nb-ci-runner'), P.get('vm.image_max_age_d', POL)
REPORT_HOUR = P.get('poll.report_hour_utc', POL)
STEM = E('NBCI_STEM', 'nbci')
# NBCI_ROLE=org-scaler: a second, scale-only instance for another GitHub org (systemd nbci-<org>, own env, state, stem,
# labels file and GitHub token). It only buys/refills/deletes its own <stem>-* VMs for that org's queued jobs: no AQA,
# no project-wide sweeper (it would see the main instance's nbci-* VMs as orphans), no merge train / release, no Pulse
# failure reports, no webhook / DNS, no image build, no metrics upload and no org-variable writes.
ROLE = E('NBCI_ROLE', 'main')
SCALER = ROLE == 'org-scaler'
LABELS_FILE = E('NBCI_LABELS_FILE', '')
DEFAULT_CLS = E('NBCI_DEFAULT_CLASS', 'gate')     # class of a VM without an nb-class label (org-scaler: its only class)
POLL_WINDOW_S = P.get('poll.poll_window_h', POL) * 3600    # repos pushed this recently are polled for queued jobs
# HANDS_OFF_LEGACY=1 (default; canary): the controller only ever touches its own nbci-* VMs/runners. No legacy
# runner deregistration, no fallback-Mini label changes, no org-variable writes. Set 0 once nb-ci owns the fleet.
HANDS_OFF = E('HANDS_OFF_LEGACY', '1') == '1'
STALE = ('nbci-',) if HANDS_OFF else tuple(E('STALE_RUNNER_PREFIXES', 'nbci-,gcp-burst-,contabo,nb-runner-').split(','))
BOT_LOGINS = set(E('BOT_LOGINS', 'nb-ci[bot]').split(','))
ALLOWED_PUSHERS = set(filter(None, E('ALLOWED_PUSHERS', '').split(',')))
DRY = E('DRY_RUN', '1') == '1'
HEALTH_MAX_S = P.get('poll.health_max_s', POL)
STALE_EVENT_S = P.get('poll.stale_event_s', POL)
PULSE_URL = E('PULSE_MCP_URL') or 'https://pulse.moonhive.in/mcp'   # an empty value in /etc/nbci.env used to switch Pulse off silently
# Stable webhook host (DNS-only A record, updated on every boot by the ops/nbci-dns workflow); sslip.io is the fallback
NBCI_HOST = E('NBCI_HOST', 'nbci.moonhive.in')
DNS_BRANCH, DNS_REPO = E('NBCI_DNS_BRANCH', 'ops/nbci-dns'), E('NBCI_DNS_REPO', 'neonbee-devops')
ALERT_TASK = E('NBCI_ALERT_TASK', '71b8be5b')       # Pulse "[nbci] alerts" (Neonbee project): one comment per incident
DAILY_VM_MIN = float(P.get('budget.daily_vm_min', POL))   # all nbci + AQA VM-minutes per UTC day; at the cap no VM starts
AQA_MAX_S = L.AQA_MAX_S
PULSE_SKIP_CHECKS = set(filter(None, E('PULSE_SKIP_CHECKS', 'Gate').split(',')))   # the aggregate Gate job repeats its parts' failure             # any aqa-* VM (ours or the AQA agent's) older than this is reaped

LOCK = threading.Lock()
METRICS_BUCKET = E('NBCI_METRICS_BUCKET', 'neonbee-aqa-0521938031')
STUCK_JOB_S = L.STUCK_JOB_S
MEM_SAMPLE_S = P.get('poll.mem_sample_s', POL)
METRICS = L.MetricsBuffer(lambda p, b: None)   # main() wires the GCS uploader
EVENTS = {'jobs': {}, 'done_runners': set(), 'dirty_repos': set(), 'last_event': 0, 'waits': [], 'pushes': [], 'prs': [], 'failed': [], 'aqa': [], 'redruns': []}


ts = L.ts   # offset-aware (GCE timestamps are -08:00)


# ── webhook receiver (Caddy terminates TLS and proxies to 127.0.0.1:8787) ─────────────────────────
class Hook(http.server.BaseHTTPRequestHandler):
    secret = b''

    def log_message(self, *a):
        pass

    def do_GET(self):
        """/healthz for the GCP uptime check: 200 while the loop heartbeat is fresh, else 503. No data leaves."""
        try: age = time.time() - int(open(HEARTBEAT_FILE).read().strip())
        except (OSError, ValueError): age = 1e9
        ok = self.path.split('?')[0] == '/healthz' and age < HEALTH_MAX_S
        self.send_response(200 if ok else 503); self.send_header('Content-Type', 'text/plain'); self.end_headers()
        self.wfile.write(b'ok\n' if ok else b'stale\n')

    def do_POST(self):
        body = self.rfile.read(min(int(self.headers.get('Content-Length', 0)), 5_000_000))
        sig = 'sha256=' + hmac.new(self.secret, body, hashlib.sha256).hexdigest()
        if not self.secret or not hmac.compare_digest(sig, self.headers.get('X-Hub-Signature-256', '')):
            self.send_response(401); self.end_headers(); return
        self.send_response(202); self.end_headers()
        try:
            on_event(self.headers.get('X-GitHub-Event', ''), json.loads(body))
        except Exception as e:
            log('event error', str(e)[:200])


def on_event(kind, ev):
    with LOCK:
        EVENTS['last_event'] = time.time()
        repo = (ev.get('repository') or {}).get('name', '')
        if repo: EVENTS.setdefault('recent', {})[repo] = time.time()     # a re-run never moves pushed_at: the poll must still see it
        if kind == 'workflow_job':
            j = ev['workflow_job']
            if ev['action'] in ('queued', 'waiting'):
                if time.time() - ts(j['created_at']) > STALE_EVENT_S:
                    return              # a redelivered/late event: the queued-job poll is the truth for old jobs
                EVENTS['jobs'][j['id']] = {'id': j['id'], 'repo': repo, 'name': j['name'], 'labels': j['labels'],
                                           'created': ts(j['created_at'])}
            else:
                EVENTS['jobs'].pop(j['id'], None)
                if ev['action'] == 'in_progress' and j.get('started_at'):
                    EVENTS['waits'].append(max(0, ts(j['started_at']) - ts(j['created_at'])))
                rn = j.get('runner_name') or ''
                if ev['action'] == 'completed' and rn.startswith(STEM + '-') and not rn.startswith('nbci-ctl-'):
                    EVENTS['done_runners'].add(rn)
                if ev['action'] == 'completed':
                    EVENTS.setdefault('jobdone', []).append({
                        'repo': repo, 'name': j['name'], 'labels': j['labels'], 'runner': rn, 'conclusion': j.get('conclusion'),
                        'created': ts(j['created_at']), 'started': ts(j['started_at']) if j.get('started_at') else None,
                        'completed': ts(j['completed_at']) if j.get('completed_at') else None})
                if ev['action'] == 'completed' and j.get('conclusion') in ('failure', 'cancelled') and rn.startswith(STEM + '-'):
                    EVENTS['failed'].append({'repo': repo, 'job': j['id'], 'run': j['run_id'], 'attempt': j.get('run_attempt', 1),
                                             'name': j['name'], 'conclusion': j['conclusion'], 'runner': rn,
                                             'sha': j.get('head_sha', ''), 'branch': j.get('head_branch') or '',
                                             'url': j.get('html_url', '')})
                if ev['action'] == 'completed' and j.get('conclusion') == 'success':
                    EVENTS['passed'] = (EVENTS.get('passed', []) + [{'repo': repo, 'name': j['name'], 'sha': j.get('head_sha', ''),
                                                                     'url': j.get('html_url', '')}])[-200:]
        elif kind in ('pull_request', 'check_suite', 'workflow_run', 'check_run'):
            EVENTS['dirty_repos'].add(repo)
            if kind == 'pull_request':
                EVENTS['prs'] = (EVENTS['prs'] + [dict(ev, _repo=repo)])[-200:]
            wr = ev.get('workflow_run') or {}
            if kind == 'workflow_run' and ev.get('action') == 'completed' and wr.get('conclusion') == 'success' \
                    and time.time() - ts(wr.get('updated_at') or wr.get('created_at') or '1970-01-01T00:00:00Z') < 7200:
                EVENTS['aqa'] = (EVENTS['aqa'] + [{'repo': repo, 'run': {k: wr.get(k) for k in (
                    'id', 'name', 'event', 'conclusion', 'head_branch', 'head_sha', 'workflow_id', 'html_url')}}])[-50:]
            if kind == 'workflow_run' and ev.get('action') == 'completed' and wr.get('conclusion') == 'failure':
                EVENTS['redruns'] = (EVENTS['redruns'] + [{'repo': repo, 'run': {k: wr.get(k) for k in (
                    'id', 'name', 'event', 'conclusion', 'head_branch', 'head_sha', 'workflow_id', 'html_url')}}])[-50:]
        elif kind == 'push':
            EVENTS['pushes'] = (EVENTS['pushes'] + [dict(ev, _repo=repo)])[-200:]


# ── GitHub / GCE state ──────────────────────────────────────────────────────────────────────────────
def active_runs(gh, full_name):
    """Runs of one repo that may hold queued jobs, de-duplicated by id. The status-filtered lists alone miss runs:
    GitHub's ?status=queued / in_progress returned total_count 0 for neonbee-devops central-deploy / nb-gate runs
    whose status WAS queued (a later job waiting after route/fetch finished), so the full poll dropped their
    nb-auto jobs and no VM was bought (2026-12-02: jobs=8 -> 1 at 17:01). The unfiltered newest page is the truth
    for recent runs; the filtered lists still reach older active runs beyond that page."""
    out = {}
    for q in ('per_page=30', 'status=queued&per_page=30', 'status=in_progress&per_page=30'):
        for run in gh('repos/%s/actions/runs?%s' % (full_name, q), cache=True)['workflow_runs']:
            if run.get('status') != 'completed':
                out.setdefault(run['id'], run)
    return list(out.values())


def queued_jobs(gh, recent=None):
    """Slow-poll truth for the job table (webhooks can be missed). Repos pushed in the last 2 h, plus repos with a
    webhook event in the last 2 h (recent: {repo: unix time}): a re-run or workflow_dispatch never moves pushed_at,
    and the poll used to drop such a queued job from the table (2026-11-27: help-fe build-deploy re-run waited, jobs=0)."""
    out, since = {}, time.time() - POLL_WINDOW_S
    hot = {n for n, t in (recent or {}).items() if t >= since}
    for r in gh('orgs/%s/repos?sort=pushed&direction=desc&per_page=100' % ORG, cache=True):
        if r['archived'] or ((not r['pushed_at'] or ts(r['pushed_at']) < since) and r['name'] not in hot):
            continue
        for run in active_runs(gh, r['full_name']):
            try:
                jobs = gh('repos/%s/actions/runs/%s/jobs?filter=latest&per_page=100' % (r['full_name'], run['id']), cache=True)['jobs']
            except Exception as e:
                if ' 404 ' not in str(e):
                    raise
                continue        # the run was deleted after it was listed: gone, it has no jobs to track (guard error 2026-12-10)
            for j in jobs:
                if j['status'] == 'queued' and j['labels']:
                    out[j['id']] = {'id': j['id'], 'repo': r['name'], 'name': j['name'], 'labels': j['labels'],
                                    'created': ts(j['created_at'])}
    return out


POLL = {'thread': None}


def full_poll(gh, recent):
    """Replace the job table with the slow-poll truth. Webhook jobs queued after the poll started (less 120 s of
    listing lag) survive, so a job that arrived during the ~2.5 min poll is never dropped. Job ids are ints."""
    t0 = time.time()
    try:
        polled = queued_jobs(gh, recent)
    except Exception as e:
        log('full poll error', str(e)[:300])
        with LOCK: EVENTS['need_full_poll'] = True       # retried next pass
        return
    with LOCK:
        fresh = {k: j for k, j in EVENTS['jobs'].items() if j['created'] >= t0 - 120}
        EVENTS['jobs'] = {**fresh, **polled}


def start_full_poll(gh, recent):
    """At most one background full poll at a time; returns True when one was started."""
    t = POLL['thread']
    if t is not None and t.is_alive():
        return False
    POLL['thread'] = threading.Thread(target=full_poll, args=(gh, recent), daemon=True, name='nbci-full-poll')
    POLL['thread'].start()
    return True


def runners(gh):
    out, pg = [], 1
    while True:
        d = gh('orgs/%s/actions/runners?per_page=100&page=%d' % (ORG, pg), cache=True)
        out += d['runners']
        if not d['runners'] or len(out) >= d['total_count']:
            return out
        pg += 1


def our_vms(gcp):
    vms = []
    for z in ZONES:
        for v in gcp.compute('/zones/%s/instances?filter=labels.%s%%3D1' % (z, STEM)).get('items', []):
            lab = v.get('labels', {}); md = v.get('metadata', {}); items = md.get('items', [])
            vms.append({'name': v['name'], 'zone': z, 'status': v['status'], 'created': ts(v['creationTimestamp']),
                        'cls': lab.get('nb-class', DEFAULT_CLS), 'builder': lab.get('nb-role') == 'builder',
                        'vcpu': int(v['machineType'].rsplit('-', 1)[1]),
                        'jit': any(i['key'] == 'jit' for i in items),
                        'slots': int(lab.get('nb-slots', '1') or 1),
                        'slot_names': {int(i['key'][5:]): i['value'] for i in items if i['key'].startswith('slot-') and i['value']},
                        'slot_jits': {int(i['key'][4:]) for i in items if i['key'].startswith('jit-') and i.get('value')},
                        'md_fp': md.get('fingerprint')})
    return vms


def all_instances(gcp):
    """Every instance of the project (one aggregated call): the sweeper's view and AQA's live quota share."""
    out, tok = [], ''
    while True:
        d = gcp.compute('/aggregated/instances?maxResults=500' + ('&pageToken=' + tok if tok else ''))
        for scope in d.get('items', {}).values():
            for v in scope.get('instances', []):
                out.append({'name': v['name'], 'zone': v['zone'].rsplit('/', 1)[1], 'status': v['status'],
                            'created': ts(v['creationTimestamp']), 'labels': v.get('labels', {}),
                            'vcpu': int((v['machineType'].rsplit('-', 1)[1]) if v['machineType'].rsplit('-', 1)[1].isdigit() else 2),
                            'ip': any(a.get('natIP') for n in v.get('networkInterfaces', []) for a in n.get('accessConfigs', [])),
                            'mig': any(i['key'] == 'created-by' for i in v.get('metadata', {}).get('items', []))})
        tok = d.get('nextPageToken')
        if not tok:
            return out


def quota(gcp):
    """Live quota {metric: (limit, usage)}: the global vCPU cap plus the region's vCPU / E2 / IP / instance / SSD
    quotas, and the controller's own vCPU ceiling MAX_VCPU."""
    out = {}
    for q in gcp.compute('')['quotas']:
        if q['metric'] == 'CPUS_ALL_REGIONS':
            out['CPUS_ALL_REGIONS'] = (q['limit'], q['usage'])
    for q in gcp.compute('/regions/' + REGION)['quotas']:
        if q['metric'] in ('CPUS', 'IN_USE_ADDRESSES', 'INSTANCES', 'SSD_TOTAL_GB'):
            out[q['metric']] = (q['limit'], q['usage'])
    out['MAX_VCPU'] = (int(E('MAX_VCPU', '32')), 0)
    return out


def aqa_usage(insts):
    """vCPU / external IPs held by live aqa-* VMs (they draw from the AQA reserve first)."""
    live = [v for v in insts if v['name'].startswith('aqa-') and v['status'] in L.LIVE]
    return {'vcpu': sum(v['vcpu'] for v in live), 'ips': sum(1 for v in live if v['ip'])}


def free_vcpu(gcp):
    g = {q['metric']: q for q in gcp.compute('')['quotas']}['CPUS_ALL_REGIONS']
    rq = {q['metric']: q for q in gcp.compute('/regions/' + REGION)['quotas']}
    r, fam = rq.get('CPUS', g), rq.get('E2_CPUS', rq.get('CPUS', g))   # E2 family quota (us-central1: 24)
    cap = int(E('MAX_VCPU', '32'))
    return max(0, min(int(g['limit'] - g['usage']), int(r['limit'] - r['usage']), int(fam['limit'] - fam['usage']),
                      cap - int(g['usage'])))


BOOT_FALLBACK = False    # set by image_link when vm.boot=image but the family is missing


def image_link(gcp, st=None):
    """Boot image link. The fallback flag is mirrored into state `st` (saved each tick, restored by load_state) so a
    controller restart keeps the longer startup grace for VMs that booted on the stock image."""
    if RUNNER_BOOT == 'startup':
        return L.STOCK_IMAGE
    global BOOT_FALLBACK
    try:
        link = gcp.compute('/global/images/family/' + IMAGE_FAMILY)['selfLink']
        BOOT_FALLBACK = False
        if st is not None: st['boot_fallback'] = False
        return link
    except Exception as e:      # family not baked yet (or unreadable): stock Ubuntu + provision.sh, longer boot grace
        BOOT_FALLBACK = True
        if st is not None: st['boot_fallback'] = True
        log('image family %s unavailable (%s): booting stock + provision.sh' % (IMAGE_FAMILY, str(e)[:120]))
        return L.STOCK_IMAGE


def gen_jit(gh, name, c):
    return gh('orgs/%s/actions/runners/generate-jitconfig' % ORG, 'POST',
              {'name': name, 'runner_group_id': 1, 'labels': c['labels'], 'work_folder': '_work'})


def create_vm(gh, gcp, c, failures, image, issued=None):
    name = '%s-%s-%s' % (STEM, c['name'], time.strftime('%m%d%H%M%S', time.gmtime()) + str(int(time.time() * 1000) % 1000))
    if L.packed(c):
        name += os.urandom(2).hex()      # several packed VMs can be bought in one pass; names must never collide
    n_slots = L.slots_of(c)
    if DRY:
        log('DRY create', name, c['machine'], 'spot' if c['spot'] else 'standard', 'slots=%d' % n_slots); return True
    jits, slots = [], None
    if L.packed(c):          # one JIT config per slot; the controller refills each slot after its job
        now = time.time(); slots = []
        try:
            for i in range(1, n_slots + 1):
                rn = L.slot_name(name, i, now + i); j = gen_jit(gh, rn, c); jits.append(j)
                slots.append((i, rn, j['encoded_jit_config']))
                if issued is not None: issued[rn] = now
        except RuntimeError as e:
            log('jit failed', name, str(e)[:160]); _dereg_all(gh, jits); return False
        jit = None
    else:
        jit = gen_jit(gh, name, c); jits = [jit]
    life = L.PACKED_MAX_RUN_S if slots else MAX_RUN_S
    sched = {'instanceTerminationAction': 'DELETE', 'maxRunDuration': {'seconds': life},
             'automaticRestart': False, 'onHostMaintenance': 'TERMINATE' if c['spot'] else 'MIGRATE'}   # e2 standard (deploy) VMs cannot use TERMINATE
    if c['spot']:
        sched['provisioningModel'] = 'SPOT'
    boot = L.effective_boot(RUNNER_BOOT, image)
    prov = open(os.path.join(HERE, '..', 'image', 'provision.sh')).read() if boot == 'startup' or slots else ''
    slots_sh = open(os.path.join(HERE, '..', 'image', 'slots.sh')).read() if slots else ''
    src, items = L.boot_plan(boot, image, prov, jit and jit['encoded_jit_config'], slots, slots_sh)
    for z in ZONES:
        body = {'name': name, 'machineType': 'zones/%s/machineTypes/%s' % (z, c['machine']),
                'labels': {STEM: '1', 'nb-class': c['name'], 'nb-slots': str(n_slots)}, 'scheduling': sched,
                'disks': [{'boot': True, 'autoDelete': True, 'initializeParams': {
                    'sourceImage': src, 'diskSizeGb': str(c.get('disk_gb', 30)),
                    'diskType': 'zones/%s/diskTypes/pd-balanced' % z, 'labels': {STEM: '1'}}}],
                'networkInterfaces': [{'network': 'global/networks/default',
                                       'accessConfigs': [{'type': 'ONE_TO_ONE_NAT', 'name': 'External NAT'}]}],
                'serviceAccounts': L.service_accounts(c, PROJECT), 'metadata': {'items': items}}
        try:
            gcp.wait_op(gcp.compute('/zones/%s/instances' % z, 'POST', body), z, 120)
            log('created', name, c['machine'], z, 'spot' if c['spot'] else 'standard', 'slots=%d' % n_slots); return True
        except Exception as e:
            if L.created_despite_timeout(e, gcp.compute, z, name):
                log('created (after wait timeout)', name, c['machine'], z, 'spot' if c['spot'] else 'standard', 'slots=%d' % n_slots); return True
            k = L.classify_gce_error(str(e)); failures.append((z, k)); log('create failed', z, k, ' '.join(str(e).split())[:700])
            if k in ('billing', 'quota'):
                break
    _dereg_all(gh, jits)
    return False


def _dereg_all(gh, jits):
    for j in jits:
        try: gh('orgs/%s/actions/runners/%s' % (ORG, j['runner']['id']), 'DELETE')
        except RuntimeError: pass


def delete_vm(gh, gcp, vm, runner, why):
    """Never kills a running job: a busy runner keeps its VM, and every runner of the VM (one, or one per slot
    of a packed VM) is deregistered first (GitHub refuses with 422 if it took a job in the meantime)."""
    hard = why.startswith(L.LIFETIME)
    rs = runner if isinstance(runner, list) else [runner] if runner else []
    if any(r.get('busy') for r in rs) and vm['status'] not in L.DEAD and why != 'job completed' and not hard:
        return False
    if vm['status'] == 'STOPPING' and why.startswith('no job'):      # already deleted, only listed while it stops: the idempotent re-delete is not idle time
        log('delete retry', vm['name'], 'stopping, age %ss' % (why.split()[2].rstrip('s') if len(why.split()) > 2 else '?'))
    else:
        log('delete', vm['name'], why)
    if DRY:
        return True
    if vm['status'] not in L.DEAD and why != 'job completed':
        for r in rs:
            try: gh('orgs/%s/actions/runners/%s' % (ORG, r['id']), 'DELETE')
            except RuntimeError as e:
                if ' 404 ' not in str(e) and not hard:
                    log('keep', vm['name'], 'runner %s took a job' % r['name']); return False
    gcp.compute('/zones/%s/instances/%s' % (vm['zone'], vm['name']), 'DELETE')
    return True


def refill_slots(gh, gcp, vm, c, refill, scrub, rby, issued):
    """One setMetadata per packed VM: a fresh one-job JIT config for each finished slot (its old registration
    removed if still listed), and the JIT config of slots whose runner is online scrubbed from metadata."""
    if DRY:
        log('DRY slots', vm['name'], 'refill', refill, 'scrub', scrub); return
    i_ = gcp.compute('/zones/%s/instances/%s' % (vm['zone'], vm['name']))
    md = i_.get('metadata', {}); items = {x['key']: x.get('value', '') for x in md.get('items', [])}
    now = time.time(); made = []
    for i in refill:
        old = rby.get(items.get('slot-%d' % i, ''))
        if old and old.get('busy'):
            continue
        if old:
            try: gh('orgs/%s/actions/runners/%s' % (ORG, old['id']), 'DELETE')
            except RuntimeError as e:
                if ' 404 ' not in str(e): continue      # it took a job meanwhile
        rn = L.slot_name(vm['name'], i, now + i)
        j = gen_jit(gh, rn, c); issued[rn] = now; made.append(j)
        items['jit-%d' % i], items['slot-%d' % i] = j['encoded_jit_config'], rn
    for i in scrub:
        if i not in refill:
            items['jit-%d' % i] = ''
    try:
        gcp.compute('/zones/%s/instances/%s/setMetadata' % (vm['zone'], vm['name']), 'POST',
                    {'fingerprint': md.get('fingerprint'), 'items': [{'key': k, 'value': v} for k, v in items.items()]})
    except Exception:
        _dereg_all(gh, made); raise
    if refill: log('slots refilled', vm['name'], refill)


def sweep_disks(gcp):
    """Unattached disks of ours (label nbci=1) or named nbci-* / aqa-* (any owner), older than 10 min.
    Returns [(name, sizeGb)] of the orphans found (the caller alerts on each)."""
    found = []
    for z in ZONES:
        for d in gcp.compute('/zones/%s/disks' % z).get('items', []):
            if L.orphan_disk(d, time.time(), STEM) and (not SCALER or d.get('labels', {}).get(STEM) == '1'):
                log('orphan disk', d['name'], d.get('sizeGb'), 'GB'); found.append((d['name'], d.get('sizeGb')))
                if not DRY:
                    gcp.compute('/zones/%s/disks/%s' % (z, d['name']), 'DELETE')
    return found


def org_var(gh, name, value=None):
    if value is None:
        try: return gh('orgs/%s/actions/variables/%s' % (ORG, name), cache=True).get('value', '')
        except RuntimeError: return ''
    if DRY or HANDS_OFF or SCALER:
        return value
    try: gh('orgs/%s/actions/variables/%s' % (ORG, name), 'PATCH', {'value': value})
    except RuntimeError:
        gh('orgs/%s/actions/variables' % ORG, 'POST', {'name': name, 'value': value, 'visibility': 'all'})
    return value


def set_fallback(gh, runner, on, labels):
    """Adds (on) or removes (off) ONLY the fallback labels; the runner's legacy labels are never touched,
    so legacy repos keep their capacity whatever the controller does."""
    have = sorted(l['name'] for l in runner['labels'] if l.get('type') == 'custom')
    want = L.fallback_target(have, labels, on)
    if have == want:
        return False
    log('fallback runner', runner['name'], 'ON' if on else 'OFF', want, '(hands off: skipped)' if HANDS_OFF else '')
    if not DRY and not HANDS_OFF:
        if want: gh('orgs/%s/actions/runners/%s/labels' % (ORG, runner['id']), 'PUT', {'labels': want})
        else: gh('orgs/%s/actions/runners/%s/labels' % (ORG, runner['id']), 'DELETE')
    return True


def repo_mode(gh, st, repo, org_mode, now):
    c = st.setdefault('modes', {}).get(repo)
    if c and now - c[1] < 300:
        return c[0]
    try: rv = gh('repos/%s/%s/actions/variables/NB_CI_MODE' % (ORG, repo), cache=True).get('value', '')
    except RuntimeError: rv = ''
    m = L.repo_mode(rv, org_mode)
    st['modes'][repo] = (m, now)
    return m


# ── image (family nb-ci-runner), rebuilt weekly ────────────────────────────────────────────────────
def build_image(gcp, on_fail=None):
    try:
        _build_image(gcp)
    except Exception as e:
        log('image build failed', str(e)[:300])
        if on_fail: on_fail('weekly image build failed: %s (runner VMs keep the previous image)' % str(e)[:200])


def _build_image(gcp):
    """Builder VM from stock ubuntu-2404 runs runner/image/provision.sh and powers off; its disk becomes
    the next image of the family; builder + disk are deleted; only the 2 newest images are kept."""
    name = 'nbci-builder-%s' % time.strftime('%m%d%H%M', time.gmtime()); z = ZONES[0]
    script = open(os.path.join(HERE, '..', 'image', 'provision.sh')).read() + '\npoweroff\n'
    if DRY:
        log('DRY build-image', name); return
    body = {'name': name, 'machineType': 'zones/%s/machineTypes/e2-standard-4' % z,
            'labels': {STEM: '1', 'nb-role': 'builder'},
            'scheduling': {'provisioningModel': 'SPOT', 'instanceTerminationAction': 'DELETE',
                           'maxRunDuration': {'seconds': L.BUILDER_MAX_RUN_S}, 'automaticRestart': False, 'onHostMaintenance': 'TERMINATE'},
            'disks': [{'boot': True, 'autoDelete': False, 'initializeParams': {
                'sourceImage': 'projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64',
                'diskSizeGb': '30', 'diskType': 'zones/%s/diskTypes/pd-balanced' % z, 'labels': {STEM: '1'}}}],
            'networkInterfaces': [{'network': 'global/networks/default',
                                   'accessConfigs': [{'type': 'ONE_TO_ONE_NAT', 'name': 'External NAT'}]}],
            'serviceAccounts': [], 'metadata': {'items': [{'key': 'startup-script', 'value': script}]}}
    gcp.wait_op(gcp.compute('/zones/%s/instances' % z, 'POST', body), z)
    end = time.time() + 2400
    while time.time() < end and gcp.compute('/zones/%s/instances/%s' % (z, name))['status'] != 'TERMINATED':
        time.sleep(20)
    try:
        img = 'nb-ci-runner-%s' % time.strftime('%Y%m%d-%H%M', time.gmtime())
        gcp.wait_op(gcp.compute('/global/images', 'POST', {
            'name': img, 'family': IMAGE_FAMILY, 'sourceDisk': 'zones/%s/disks/%s' % (z, name),
            'labels': {STEM: '1'}, 'storageLocations': [REGION]}), None, 900)
        log('image built', img)
        imgs = gcp.compute('/global/images?filter=family%%3D%s' % IMAGE_FAMILY).get('items', [])
        for old in L.images_to_delete(imgs):     # keep only the newest image of the family
            gcp.compute('/global/images/%s' % old, 'DELETE'); log('image deleted', old)
    finally:
        try: gcp.wait_op(gcp.compute('/zones/%s/instances/%s' % (z, name), 'DELETE'), z)
        except Exception as e: log('builder delete', e)
        try: gcp.compute('/zones/%s/disks/%s' % (z, name), 'DELETE')
        except Exception as e: log('builder disk delete', e)


# ── state ───────────────────────────────────────────────────────────────────────────────────────────
def load_state():
    try: st = json.load(open(STATE_FILE))
    except Exception: st = {}
    for k, v in (('fallback', False), ('fallback_count', 0), ('spend', {}), ('alerted', {}), ('last', {}),
                 ('release', {}), ('day', {}), ('seen_vm', {}), ('boot_fallback', False)):
        st.setdefault(k, v)
    global BOOT_FALLBACK
    BOOT_FALLBACK = bool(st.get('boot_fallback', False))     # persisted by image_link: a restart keeps the longer grace
    return st


def save_state(st):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        json.dump(st, open(STATE_FILE + '.tmp', 'w')); os.replace(STATE_FILE + '.tmp', STATE_FILE)
    except OSError as e:
        log('state save failed', e)


def every(st, key, seconds, now):
    if now - st['last'].get(key, 0) >= seconds:
        st['last'][key] = now; return True
    return False


AQA_BACKFILL = os.path.join(os.path.dirname(STATE_FILE), 'aqa-backfill.json')
RUN_KEYS = ('id', 'name', 'event', 'conclusion', 'head_branch', 'head_sha', 'workflow_id', 'html_url')


def take_backfill(now):
    """Deploy runs queued by `nbci.py aqa <repo>:<run_id> ...` (spool file, so the loop owns state + results)."""
    try:
        evs = json.load(open(AQA_BACKFILL)); os.unlink(AQA_BACKFILL)
    except (OSError, ValueError):
        return []
    return [dict(e, seen=now, backfill=True) for e in evs if isinstance(e, dict) and e.get('repo') and e.get('run')]


def queue_backfill(gh, args):
    """CLI: spool successful deploy runs (older than the 2 h webhook window) for one AQA replay each."""
    evs = []
    for a in args:
        repo, rid = a.split(':', 1)
        wr = gh('repos/%s/%s/actions/runs/%s' % (ORG, repo, rid))
        evs.append({'repo': repo, 'run': {k: wr.get(k) for k in RUN_KEYS}})
        log('aqa backfill', repo, rid, wr.get('name'), wr.get('head_branch'), (wr.get('head_sha') or '')[:9], wr.get('conclusion'))
    try: evs = json.load(open(AQA_BACKFILL)) + evs
    except (OSError, ValueError): pass
    json.dump(evs, open(AQA_BACKFILL + '.tmp', 'w')); os.replace(AQA_BACKFILL + '.tmp', AQA_BACKFILL)
    return evs


def aqa_trigger(gh, gcp, st, now, today, failures, vm_room=True, ci_waiting=0):
    """Deploy -> AQA: ONE Spot VM per successful deploy run (dedupe repo+sha, daily cap), deleted by the
    controller once it powers off. Held (events kept) until ci/aqa.json says contract_ready."""
    cfg = L.load(os.path.join(CFG, 'aqa.json'))
    with LOCK:
        pending = st.pop('aqa_pending', []) + [dict(e, seen=e.get('seen', now)) for e in EVENTS['aqa']]   # persisted: survives a restart
        EVENTS['aqa'] = []
    pending += take_backfill(now)
    with LOCK:
        red, EVENTS['redruns'] = EVENTS['redruns'], []
    for ev in red:                                    # a red develop/main deploy: one Teams + Pulse alert per repo+branch per 6 h
        if A.red_deploy_env(ev['run'], cfg):
            r = ev['run']
            notify(st, 'Deploy RED: %s %s on %s @%s (%s). AQA does not run for a failed deploy.' % (
                ev['repo'], r.get('name'), r.get('head_branch'), (r.get('head_sha') or '')[:8], r.get('html_url')),
                   key='reddeploy:%s:%s' % (ev['repo'], r.get('head_branch')))
    if every(st, 'aqa-reconcile', P.get('poll.aqa_reconcile_s', POL), now):          # missed/lost webhooks: poll recent successful deploys
        pending += reconcile_deploys(gh, now)
    try: kit_sha = gh('repos/%s/%s/commits/%s' % (ORG, cfg['qa_repo'], cfg['qa_ref']))['sha']
    except Exception as e: kit_sha = ''; log('aqa kit sha lookup failed', str(e)[:100])
    pending = A.merge_pending(pending, [], st.get('aqa', {}).get('done', {}), kit_sha, st.get('aqa', {}).get('last', {}), cfg)
    later = []
    try:
        if not pending or not cfg.get('enabled'):
            later = pending                    # held, not dropped (re-queued env_unhealthy events included)
            return
        if not cfg.get('contract_ready') or not vm_room:
            later = pending
            log('aqa trigger held: %s (%d deploy event(s) waiting)' % ('VM-minutes cap' if not vm_room else 'contract_ready=false', len(pending)))
            return
        _aqa_events(gh, gcp, st, now, today, failures, cfg, pending, later, ci_waiting, kit_sha)
    finally:
        st['aqa_pending'] = [e for e in later if now - e.get('seen', now) < 86400][-200:]   # queued behind caps: kept a day, never silently lost


def reconcile_deploys(gh, now):
    out, since = [], now - P.get('poll.aqa_lookback_s', POL)
    try:
        for r in gh('orgs/%s/repos?sort=pushed&direction=desc&per_page=100' % ORG, cache=True):
            if r['archived'] or not r['pushed_at'] or ts(r['pushed_at']) < since - 3600:
                continue
            runs = gh('repos/%s/actions/runs?status=success&per_page=10' % r['full_name'], cache=True).get('workflow_runs', [])
            out += A.recent_deploy_events(runs, now)
    except (RuntimeError, KeyError) as e:
        log('aqa reconcile', str(e)[:120])
    return out


def aqa_instances(gcp):
    """{name: status} of every aqa-* VM in our zones (ours or the AQA agent's): the live count and the names a
    create must not reuse (one VM name per repo+sha; a second POST of the same name is a 409)."""
    out = {}
    for z in ZONES:
        for v in gcp.compute('/zones/%s/instances?filter=name%%3Daqa-*' % z).get('items', []):
            out[v['name']] = v['status']
    return out


def live_aqa(gcp):
    return sum(1 for s in aqa_instances(gcp).values() if s != 'TERMINATED')


def _aqa_events(gh, gcp, st, now, today, failures, cfg, pending, later, ci_waiting=0, kit_sha=''):
    ast = st.setdefault('aqa', {})
    live, existing = None, {}
    pending = A.order_pending(pending, ast, cfg)       # least-recently-run (repo, env) first: the daily cap spreads over repos
    tcap = P.get('aqa.per_target_daily_cap', POL)
    for ev in pending:
        if ev.get('not_before', 0) > now:                 # env_unhealthy re-queue backoff (10/20/40 min): held, not dropped
            later.append(ev); continue
        repo, run = ev['repo'], ev['run']
        env = A.deploy_env(run, cfg)
        key = A.dedupe_key(repo, run['head_sha'], A.kit_for(ev, ast.get('last', {}), kit_sha, env or ''), env or '')
        if not env:
            continue
        target = A.last_key(repo, env)
        ok, why = A.may_trigger(ast, key, today, A.cap_for(ev, P.get('aqa.daily_cap', POL)), A.dedupe_key(repo, run['head_sha'], A.kit_for(ev, ast.get('last', {}), kit_sha, env or '')),
                                target=target, target_cap=A.cap_for(ev, tcap))
        if not ok:
            log('aqa skip', key, why)
            if why == 'daily cap': alert_once(st, now, 'AQA daily cap reached (%s)' % P.get('aqa.daily_cap', POL))
            if why in ('daily cap', 'target cap') and ev.get('retries'): later.append(ev)      # an env_unhealthy re-queue is never lost to the cap
            continue
        try:
            why_gate = A.gate_blocks(gh('repos/%s/%s/commits/%s/check-runs?per_page=100' % (ORG, repo, run['head_sha']))['check_runs'])
        except (RuntimeError, KeyError) as e:
            why_gate = ''; log('aqa gate lookup failed', key, str(e)[:100])
        if why_gate:
            log('aqa skip', key, why_gate)
            if why_gate != 'gate pending': A.record(ast, key, today, now)      # a failed gate never gets AQA for this sha
            else: later.append(ev)                                               # gate still running: retry next pass (2 h max)
            continue
        shas, msgs = [run['head_sha']], []
        try:
            prev = [r for r in gh('repos/%s/%s/actions/workflows/%s/runs?branch=%s&status=success&per_page=5' % (
                ORG, repo, run['workflow_id'], run['head_branch']))['workflow_runs'] if r['head_sha'] != run['head_sha']]
            base = prev[0]['head_sha'] if prev else None
            if run['head_branch'].startswith(('feat/', 'fix/')):
                base = 'develop'        # a preview's deployed range = the branch's commits not yet on develop
            elif run['head_branch'] == 'develop':
                base = 'main'           # Dev range = everything not yet promoted: ONE result covers the whole unpromoted batch
            cm = gh('repos/%s/%s/compare/%s...%s' % (ORG, repo, base, run['head_sha']))['commits'] if base else \
                [gh('repos/%s/%s/commits/%s' % (ORG, repo, run['head_sha']))]
            cm = cm[-250:]               # compare returns at most 250 commits
            shas, msgs = [c['sha'] for c in cm], [c['commit']['message'] for c in cm]
        except RuntimeError as e:
            log('aqa range lookup failed', key, str(e)[:120])
        ids = A.pulse_ids(msgs)
        try:
            qa_sha = gh('repos/%s/%s/commits/%s' % (ORG, cfg['qa_repo'], cfg['qa_ref']))['sha']
            script = base64.b64decode(gh('repos/%s/%s/contents/%s?ref=%s' % (ORG, cfg['qa_repo'], cfg['startup_path'], qa_sha))['content']).decode()
            ensure_bundle(gh, gcp, st, cfg, qa_sha)
        except Exception as e:          # held, not dropped: retried every pass until the event is 2 h old
            log('aqa held: cannot read/bundle %s@%s' % (cfg.get('qa_repo'), cfg.get('qa_ref')), str(e)[:120]); later.append(ev); continue
        if live is None:
            try: existing = aqa_instances(gcp); live = sum(1 for s in existing.values() if s != 'TERMINATED')
            except Exception as e: existing, live = {}, 0; log('aqa live count', str(e)[:100])
        name = A.vm_name(env, run['head_sha'], ev.get('retries', 0) + 1)       # a re-queue never collides with the previous attempt's (possibly TERMINATED) VM
        if name in existing:            # already created (a restart lost the record, or the webhook + 10-min reconcile raced): never a 2nd VM
            log('aqa exists', name, key, existing[name]); A.record(ast, key, today, now, target); continue
        if live >= L.aqa_max_live(P.get('aqa.max_live', POL), ci_waiting):
            later.append(ev); continue                  # IP / vCPU caps: queue, retried next pass
        machine, workers = A.sizing(len(ids), ci_waiting)
        commits = json.dumps([{'message': m[:500], 'branch': run['head_branch'], 'prBody': ''} for m in msgs])
        items = A.metadata(env, run['head_sha'], cfg['bundle_template'].format(qa_sha=qa_sha), ids, commits,
                           cfg['evidence_template'].format(env=A.aqa_env(env), sha=run['head_sha'], repo=repo),
                           A.pass_stage(env, cfg), repo, workers, backfill=bool(ev.get('backfill')),
                           gh_token='' if DRY else A.gh_token_for(gh, repo, log))
        vm_cfg = dict(cfg, machine=machine, startup_script=script)
        if DRY:
            log('DRY aqa create', name, env, key); A.record(ast, key, today, now, target); continue
        made = False
        for z in ZONES:
            try:
                gcp.wait_op(gcp.compute('/zones/%s/instances' % z, 'POST', A.vm_body(vm_cfg, name, z, items, STEM)), z, 120)
                log('aqa created', name, env, key, 'tasks=%s' % ','.join(ids)); made = True; break
            except Exception as e:
                if L.created_despite_timeout(e, gcp.compute, z, name):
                    log('aqa created (after wait timeout)', name, env, key); made = True; break
                k = L.classify_gce_error(str(e))
                if k == 'exists':           # the name is taken: that VM is this run; never retry it in another zone
                    log('aqa exists', name, key, z); made = None; break
                failures.append((z, k)); log('aqa create failed', z, k, str(e)[:160])
                if k in ('billing', 'quota'): break
        if made is None:
            A.record(ast, key, today, now, target); existing[name] = 'EXISTS'; save_state(st); continue
        if made:
            live += 1; existing[name] = 'PROVISIONING'
            A.record(ast, key, today, now, target); save_state(st)      # persisted at once: a restart before the pass ends never re-creates it
            st.setdefault('aqa_runs', {})[name] = {'repo': repo, 'sha': run['head_sha'], 'env': env, 'created': now,
                                                   'evidence': cfg['evidence_template'].format(env=A.aqa_env(env), sha=run['head_sha'], repo=repo),
                                                   'tasks': ids, 'key': key, 'retries': ev.get('retries', 0), 'event': ev}
        else:
            later.append(ev)            # quota/billing/api: retried next pass (2 h window), never silently dropped
            notify(st, 'AQA VM create failed for %s@%s (%s)' % (repo, run['head_sha'][:8], ','.join(sorted({k for _, k in failures})) or 'api'),
                   key='aqacreate' + key)


def ensure_bundle(gh, gcp, st, cfg, qa_sha):
    """gs://.../aqa/<qa_sha>.tgz (what the AQA VM downloads) exists: built here from the GitHub tarball of
    neonbee-qa@qa_sha with aqa/bundle.sh's selection when absent. Once per qa sha; no deploy-side step needed."""
    if st.get('aqa_bundle') == qa_sha:
        return
    import tarfile, tempfile, urllib.request
    bucket, obj = A.gs_split(cfg['bundle_template'].format(qa_sha=qa_sha))
    if not gcp.storage_exists(bucket, obj):
        r = urllib.request.Request('https://api.github.com/repos/%s/%s/tarball/%s' % (ORG, cfg['qa_repo'], qa_sha),
                                   headers={'Authorization': 'Bearer ' + gh.token(), 'Accept': 'application/vnd.github+json'})
        n = 0
        with tempfile.TemporaryFile() as out:
            with urllib.request.urlopen(r, timeout=300) as f, tarfile.open(fileobj=f, mode='r|gz') as src, \
                    tarfile.open(fileobj=out, mode='w:gz') as dst:
                for m in src:
                    rel = A.bundle_path(m.name)
                    if not rel or not (m.isfile() or m.isdir()):
                        continue
                    m.name = rel
                    dst.addfile(m, src.extractfile(m) if m.isfile() else None); n += m.isfile()
            if not n:
                raise RuntimeError('empty bundle for %s' % qa_sha[:8])
            out.seek(0)
            if not DRY:
                gcp.storage_upload(bucket, obj, out.read())
        log('aqa bundle built', obj, '%d files' % n)
    st['aqa_bundle'] = qa_sha


def reap_aqa(gcp):
    """Every aqa-* VM, ours or the AQA agent's: deleted when TERMINATED (a stopped VM's disk bills) or older than
    AQA_MAX_S (a hung replay). Managed-instance-group members are left to their group. Returns the names reaped."""
    out = []
    for z in ZONES:
        for v in gcp.compute('/zones/%s/instances?filter=name%%3Daqa-*' % z).get('items', []):
            mig = any(i['key'] == 'created-by' for i in v.get('metadata', {}).get('items', []))
            why = L.aqa_reap_verdict({'status': v['status'], 'created': ts(v['creationTimestamp']), 'mig': mig}, time.time(), AQA_MAX_S)
            if not why:
                continue
            log('reap aqa VM', v['name'], why); out.append((v['name'], why))
            if not DRY:
                gcp.compute('/zones/%s/instances/%s' % (z, v['name']), 'DELETE')
    return out


def aqa_finished(gcp, st, name):
    """True when the AQA run we started as `name` has a result.json in its evidence folder (the VM exited by itself)."""
    r = st.get('aqa_runs', {}).get(name)
    if not r or r.get('done'):
        return bool(r)
    try:
        b, _, path = r['evidence'][5:].partition('/')
        gcp.storage_json(b, path + '/result.json')
        return True
    except Exception:
        return False


def autofix_dispatch(gh, gcp, r, res):
    """Red Dev replay -> repository_dispatch `aqa-autofix` on neonbee-devops (Pulse c37bea05). The workflow owns the
    kill switch (repo var AQA_AUTOFIX, default off), caps and tiers; this only hands it the failed cases. Never raises."""
    if DRY or not res or r.get('env') != 'dev':
        return
    try:
        b, _, path = r['evidence'][5:].partition('/')
        p = A.autofix_payload(r, res, A.summary_from_tgz(gcp.storage_bytes(b, path + '/evidence.tgz')))
        if p:
            gh('repos/%s/neonbee-devops/dispatches' % ORG, 'POST', {'event_type': 'aqa-autofix', 'client_payload': p})
            log('aqa autofix dispatched', r['repo'], r['sha'][:8], len(p['cases']), 'cases')
    except Exception as e:
        log('aqa autofix dispatch failed', str(e)[:160])


def aqa_results(gcp, st, now, gh=None):
    """After each AQA VM we started is gone: read <evidence>/result.json ({"exit": N}) written by aqa/vm-startup.sh;
    exit != 0, or no result 15 min after the VM is gone -> one alert. Checked every 2 min."""
    runs = st.setdefault('aqa_runs', {})
    if not runs:
        return
    alive = set()
    for z in ZONES:
        alive |= {v['name'] for v in gcp.compute('/zones/%s/instances?filter=name%%3Daqa-*' % z).get('items', [])}
    for name, r in list(runs.items()):
        if name in alive:
            continue
        r.setdefault('gone', now)
        b, _, path = r['evidence'][5:].partition('/')
        try:
            res = gcp.storage_json(b, path + '/result.json')
        except Exception as e:
            res = None if ' 404 ' in str(e) else {'_err': str(e)[:80]}
        if isinstance(res, dict) and res.get('at') and L.ts(res['at']) < r['created'] - 5:
            res = None                                       # result.json of the PREVIOUS attempt (same evidence path): this VM has not finished
        what = L.aqa_outcome(res, now - r['gone'])
        if what == 'wait':
            continue
        if what == 'env_unhealthy':
            what = aqa_requeue(st, r, now)                  # re-queued (None: no alert) or exhausted (alert text)
            if what is None:
                log('aqa result', name, 'env_unhealthy: re-queued'); del runs[name]; continue
        if what != 'pass':
            notify(st, 'AQA %s: %s@%s on %s (tasks %s). Evidence: %s/evidence.tgz' % (
                what, r['repo'], r['sha'][:8], r['env'], ','.join(r.get('tasks') or []) or '-', r['evidence']), key='aqares' + name)
            if gh is not None and what.startswith('failed'):
                autofix_dispatch(gh, gcp, r, res)
        A.record_last(st.setdefault('aqa', {}).setdefault('last', {}), r['repo'], r.get('env', ''), what)      # kit_for(): only a repo whose last replay was not green re-replays on a kit change
        log('aqa result', name, what)
        del runs[name]
    for name in [n for n, r in runs.items() if now - r['created'] > P.get('aqa.run_expiry_s', POL)]:
        del runs[name]


def aqa_requeue(st, r, now):
    """exit 5 (env_unhealthy): no cases ran, no bug, no autofix. Re-queue the deploy event with backoff 10/20/40 min;
    returns None when re-queued, or 'env_unhealthy after N re-queues' once the backoff is exhausted (the caller alerts once)."""
    plan = A.requeue_plan(r.get('retries', 0), now)
    if not plan or not r.get('event'):
        return 'env_unhealthy after %d re-queue(s)' % r.get('retries', 0)
    not_before, n = plan
    if r.get('key'):
        A.unrecord(st.setdefault('aqa', {}), r['key'], time.strftime('%Y-%m-%d', time.gmtime(r['created'])))
    st.setdefault('aqa_pending', []).append(A.requeue_event(r['event'], n, not_before))
    return None


def pulse_refs(gh, st, repo, sha, branch):
    """(Pulse task ids, PR number) of a failed job's commit: its open PR's commit trailers + branch + body, else the
    commit's own trailer. Cached per repo@sha for 6 h."""
    cache = st.setdefault('pulse_refs', {}); k = '%s@%s' % (repo, sha)
    hit = cache.get(k)
    if hit and time.time() - hit[2] < 6 * 3600:
        return hit[0], hit[1]
    ids, num = [], 0
    try:
        prs = [p for p in gh('repos/%s/%s/commits/%s/pulls' % (ORG, repo, sha)) if p.get('state') == 'open']
        if prs:
            num = prs[0]['number']
            msgs = [c['commit']['message'] for c in gh('repos/%s/%s/pulls/%s/commits?per_page=100' % (ORG, repo, num))]
            ids = nb_pulse.task_ids(msgs, prs[0]['head']['ref'], prs[0].get('body') or '')
        else:
            ids = nb_pulse.task_ids([gh('repos/%s/%s/commits/%s' % (ORG, repo, sha))['commit']['message']], branch)
    except (RuntimeError, KeyError, TypeError) as e:
        log('pulse refs', repo, sha[:8], str(e)[:120])
    cache[k] = (ids, num, time.time())
    for old in [x for x, v in cache.items() if time.time() - v[2] > 6 * 3600]:
        del cache[old]
    return ids, num


def scrub_jit(gcp, vm):
    """Remove the one-time JIT runner config from a VM's metadata once its runner is registered (no credential
    stays readable in instance metadata)."""
    if DRY:
        return
    i = gcp.compute('/zones/%s/instances/%s' % (vm['zone'], vm['name']))
    md = i.get('metadata', {})
    items = [x for x in md.get('items', []) if x['key'] != 'jit']
    gcp.compute('/zones/%s/instances/%s/setMetadata' % (vm['zone'], vm['name']), 'POST',
                {'fingerprint': md.get('fingerprint'), 'items': items})


def serial_samples(gcp, vm, vs):
    """New nbci-mem samples from the VM's serial console since the last read (offset kept in vs); [] on any failure."""
    try:
        d = gcp.compute('/zones/%s/instances/%s/serialPort?port=1&start=%d' % (vm['zone'], vm['name'], vs.get('serial_next', 0)))
    except Exception as e:
        log('serial', vm['name'], str(e)[:100]); return []
    vs['serial_next'] = int(d.get('next') or vs.get('serial_next', 0))
    return L.parse_mem_lines(d.get('contents', ''))


def emit_vm(st, name, byname, prices, now, lost=False, jobs=None):
    """kind=vm record for a VM that is gone (deleted by us, or lost to GCE); the bookkeeping entry is consumed."""
    vs = st.setdefault('vmstat', {}).pop(name, None)
    if not vs:
        return
    # one record per VM: a deleted VM stays listed (STOPPING) for ~1 min and the idempotent delete re-fires each pass;
    # re-emitting then counted one VM 2-3 times in the metrics (2026-11-27 13:47-13:49)
    em = st.setdefault('vm_emitted', {})
    for k in [k for k, t in em.items() if now - t > 3600]:
        del em[k]
    if name in em:
        return
    em[name] = now
    if jobs is not None: vs['jobs'] = max(vs.get('jobs', 0), jobs)
    METRICS.add(L.vm_metric(vs, name, byname.get(vs.get('cls'), byname[DEFAULT_CLS]), prices, now, lost), now)


def notify(st, text, key=None, window_s=6 * 3600):
    """One alert per incident: logged, sent to Teams when a webhook is configured, and queued (retried, never
    blocking) as ONE comment on the Pulse task ALERT_TASK. key (default: the text with numbers/ids blanked)
    dedupes repeats inside window_s."""
    now = time.time(); k = 'n:' + (key or L.alert_key(text))
    if now - st['alerted'].get(k, 0) < window_s:
        return False
    st['alerted'][k] = now
    if SCALER:
        text = '[%s] %s' % (ORG, text)
    teams(text, DRY)
    if ALERT_TASK:
        st.setdefault('pulse', {}).setdefault('q', []).append(
            {'op': 'comment', 'task': ALERT_TASK, 'text': '[nbci] %s (%s)' % (text, time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))),
             'tries': 0, 'next_at': 0, 'born': now})
    return True


def alert_once(st, now, text):
    notify(st, text, key='aqa-' + time.strftime('%Y-%m-%d', time.gmtime(now)) + text[:20], window_s=86400)


# ── one reconcile pass ──────────────────────────────────────────────────────────────────────────────
def tick(gh, gcp, st, mode='scale'):
    now = time.time(); today = time.strftime('%Y-%m-%d', time.gmtime(now))
    cfg = L.load(LABELS_FILE or os.path.join(CFG, 'runner-labels.json')); manifest = L.load(os.path.join(CFG, 'release-manifest.json'))
    ub = L.untrusted_violations(cfg['classes'], P.get('gate.untrusted_label', POL), cfg.get('fallback', {}).get('labels', []))
    if ub:      # fail closed: an untrusted lane that is not single-use is never served
        notify(st, 'untrusted lane %s breaks isolation (packed / service account / shared label): not served' % ','.join(ub), key='untrusted', window_s=3600)
    cfg = dict(cfg, classes=[c for c in cfg['classes'] if c['name'] not in ub])
    classes = cfg['classes']; byname = {c['name']: c for c in classes + L.size_variants(classes)}; prices = cfg['prices_usd']
    alert = lambda t: notify(st, t)  # noqa: E731
    ci_mode = org_var(gh, 'NB_CI_MODE') or 'legacy'        # org default; repo variables override it
    rs = runners(gh); rby = {r['name']: r for r in rs}
    webhook_live = now - EVENTS['last_event'] < 900 and not EVENTS.get('need_full_poll', True)
    if every(st, 'reconcile', RECONCILE_S if webhook_live else P.get('poll.reconcile_no_webhook_s', POL), now) or mode != 'scale' or EVENTS.get('need_full_poll', True):
        EVENTS['need_full_poll'] = False   # first pass after a start: poll every queued job (webhook events sent while down are lost)
        with LOCK: recent = dict(EVENTS.get('recent', {}))
        if mode == 'scale':
            start_full_poll(gh, recent)     # background: the 30 s loop (slot refill, scale-up) never waits ~2.5 min on it
        else:
            full_poll(gh, recent)           # one-shot modes (status/drain/once) need the table now
        with LOCK:
            EVENTS['recent'] = {n: t for n, t in EVENTS.get('recent', {}).items() if now - t < 7200}
    with LOCK: st['recent'] = dict(EVENTS.get('recent', {}))         # survives a restart (the first full poll needs it)
    with LOCK:
        jobs = list(EVENTS['jobs'].values()); done = set(EVENTS['done_runners'])
        waits, EVENTS['waits'] = EVENTS['waits'], []
        pushes, EVENTS['pushes'] = EVENTS['pushes'], []
        prs, EVENTS['prs'] = EVENTS['prs'], []
        dirty, EVENTS['dirty_repos'] = set(EVENTS['dirty_repos']), set()
        failed, EVENTS['failed'] = EVENTS['failed'], []
        passed, EVENTS['passed'] = EVENTS.get('passed', []), []
        jobdone, EVENTS['jobdone'] = EVENTS.get('jobdone', []), []
    day = st['day'].setdefault(today, {'usd': 0.0, 'vcpu_h': {}, 'jobs': 0, 'waits': [], 'create_fail': 0, 'fallback': 0, 'bypass': 0})
    day.setdefault('vm_min', 0.0)
    day['waits'] = (day['waits'] + waits)[-5000:]
    for jd in jobdone:
        if jd['runner'].startswith(STEM + '-') and not jd['runner'].startswith('nbci-ctl-'):
            c_ = L.class_for(jd['labels'], classes)
            METRICS.add(L.job_metric(jd, c_ and c_['name'], now), now)
    failures, started = [], False
    try:
        vms = our_vms(gcp); gce_ok = True
    except Exception as e:
        vms, gce_ok = [], False; failures.append(('-', L.classify_gce_error(str(e)))); log('gce list failed', str(e)[:200])
    # spend ledger: real price x time each VM ran since the last pass
    dt_h = min(now - st['last'].get('ledger', now), 600) / 3600.0; st['last']['ledger'] = now
    d_min, d_usd = L.vm_minutes(vms, dt_h * 3600), 0.0
    for v in vms:
        if v['status'] in ('RUNNING', 'STAGING', 'PROVISIONING'):
            c = byname.get(v['cls'], byname[DEFAULT_CLS])
            d_usd += L.hourly_usd(dict(c, vcpu=v['vcpu']), prices) * dt_h
            day['vcpu_h'][v['cls']] = day['vcpu_h'].get(v['cls'], 0) + v['vcpu'] * dt_h
    day['vm_min'] += d_min; day['usd'] += d_usd
    # ONE budget: the gates read the shared ledger total of every controller process, not this process's own day
    try: tot_usd, tot_min = LEDGER.add(today, d_usd, d_min)
    except OSError as e: log('ledger unusable, own totals', e); tot_usd, tot_min = day['usd'], day['vm_min']
    vm_room = L.minutes_gate(tot_min, DAILY_VM_MIN)
    if not vm_room:
        notify(st, 'daily VM-minutes cap reached: %.0f of %.0f min today; no gate or AQA VM starts (deploy VMs are exempt) until 00:00 UTC. '
               'Raise budget.daily_vm_min in ci/policy.json (PR) to lift it.' % (tot_min, DAILY_VM_MIN), key='vmcap' + today, window_s=86400)
    if L.minutes_warn80(tot_min, DAILY_VM_MIN):
        notify(st, 'daily VM-minutes at 80%%: %.0f of %.0f min used today' % (tot_min, DAILY_VM_MIN), key='vm80' + today, window_s=86400)
    spend = L.spend_state(tot_usd, CAP_USD)
    levels = ('ok', 'warn50', 'warn80', 'capped')
    for lvl in levels[1:]:
        key = today + lvl
        if levels.index(spend) >= levels.index(lvl) and key not in st['alerted']:
            st['alerted'][key] = now
            alert('CI spend today $%.2f of $%.2f cap (%s)%s' % (tot_usd, CAP_USD, lvl,
                  ': only deploy VMs start until 00:00 UTC' if lvl == 'capped' else ''))
    # VMs lost to GCE (Spot preemption: TERMINATED or gone without our delete) -> their failed jobs are re-run once
    if gce_ok and mode == 'scale':
        known, ours = st.setdefault('known_vms', {}), st.setdefault('deleted', {})
        cur = {v['name'] for v in vms}
        lost = st.setdefault('lost', {})
        for n in L.lost_vms(known, cur, ours, {v['name'] for v in vms if v['status'] in L.DEAD},
                            lambda n: aqa_finished(gcp, st, n)):
            lost[n] = now; log('VM lost (preempted?)', n); emit_vm(st, n, byname, prices, now, lost=True)
        st['known_vms'] = {v['name']: v['created'] for v in vms if v['status'] in L.LIVE and not v['builder']}
        for d in (ours, lost):
            for k in [k for k, t in d.items() if now - t > 3600]:
                del d[k]
    # deletions (job done / no job in 5 min / stopped; packed: idle 3 min / lifetime) -- idempotent
    live = []
    busy_at = st.setdefault('busy_at', {}); issued = st.setdefault('issued', {})
    warm = cfg.get('warm') or {}
    warm_on = L.warm_on(now, warm, L.read_flag(WARM_FILE))
    keep = L.warm_keep(vms, warm) if warm_on else set()
    for k in [k for k, t in issued.items() if now - t > MAX_VM_S + 3600]:
        del issued[k]
    for v in vms:
        if v['builder']:
            if mode == 'scale' and gce_ok and now - v['created'] > L.BUILDER_MAX_RUN_S + L.BACKSTOP_S and not DRY:      # builder backstop (normal build < 40 min)
                log('delete', v['name'], 'builder ' + L.LIFETIME); _safe(gcp.compute, '/zones/%s/instances/%s' % (v['zone'], v['name']), 'DELETE')
            continue
        c_v = byname.get(v['cls'], byname[DEFAULT_CLS])
        vs = st.setdefault('vmstat', {}).setdefault(v['name'], {'created': v['created'], 'slots': v.get('slots', 1), 'vcpu': v['vcpu'],
                                                                'cls': v['cls'], 'busy_s': 0, 'idle_s': 0, 'jobs': 0})
        if v.get('slots', 1) > 1:            # packed VM: reused while jobs flow, deleted after IDLE_S idle
            c_v = dict(c_v, slots=v['slots'])
            r = L.vm_runners(v, rby)
            fin = [n for n in v['slot_names'].values() if n in done]
            if any(x.get('busy') for x in r) or fin:
                busy_at[v['name']] = now
            if mode == 'scale': L.acc_busy(vs, any(x.get('busy') for x in r), dt_h * 3600)
            vs['jobs'] += len(fin)
            day['jobs'] += len(fin)
            with LOCK:
                for n in fin: EVENTS['done_runners'].discard(n)
            done -= set(fin)
            why = L.pool_verdict(v, c_v, r, busy_at.get(v['name']), now, IDLE_S, L.NO_JOB_STARTUP_S, MAX_VM_S) \
                if mode != 'drain' else 'drain'
            why = L.warm_exempt(why, v['name'], keep)
            rdesc = '%d/%d busy' % (sum(1 for x in r if x.get('busy')), v['slots']) + (' warm' if v['name'] in keep else '')
        else:
            r = rby.get(v['name'])
            why = L.vm_verdict(v, r, v['name'] in done, now, L.NO_JOB_STARTUP_S if RUNNER_BOOT == 'startup' or BOOT_FALLBACK else L.NO_JOB_S,
                               MAX_RUN_S + 900, AQA_MAX_S) if mode != 'drain' else 'drain'
            rdesc = r and ('busy' if r['busy'] else r['status'])
            if mode == 'scale': L.acc_busy(vs, bool(r and r.get('busy')), dt_h * 3600)
        if mode == 'status':
            print('vm   %-34s %-10s %-6s runner=%s delete=%s' % (v['name'], v['status'], v['cls'], rdesc, why))
            live.append(v); continue
        if why and gce_ok and v['status'] == 'RUNNING' and not DRY:       # last memory peaks, once, before the VM is gone
            vs['peaks'] = L.fold_peaks(vs.get('peaks'), serial_samples(gcp, v, vs))
        if why and gce_ok and delete_vm(gh, gcp, v, r, why):
            if v['name'] not in st.get('lost', {}): emit_vm(st, v['name'], byname, prices, now, jobs=1 if why == 'job completed' else None)
            st.setdefault('deleted', {})[v['name']] = now
            with LOCK: EVENTS['done_runners'].discard(v['name'])
            busy_at.pop(v['name'], None)
            if why == 'job completed': day['jobs'] += 1
            continue
        if v.get('slots', 1) > 1:
            if gce_ok and mode == 'scale' and v['status'] == 'RUNNING':
                if v['name'] not in keep and L.idle_overdue(v, busy_at.get(v['name']), now, IDLE_S):
                    notify(st, 'VM %s idle > %d s and not deleted (still RUNNING)' % (v['name'], IDLE_S + L.IDLE_ALERT_EXTRA_S), key='idlevm' + v['name'], window_s=3600)
                if not DRY and now - vs.get('mem_at', 0) >= MEM_SAMPLE_S:
                    vs['mem_at'] = now
                    smp = serial_samples(gcp, v, vs); vs['peaks'] = L.fold_peaks(vs.get('peaks'), smp)
                    why_mem = L.mem_pressure(smp)
                    if why_mem:
                        notify(st, 'memory pressure on %s: %s' % (v['name'], why_mem), key='mem' + v['name'], window_s=3600)
                refill, scrub = L.slot_actions(v, c_v, rby, done, issued, now, MAX_VM_S, JOB_MAX_S)
                if refill or scrub:
                    try: refill_slots(gh, gcp, v, c_v, refill, scrub, rby, issued)
                    except Exception as e: log('slots', v['name'], str(e)[:160])
            live.append(v); continue
        # JIT config leaves metadata only once the runner is ONLINE: a JIT runner is listed (offline) the moment its
        # config is generated, and a startup-mode VM reads the config ~10 min later, after provisioning. Scrubbing on
        # "listed" powered every startup-mode VM off before it could register (2026-11-27).
        if v.get('jit') and r and (r.get('status') == 'online' or r.get('busy')) and gce_ok and mode == 'scale':
            try: scrub_jit(gcp, v); log('jit scrubbed', v['name'])
            except Exception as e: log('jit scrub', v['name'], str(e)[:120])
        live.append(v)
    if mode == 'drain':
        return
    # demand -> VMs (one per job), priority + quota + spend cap
    single = [v for v in live if v.get('slots', 1) <= 1]
    pending = L.pending_by_class(single, rby, now, L.NO_JOB_STARTUP_S if RUNNER_BOOT == 'startup' or BOOT_FALLBACK else L.NO_JOB_S)
    for v in live:
        if v.get('slots', 1) > 1:
            c_v = dict(byname.get(v['cls'], byname[DEFAULT_CLS]), slots=v['slots'])
            pending[v['cls']] = pending.get(v['cls'], 0) + L.free_slots(v, c_v, rby, now, MAX_VM_S, JOB_MAX_S)
    waiting = [j for j in jobs if now - j['created'] >= 3]
    # GCP is overflow only: a VM is bought for a job only after routing.overflow_wait_s with no idle contabo-ci-*
    # runner left for its labels. The Moonhive org scaler has no external runners and keeps buying at once.
    buy = waiting if SCALER else L.overflow_jobs(waiting, rs, now)
    live_by = {}
    for v in live:
        if v['status'] in L.LIVE: live_by[v['cls']] = live_by.get(v['cls'], 0) + 1
    want = L.plan_packed(buy, pending, classes, now, live_by_class=live_by)
    served = st.setdefault('served', {})
    for k in [k for k, t in served.items() if now - t > 2 * L.SERVE_WINDOW_S]:
        del served[k]
    live_cls = {L.base_class(v['cls'], byname) for v in live if v['status'] in L.LIVE}     # a legacy-s VM serves legacy jobs
    stuck = L.stuck_jobs(buy, served, live_cls, classes, now, STUCK_JOB_S)
    if stuck:
        for jid in stuck: served.pop(str(jid), None)
        EVENTS['need_full_poll'] = True      # re-poll the queue next pass; the cleared marks let it re-buy a VM
        log('stuck jobs: served mark cleared, VM re-bought next pass', stuck)
    want, serve_for = L.serve_plan(want, buy, served, now, classes)     # per create: only its own class's jobs
    if warm_on and warm.get('class') in byname:        # warm floor: bought without a queued job, so after cap_creates
        nw = L.warm_want(live, warm, now, MAX_VM_S, JOB_MAX_S + L.NO_JOB_STARTUP_S) - sum(1 for c in want if c['name'] == warm['class'])
        if nw > 0:
            log('warm floor: buying %d %s VM(s)' % (nw, warm['class']))
            want = [byname[warm['class']]] * nw + want
            serve_for = [[] for _ in range(nw)] + serve_for
    room = 0
    if mode == 'status':
        for j in waiting:
            c = L.class_for(j['labels'], classes)
            print('job  %-24s %-36s %4ds class=%s' % (j['repo'], j['name'][:36], now - j['created'], c and c['name']))
        print('mode=%s want=%s spend=$%.3f (%s) fallback=%s rate_left=%s' % (
            ci_mode, [c['name'] for c in want], day['usd'], spend, st['fallback'], gh.remaining))
        return
    # VMs only ever serve auto-lane labels (nb-auto / nb-ci): legacy repos' jobs match no class.
    insts = None
    if want and gce_ok:
        try:
            insts = all_instances(gcp)
            cap = L.capacity(quota(gcp), aqa_usage(insts), cfg['quota'].get('reserve_aqa'))
            image = image_link(gcp, st) if any(not L.packed(c) for c in want) else L.STOCK_IMAGE
        except Exception as e:
            cap, image = {'vcpu': 0, 'ips': 0, 'instances': 0, 'ssd_gb': 0}, None; failures.append(('-', L.classify_gce_error(str(e))))
        room = cap['vcpu']
        reserve = cfg['quota']['reserve_deploy_vcpu']
        held = 0          # vCPU of gate VMs refused for room this pass: the legacy lane leaves it free (L.may_start)
        for i, c in enumerate(want):
            if image and L.minutes_room(c, vm_room) and L.fits(c, cap) and L.may_start(c, spend, cap['vcpu'], reserve, held):
                if create_vm(gh, gcp, c, failures, image, issued):
                    started = True; cap = L.take(c, cap); room = cap['vcpu']
                    for jid in serve_for[i]: served[str(jid)] = now
                else:
                    day['create_fail'] += 1
                    kinds = ','.join(sorted({k for _, k in failures})) or 'api'
                    notify(st, 'VM create failed: class %s (%s) in every zone tried; its jobs wait for the next pass or the fallback runner'
                           % (c['name'], kinds), key='create' + c['name'] + kinds)
            else:
                held += L.gate_hold(c, spend, bool(image) and L.minutes_room(c, vm_room))
                if spend != 'capped' and not L.fits(c, cap) and not any(v['status'] == 'RUNNING' for v in live):
                    failures.append(('-', 'quota'))      # nothing of ours running, yet no room: someone else holds it
    if gce_ok and not SCALER and every(st, 'aqa-reap', 120, now):
        try:
            for name, why in reap_aqa(gcp):
                if 'older' in why: notify(st, 'AQA VM %s reaped: %s (replay hung or never self-deleted)' % (name, why), key='reap' + name)
        except Exception as e: log('aqa reap', str(e)[:160])
        try: aqa_results(gcp, st, now, gh)
        except Exception as e: log('aqa results', str(e)[:160])
    ci_waiting = sum(1 for j in waiting if now - j['created'] >= 60 and (L.class_for(j['labels'], classes) or {}).get('host') != 'controller'
                     and L.class_for(j['labels'], classes))
    if not SCALER:
        try: aqa_trigger(gh, gcp, st, now, today, failures, vm_room, ci_waiting)
        except Exception as e: log('aqa trigger error', str(e)[:200])
    # AutoQA share of the one quota
    if every(st, 'autoqa', 120, now) and gce_ok and not SCALER:
        try:
            ci_need = sum(c['vcpu'] for c in want)
            org_var(gh, 'NB_AUTOQA_VCPU_ALLOWANCE', str(L.autoqa_allowance(free_vcpu(gcp), cfg['quota']['reserve_deploy_vcpu'], ci_need)))
        except Exception as e: log('autoqa allowance', e)
    # orphan disks, stale runners
    if gce_ok and every(st, 'disks', 120, now):
        try:
            for dn, gb in sweep_disks(gcp):
                notify(st, 'orphan disk %s (%s GB) unattached > 10 min, %s' % (dn, gb, 'would delete (DRY)' if DRY else 'deleted'), key='orphandisk' + dn)
        except Exception as e: log('disk sweep', e)
    # sweeper: nbci-* / aqa-* VMs no pool logic owns, and offline registrations whose VM is gone
    all_names = None
    if gce_ok and not SCALER and every(st, 'sweep', 120, now):
        try:
            insts = insts if insts is not None else all_instances(gcp)
            all_names = {v['name'] for v in insts}
            mine = {v['name'] for v in vms}
            for v in insts:
                if v['name'] in mine or (v['name'].startswith('aqa-') and v['name'] not in rby and not any(
                        L.vm_of(r['name'], {v['name']}) for r in rs)):
                    continue             # ours: pool/one-job verdicts above; runner-less aqa-*: reap_aqa
                vr = [r for r in rs if L.vm_of(r['name'], {v['name']})]
                why = L.sweep_verdict(v, vr, now, IDLE_S, L.NO_JOB_STARTUP_S, AQA_MAX_S)
                if why:
                    log('sweep', v['name'], why)
                    notify(st, 'orphan VM %s: %s (%s)' % (v['name'], why, 'would delete (DRY)' if DRY else 'deleted'), key='orphanvm' + v['name'])
                    if not DRY:
                        if L.deregister_runners(gh, ORG, vr, log):
                            _safe(gcp.compute, '/zones/%s/instances/%s' % (v['zone'], v['name']), 'DELETE')
        except Exception as e: log('sweep', str(e)[:160])
    names = all_names if all_names is not None else {v['name'] for v in vms}
    for r in rs:
        # aqa-* registrations only on a sweep pass (the full instance list); nbci-* every pass (our VMs suffice)
        stale = L.stale_runner(r, names) and (all_names is not None or not r['name'].startswith('aqa-')) and not SCALER
        if not HANDS_OFF and not stale:
            stale = L.legacy_stale(r, names, STALE)
        if stale:
            log('deregister offline runner', r['name'])
            if not DRY:
                try: gh('orgs/%s/actions/runners/%s' % (ORG, r['id']), 'DELETE')
                except RuntimeError: pass
    # fallback runner: none configured (fallback.runner null) -> state + alert only, no labels moved
    failing = L.gcp_failing(failures)
    oldest = max([now - j['created'] for j in waiting] or [0])
    new = L.fallback_next(st['fallback'], oldest if failing else 0, failing, started)
    fb = cfg['fallback']
    if new != st['fallback']:
        st['fallback'] = new
        if new: day['fallback'] += 1
        alert(('GCP cannot start VMs (%s): jobs wait (fallback runner: %s)' % (failing, fb.get('runner') or 'none'))
              if new else 'GCP started a VM again (fallback runner: %s)' % (fb.get('runner') or 'none'))
    if fb.get('runner') and fb['runner'] in rby and not L.external_runner(fb['runner']):
        set_fallback(gh, rby[fb['runner']], st['fallback'], fb['labels'])
    # alerts: long queue, bypass
    for j in L.late_deploy_runner_jobs(jobs, now):     # no class serves nb-deploy-v2: a dead deploy runner fails silently
        notify(st, 'deploy runner queue: %s / %s (job %s) has waited %d min for nb-deploy-v2 - is ctl-deploy-1 on the controller VM down or OOM-killed? (labels %s)' % (
            j['repo'], j['name'], j['id'], (now - j['created']) // 60, j['labels']), key='deploy-runner:%s' % j['id'], window_s=3 * 86400)
    late = []
    for j in jobs:
        c = L.class_for(j['labels'], classes)
        if not c or c.get('host') == 'controller' and repo_mode(gh, st, j['repo'], ci_mode, now) != 'auto':
            continue            # jobs no nb-ci class serves are not ours to alert on
        if now - j['created'] > 900:
            late.append(j)
    if late:                    # ONE incident for a backlog, not one comment per job (re-alerts at most hourly)
        o = max(late, key=lambda j: now - j['created'])
        notify(st, '%d job(s) queued > 15 min; oldest %d min: %s / %s (labels %s). VMs live %d, wanted %d, free vCPU %d%s' % (
            len(late), (now - o['created']) // 60, o['repo'], o['name'], o['labels'], len(live), len(want), room,
            ', spend capped' if spend == 'capped' else (', VM-minutes cap' if not vm_room else '')), key='queue', window_s=3600)
    if not SCALER:          # Phase 5: pilot repos' develop/main pushes -> repository_dispatch nb-deploy (pilot list = canary)
        try:
            D.handle_pushes(gh, pushes, P.POLICY, st.setdefault('deploy_seen', {}), now, DRY, log, st.setdefault('deploy_last', {}))
        except Exception as e:      # central deploy must never stall the controller cycle
            log('central deploy hook failed', e)
        _safe(push_catchup, gh, st, now)
        try:                        # Phase 6: pilot repos' PR events -> repository_dispatch nb-gate (pilot list = canary)
            GT.handle_prs(gh, prs, P.POLICY, st.setdefault('gate_seen', {}), now, DRY, log, st.setdefault('gate_pending', {}))
            GT.sweep(gh, st['gate_pending'], P.POLICY, now, DRY, log, alert)
        except Exception as e:      # the central gate must never stall the controller cycle
            log('central gate hook failed', e)
    train = set(x.strip() for x in E('TRAIN_REPOS', '').split(',') if x.strip())
    for p in pushes:
        if not train or (train != {'*'} and p['_repo'] not in train):
            continue        # no merge train for this repo: a direct push is the normal path, not a bypass
        why = L.bypass(p, set(st['release'].get('train_shas', [])), BOT_LOGINS, ALLOWED_PUSHERS)
        if why:
            day['bypass'] += 1; alert('BYPASS %s: %s (no prevention on the Free plan)' % (p['_repo'], why))
    st['alerted'] = {k: v for k, v in st['alerted'].items() if now - v < 3 * 86400}
    log('mode=%s jobs=%d vms=%d want=%d room=%d spend=$%.3f %s fallback=%s%s' % (
        ci_mode, len(jobs), len(live), len(want), room, day['usd'], spend, st['fallback'], ' gcp=' + failing if failing else ''))
    # Pulse queue (failures, fixes, released): drained a few per pass, retried, never blocks CI
    pq = nb_pulse.PulseQueue(st.setdefault('pulse', {}), nb_pulse.MCP(PULSE_URL, st.get('_pulse_token', '')), log,
                             DRY or not (PULSE_URL and st.get('_pulse_token')))
    pq.ingest_spool()

    def released(tid, note):
        pq._put('status', task=tid, status=E('PULSE_RELEASED_STATUS', 'released')); pq._put('comment', task=tid, text=note)
    rel_state = st['release']
    # Spot preemption: a VM taken back by GCE kills every job on it (4 on a packed VM); re-run them once, any repo mode
    if failed:
        pre = set(st.get('lost', {}))
        for f in failed:
            if L.preempt_retry(f, pre, rel_state.setdefault('retried', {})):
                log('preemption retry', f['repo'], f['name'], f['run'], L.vm_name_of(f['runner']))
                rel_state['retried'][str(f['run'])] = now
                if not DRY:
                    _safe(rerun_failed, gh, st, f['repo'], f['run'], 'preemption')
    # flaky-infra retry for any failed job on an nb-ci runner (push runs too), once per run
    for f in ([] if SCALER else failed):
        try:
            if str(f['run']) in rel_state.get('retried', {}) and now - rel_state['retried'][str(f['run'])] < 60:
                continue        # just re-run for a preemption
            if repo_mode(gh, st, f['repo'], ci_mode, now) != 'auto':
                continue
            text = job_log(gh, ORG, f['repo'], f['job'])
            kind = L.classify_log(text, f['conclusion'], runner_gone=f['conclusion'] == 'cancelled' and f['runner'] not in rby)
            if str(f['run']) not in rel_state.setdefault('retried', {}) and L.should_retry(kind, f['attempt']):
                log('infra retry', f['repo'], f['name'], f['run'])
                rel_state['retried'][str(f['run'])] = now
                if not DRY:
                    rerun_failed(gh, st, f['repo'], f['run'], 'infra')
                continue
            # a real (or repeated) failure -> Pulse: comment + 'fixing' + one bug per task+check, on every task of the PR/commit
            if f['name'] in PULSE_SKIP_CHECKS or f['conclusion'] != 'failure':
                continue
            ids, pr = pulse_refs(gh, st, f['repo'], f.get('sha', ''), f.get('branch', ''))
            log('pulse failure', f['repo'], f['name'], 'tasks=%s' % ','.join(ids) or '-')
            for tid in ids:
                pq.report_failure(tid, f['name'], f['repo'], pr, f.get('url', ''), L.log_excerpt(text), 'Medium')
        except Exception as e:
            log('retry/pulse check', f['repo'], str(e)[:120])
    for p in ([] if SCALER else passed):          # the same check green again -> bug closed + task 'reverify'
        for key, bug in list(pq.st['bugs'].items()):
            tid, chk = key.split('|', 1)
            if chk == p['name'] and bug.get('open') and bug.get('repo', p['repo']) == p['repo']:
                pq.report_fixed(tid, chk, p['repo'], 0, p.get('url', ''))
    # merge train: auto repos of TRAIN_REPOS only, on events + a sweep every 10 min within the rate budget
    if E('TRAIN_REPOS') and not SCALER:
        names = [r['name'] for r in gh('orgs/%s/repos?per_page=100' % ORG, cache=True) if not r['archived']] \
            if E('TRAIN_REPOS') == '*' else [x.strip() for x in E('TRAIN_REPOS').split(',') if x.strip()]
        auto = [r for r in names if repo_mode(gh, st, r, ci_mode, now) == 'auto']
        rel = nb_release.Release(gh, ORG, manifest, log, alert, rel_state, pq, DRY, auto)
        if every(st, 'train', 600, now) and not gh.low():
            rel.tick(released)
        else:
            for repo in dirty & set(auto):
                rel.tick(released, only=repo)
    try: pq.drain()
    except Exception as e: log('pulse drain', e)
    # weekly image rebuild (background thread; the loop keeps serving)
    if not SCALER and RUNNER_BOOT != 'startup' and every(st, 'image_check', 3600, now):
        try:
            age_d = (now - ts(gcp.compute('/global/images/family/' + IMAGE_FAMILY)['creationTimestamp'])) / 86400
        except Exception:
            age_d = 999
        if L.image_build_due(age_d, IMAGE_MAX_AGE_D, st['last'].get('image_build'), now):
            st['last']['image_build'] = now      # one attempt per 20 h: a failing build alerts, it is not retried hourly
            threading.Thread(target=lambda: _safe(build_image, gcp, lambda t: notify(st, t, key='image')), daemon=True).start()
    # metrics: queue per pass, pass duration; flush at most every 5 min in a thread (never blocks the pass)
    METRICS.add(L.queue_metric(waiting, classes, now, len(live), sum(pending.values())), now)
    METRICS.add({'kind': 'pass', 'dur_s': round(time.time() - now, 1)}, now)
    if METRICS.due(now) and not any(t.name == 'metrics-flush' for t in threading.enumerate()):
        threading.Thread(target=METRICS.flush, args=(now,), name='metrics-flush', daemon=True).start()
    live_names = {v['name'] for v in vms}
    for k in [k for k, x in st.get('vmstat', {}).items() if k not in live_names and now - x.get('created', now) > 6 * 3600]:
        del st['vmstat'][k]
    # heartbeat + daily report
    try:
        os.makedirs(os.path.dirname(HEARTBEAT_FILE), exist_ok=True); open(HEARTBEAT_FILE, 'w').write(str(int(now)))
    except OSError: pass
    if every(st, 'hb_var', 300, now):
        try: org_var(gh, 'NB_AUTOSCALER_HEARTBEAT', str(int(now)))
        except RuntimeError: pass
    if every(st, 'hb_teams', 6 * 3600, now):
        log('heartbeat: mode=%s, %d VMs, %d jobs queued, today $%.2f, %.0f VM-min' % (ci_mode, len(live), len(jobs), day['usd'], day['vm_min']))
    if time.gmtime(now).tm_hour == REPORT_HOUR and every(st, 'report', 20 * 3600, now) and not gh.low():
        report(st, alert, today)
    if SCALER:
        pass
    elif every(st, 'redeliver', 1800, now) or EVENTS.pop('redeliver_now', False):     # lost triggers: failed deliveries re-sent every 30 min
        _safe(redeliver, gh, st)
    if not SCALER and every(st, 'dns', 60 if st.get('hook_host') != 'fixed' else 3600, now):
        _safe(set_hook, gh, st)
    st['day'] = {k: v for k, v in st['day'].items() if k >= time.strftime('%Y-%m-%d', time.gmtime(now - 35 * 86400))}


def report(st, alert, today):
    days = sorted(k for k in st['day'] if k < today)
    if not days:
        return
    d = st['day'][days[-1]]
    vh = ', '.join('%s %.1f' % kv for kv in sorted(d['vcpu_h'].items())) or '0'
    month = sum(st['day'][k]['usd'] for k in days if k[:7] == days[-1][:7])
    alert('daily %s: cost $%.2f (month $%.2f), vCPU-h %s, jobs %d, queue p50 %ds / p95 %ds, VM create failures %d, '
          'fallback activations %d, bypass pushes %d' % (days[-1], d['usd'], month, vh, d['jobs'],
                                                         L.percentile(d['waits'], 50), L.percentile(d['waits'], 95),
                                                         d['create_fail'], d['fallback'], d['bypass']))


def rerun_failed(gh, st, repo, run, why):
    """Re-run the failed jobs of one run (the caller marks the run in release.retried first, so it is asked once).
    A 403 means the GitHub App lacks Actions: write on the repo (2026-12-10 neonbee-devops): ONE notice per run says
    the retry was not requested and which permission is missing; returns False. Any other error raises."""
    try:
        gh('repos/%s/%s/actions/runs/%s/rerun-failed-jobs' % (ORG, repo, run), 'POST', {})
        return True
    except Exception as e:
        if ' 403 ' not in str(e):
            raise
        notify(st, '%s retry NOT requested: %s run %s (403: the GitHub App lacks the Actions: write permission on %s). '
               'Re-run the failed jobs by hand; grant Actions: write to stop this' % (why, repo, run, repo),
               key='rerun-403:%s:%s' % (repo, run), window_s=7 * 86400)
        return False


def _safe(fn, *a):
    try: fn(*a)
    except Exception as e:
        # callable objects (GitHub) and partials have no __name__; the handler itself must never raise
        log('%s failed: %s' % (getattr(fn, '__name__', type(fn).__name__), str(e)[:300]))


def set_hook(gh, st=None):
    """Point the GitHub App webhook at this VM. Fixed host NBCI_HOST (DNS-only A record) when it resolves to our
    ephemeral IP; otherwise the sslip.io name of the IP, plus a commit to DNS_BRANCH whose push workflow (on this
    VM's nb-ctl runner, Cloudflare token stays in GitHub) upserts the A record. Re-checked every minute until fixed."""
    import socket
    st = st if st is not None else {}
    ip = meta('instance/network-interfaces/0/access-configs/0/external-ip')
    try: resolved = {a[4][0] for a in socket.getaddrinfo(NBCI_HOST, 443, socket.AF_INET)}
    except OSError: resolved = set()
    kind, update = L.dns_plan(resolved, ip)
    url = 'https://%s/gh' % (NBCI_HOST if kind == 'fixed' else ip.replace('.', '-') + '.sslip.io')
    if update and st.get('dns_asked') != ip:
        _safe(request_dns, gh, ip); st['dns_asked'] = ip
    if st.get('hook_url') == url:
        st['hook_host'] = kind; return
    if DRY:
        log('DRY webhook ->', url); return
    req('https://api.github.com/app/hook/config', 'PATCH', {'url': url, 'content_type': 'json', 'insecure_ssl': '0'},
        {'Authorization': 'Bearer ' + gh.jwt(), 'Accept': 'application/vnd.github+json'})
    st['hook_url'], st['hook_host'] = url, kind
    log('webhook ->', url)


def request_dns(gh, ip):
    """Commit the new IP to DNS_BRANCH (contents API, App token): its push workflow upserts NBCI_HOST -> ip."""
    path = 'repos/%s/%s/contents/nbci-ip.txt' % (ORG, DNS_REPO)
    try: cur = gh(path + '?ref=' + DNS_BRANCH)
    except RuntimeError: cur = {}
    if base64.b64decode(cur.get('content', '') or b'').decode().strip() == ip:
        log('dns already requested', ip); return
    body = {'message': 'nbci ip %s\n\nPulse: none' % ip, 'branch': DNS_BRANCH, 'content': base64.b64encode((ip + '\n').encode()).decode()}
    if cur.get('sha'): body['sha'] = cur['sha']
    if DRY:
        log('DRY dns ->', ip); return
    gh(path, 'PUT', body); log('dns update requested', NBCI_HOST, '->', ip)


CATCHUP_S = P.get('deploy.catchup_s', POL)


def push_catchup(gh, st, now):
    """Push catch-up: after a start, when the receiver comes back and every deploy.catchup_s, dispatch any live
    repo@branch head the webhook never delivered (one API call per live repo@branch; skipped while the rate limit is low),
    then retry a dispatched head whose run never got past route/fetch (+1 run-list call; see nbci_deploy.retry_failed)."""
    if SCALER or gh.low() or not (EVENTS.pop('catchup_now', False) or every(st, 'push_catchup', CATCHUP_S, now)):
        return []
    missed = D.catchup(gh, P.POLICY, ORG, st.setdefault('deploy_last', {}), st.setdefault('deploy_seen', {}), now, DRY, log)
    for pl in missed:
        notify(st, D.missed_text(pl), key='missed-push:%s@%s@%s' % (pl['repo'], pl['branch'], pl['sha']), window_s=86400)
    # a dispatched head whose run died in route/fetch (no repo code ran) is re-dispatched up to deploy.retry_max times
    retried, gaveup = D.retry_failed(gh, P.POLICY, st['deploy_last'], st.setdefault('deploy_retry', {}), st['deploy_seen'], now, DRY, log)
    for pl in retried:
        notify(st, D.retry_text(pl), key='deploy-retry:%s@%s@%s:%d' % (pl['repo'], pl['branch'], pl['sha'], pl['n']), window_s=86400)
    for pl in gaveup:
        notify(st, D.gaveup_text(pl), key='deploy-gaveup:%s@%s@%s' % (pl['repo'], pl['branch'], pl['sha']), window_s=86400)
    return missed


def start_text(ref, dry, hook_up):
    return 'controller restarted (ref %s, DRY_RUN=%d, webhook receiver %s)' % (ref, dry, 'up' if hook_up else 'DOWN')


def redeliver(gh, st):
    """Redeliver the GitHub App's failed webhook deliveries of the last 24 h (once per delivery GUID)."""
    h = {'Authorization': 'Bearer ' + gh.jwt(), 'Accept': 'application/vnd.github+json'}
    seen = set(st.setdefault('redelivered', [])); out = []
    url = 'https://api.github.com/app/hook/deliveries?per_page=100'
    for _ in range(5):
        code, page, hdr = req(url, headers=h)
        out += page or []
        nxt = [x.split(';')[0].strip(' <>') for x in (hdr.get('Link') or '').split(',') if 'rel="next"' in x]
        if not nxt or (page and time.time() - ts(page[-1]['delivered_at']) > 86400):
            break
        url = nxt[0]
    ids = L.redeliver_ids(out, time.time(), seen)
    for i in ids[:100]:
        if DRY: log('DRY redeliver', i); continue
        try: req('https://api.github.com/app/hook/deliveries/%s/attempts' % i, 'POST', {}, h)
        except RuntimeError as e: log('redeliver', i, str(e)[:100])
    st['redelivered'] = list(seen)[-2000:]
    log('redeliver: %d failed deliveries re-sent (of %d seen)' % (len(ids[:100]), len(out)))


def notify_systemd(msg):
    addr = E('NOTIFY_SOCKET')
    if addr:
        import socket
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            s.connect('\0' + addr[1:] if addr.startswith('@') else addr); s.sendall(msg.encode()); s.close()
        except OSError: pass


def _ref():
    try: return subprocess.check_output(['git', '-C', HERE, 'rev-parse', '--short', 'HEAD'], text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
    except Exception: return 'unknown'


# Webhook receiver state. A start can fail on a transient error (2026-12-10: DNS was down for seconds at boot, the
# receiver stayed off for 11 h and every central deploy trigger was refused). It is retried from the loop with
# backoff until it is up; it is never started twice.
HOOK_RETRY_MIN_S, HOOK_RETRY_MAX_S = P.get('poll.hook_retry_min_s', POL), P.get('poll.hook_retry_max_s', POL)
HOOK = {'up': False, 'fails': 0, 'next': 0.0}


def hook_retry_delay(fails):
    """Seconds to wait before the next start after `fails` failed starts: 15, 30, 60 ... capped at 300."""
    return min(HOOK_RETRY_MAX_S, HOOK_RETRY_MIN_S * 2 ** max(0, fails - 1))


def start_hook(gh, gcp, st, now=None):
    """Start the webhook receiver once. On failure log, alert once and schedule a retry; True when it is up."""
    now = time.time() if now is None else now
    if HOOK['up']:
        return True
    if now < HOOK['next']:
        return False
    try:
        Hook.secret = gcp.secret('nbci-webhook-secret').encode()
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', int(E('HOOK_PORT', '8787'))), Hook)
    except Exception as e:
        HOOK['fails'] += 1
        delay = hook_retry_delay(HOOK['fails'])
        HOOK['next'] = now + delay
        log('webhook receiver off, retry in %ds (failure %d): %s' % (delay, HOOK['fails'], str(e)[:200]))
        if HOOK['fails'] == 3:
            notify(st, 'webhook receiver down: %d starts failed, retrying every %ds' % (HOOK['fails'], delay), key='hook_down', window_s=3600)
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    HOOK['up'] = True
    log('webhook receiver up on 127.0.0.1:%s' % E('HOOK_PORT', '8787'))
    st.pop('hook_host', None); st.pop('hook_url', None); _safe(set_hook, gh, st)
    return True


def main():
    mode = (sys.argv[1:] or ['loop'])[0]
    gcp = GCP(PROJECT); gh = GitHub(gcp); st = load_state()
    EVENTS['recent'] = dict(st.get('recent', {}))
    METRICS.upload = lambda p, b: None if DRY or SCALER else gcp.storage_upload(METRICS_BUCKET, p, b, 'application/x-ndjson')
    if not E('TEAMS_WEBHOOK'):
        try: os.environ['TEAMS_WEBHOOK'] = gcp.secret('nbci-teams-webhook')
        except Exception: pass
    try: st['_pulse_token'] = gcp.secret('nbci-pulse-token')
    except Exception: st['_pulse_token'] = ''
    if mode == 'build-image':
        if SCALER:
            log('build-image refused: NBCI_ROLE=org-scaler (the main instance owns the image)'); return
        if RUNNER_BOOT == 'startup':
            log('build-image refused: RUNNER_BOOT=startup (no custom images)'); return
        return _build_image(gcp)
    if mode == 'set-hook':
        return set_hook(gh, st)
    if mode == 'redeliver':
        return redeliver(gh, st)
    if mode == 'aqa':            # nbci.py aqa <repo>:<run_id> ... (manual AQA backfill; the loop creates the VMs)
        queue_backfill(gh, sys.argv[2:]); return
    if mode in ('status', 'drain', 'once'):
        tick(gh, gcp, st, mode if mode != 'once' else 'reconcile'); st.pop('_pulse_token', None); save_state(st); return
    try:
        if SCALER:
            raise RuntimeError('NBCI_ROLE=org-scaler (%s)' % ORG)
        start_hook(gh, gcp, st)
    except Exception as e:
        log('webhook receiver off (polling only):', e)
    EVENTS['redeliver_now'] = True       # deliveries that failed while we were down (the full poll covers jobs; this covers runs/PRs)
    EVENTS['catchup_now'] = True         # pushes sent while we were down are never redelivered: reconcile branch heads
    notify_systemd('READY=1'); notify(st, start_text(_ref(), DRY, HOOK['up']), key='started', window_s=60)
    while True:
        t = time.time()
        try:
            if not SCALER and not HOOK['up'] and start_hook(gh, gcp, st, t):
                EVENTS['redeliver_now'] = True       # replay what failed while the receiver was down
                EVENTS['catchup_now'] = True         # and deploy pushes it lost (push is not redelivered)
                notify(st, 'webhook receiver up after %d failed start(s)' % HOOK['fails'], key='hook_up', window_s=60)
        except Exception as e: log('hook retry error', str(e)[:300])
        try: tick(gh, gcp, st)
        except Exception as e: log('tick error', str(e)[:300])
        tok = st.pop('_pulse_token', None); save_state(st); st['_pulse_token'] = tok
        notify_systemd('WATCHDOG=1')
        time.sleep(max(1, POLL_S - (time.time() - t)))


if __name__ == '__main__':
    main()

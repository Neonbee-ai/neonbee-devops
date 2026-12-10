#!/usr/bin/env python3
"""Drift detector (Phase 4; nbci-drift.timer, every drift.interval_min, as root). Compares the LIVE controller with git
and ci/policy.json and reports every difference. Classes: code, unit, cron, env, metadata, vm.
Auto-revert ONLY the safe two: code drift -> `systemctl start --no-block nbci-update`; unit drift -> re-render the nbci*
unit files from git (parsed out of bootstrap.sh, no re-run of it), daemon-reload, restart that one unit. Never pm2,
never a unit outside the nbci prefix, never VMs (nbci-guard deletes). Everything else is an alert.
Alerts go through nbci_alert (Pulse alert task + Teams), each distinct drift at most once per drift.alert_dedupe_s.
KEY NAMES ONLY: no env value, metadata value or file content ever reaches a log, alert or drift.json.
Result: drift.state_file {ts, items, actions, alerted, idle_since, first_seen, errors} (read by the daily metrics).
Every threshold, interval and allow-list is read from ci/policy.json (`drift`, `vm`) via nbci_policy.
Everything external goes through a Probes object so tests inject fakes (no network, no GCP, no systemd)."""
import hashlib, json, os, re, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import nbci_policy as P  # noqa: E402

REPO = os.path.normpath(os.path.join(HERE, '..', '..'))
BOOT = os.path.join(HERE, 'bootstrap.sh')
SHA = re.compile(r'[0-9a-f]{40}')
NOISE = ('__pycache__', '.pyc')
OFF_ONLY = ('nbci-warm',)   # the retired warm pool flag: absent or off, never on
BANNED_MD = ('nbci-night', 'nbci-nt-')   # retired night train keys: never allowed, even though bootstrap.sh still reads them


# ---- pure parsing ---------------------------------------------------------------------------------------------
def rendered_units(boot_text, ctl_dir, unit_dir, prefix, interval_min=None):
    """{unit file name: text} bootstrap.sh would install: quoted heredocs `cat > <unit_dir>/<name> <<'TAG'` and
    `install ... <ctl_dir file> <unit_dir>/<name>` (repo-held units). Only names starting with prefix."""
    out = {}
    d = re.escape(unit_dir.rstrip('/'))
    for m in re.finditer(r"(?ms)^cat > %s/(%s[\w@.-]*) <<'(\w+)'\n(.*?)^\2$" % (d, re.escape(prefix)), boot_text):
        out[m.group(1)] = m.group(3)
    for m in re.finditer(r'(?m)^install -m \d+ \S+/runner/controller/(\S+) %s/(%s[\w@.-]*)\s*$' % (d, re.escape(prefix)), boot_text):
        try:
            txt = open(os.path.join(ctl_dir, m.group(1))).read()
            if interval_min is not None:     # bootstrap.sh seds the same placeholder from policy drift.interval_min
                txt = txt.replace('@DRIFT_INTERVAL_MIN@', str(interval_min))
            out[m.group(2)] = txt
        except OSError:
            pass
    return out


def cron_d_expected(boot_text):
    """{file: text} of /etc/cron.d/<name> quoted heredocs in bootstrap.sh."""
    return {m.group(1): m.group(3) for m in re.finditer(
        r"(?ms)^cat > /etc/cron\.d/([\w.-]+) <<'(\w+)'\n(.*?)^\2$", boot_text)}


def boot_env_keys(boot_text, path):
    """Keys bootstrap.sh itself writes to env file `path` (its `cat > path <<ENV` heredoc)."""
    m = re.search(r'(?ms)^cat > %s <<\'?(\w+)\'?\n(.*?)^\1$' % re.escape(path), boot_text)
    return set(env_keys(m.group(2))) if m else set()


def boot_md_keys(boot_text):
    """Instance metadata keys bootstrap.sh reads (`attr nbci-x`)."""
    return set(re.findall(r'\battr (nbci-[a-z0-9-]+)', boot_text))


def env_keys(text):
    """Key names only of an env file (NEVER values)."""
    return [m.group(1) for m in re.finditer(r'(?m)^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=', text)]


def item(cls, key, detail, fix=None):
    return {'id': '%s:%s' % (cls, key), 'cls': cls, 'detail': detail, 'fix': fix}


# ---- checks (pure: Probes + policy in, items out) -------------------------------------------------------------
def check_code(p, pol, state, now):
    out = []
    head = p.head()
    exp, pinned = p.expected()
    dirty = [l for l in p.dirty() if not any(n in l for n in NOISE)]
    if dirty:
        tracked = [l for l in dirty if not l.startswith('??')]
        # only tracked modifications are fixed by the updater's checkout -f; untracked files (or a pinned ref) never
        # would be, so kicking nbci-update for them would loop every run: alert only
        out.append(item('code', 'dirty', 'working tree has %d modified/untracked path(s)' % len(dirty),
                        'update' if tracked and not pinned else None))
    if not head:
        return out + [item('code', 'unknown', 'cannot read HEAD of the controller source')]
    fs = state['first_seen']
    if not exp:
        return out        # followed ref unreachable (GitHub down): not drift, the next run retries
    if exp == head or exp == p.bad_ref():
        for k in [k for k in fs if k.startswith('code:behind')]: del fs[k]   # on the ref, or deliberately rolled back
        return out
    key = 'code:behind:' + exp                          # per expected sha: a moving main restarts the settle clock
    for k in [k for k in fs if k.startswith('code:behind') and k != key]: del fs[k]
    seen = fs.setdefault(key, now)
    if now - seen < pol['code_settle_s']:               # the updater has not had its cycles yet
        return out
    if not pinned and not p.green(exp):                 # updater adopts only green commits: waiting, not drift
        return out
    out.append(item('code', 'behind', 'HEAD %s != %s %s' % (head[:7], 'pinned ref' if pinned else 'followed ref', exp[:7]),
                    None if pinned else 'update'))
    return out


def check_units(p, pol, boot_text):
    out = []
    want = rendered_units(boot_text, HERE, pol['unit_dir'], pol['unit_prefix'], pol['interval_min'])
    have = p.unit_files()
    for name, text in sorted(want.items()):
        if name not in have:
            out.append(item('unit', name, 'unit file missing', 'unit'))
        elif have[name] != text:
            out.append(item('unit', name, 'unit file differs from git', 'unit'))
    for name in sorted(set(have) - set(want)):
        out.append(item('unit', name, 'extra unit file not rendered by bootstrap.sh', None))
    return out


def check_cron(p, pol, boot_text):
    out = []
    allow = set(pol['cron_allow'])
    for user, lines in sorted(p.crontabs().items()):
        for l in lines:
            if l.strip() and not l.lstrip().startswith('#') and l.strip() not in allow:
                out.append(item('cron', '%s:%s' % (user, hashlib.sha1(l.encode()).hexdigest()[:8]), 'crontab entry for %s not in policy (%d chars)' % (user, len(l))))
    exp = cron_d_expected(boot_text)
    have = p.cron_d()
    for name, text in sorted(have.items()):
        if name not in pol['cron_d_allow'] and name.startswith(pol['unit_prefix']):
            out.append(item('cron', name, '/etc/cron.d/%s not allowed' % name))
        elif name in exp and text != exp[name]:
            out.append(item('cron', name, '/etc/cron.d/%s differs from git' % name))
    return out


def check_env(p, pol, boot_text):
    out, knobs = [], set(pol['env_knob_names'])
    for path in sorted(pol['env_files']):
        allowed = boot_env_keys(boot_text, path)
        keys = p.env_keys(path)
        if keys is None:
            continue
        for k in sorted(set(keys)):
            if k in knobs:
                out.append(item('env', '%s:%s' % (os.path.basename(path), k), '%s sets %s, a policy.json knob (value must come from policy.json only)' % (path, k)))
            elif k not in allowed:
                out.append(item('env', '%s:%s' % (os.path.basename(path), k), '%s has key %s not in the allow-list' % (path, k)))
        dup = sorted({k for k in keys if keys.count(k) > 1})
        out += [item('env', '%s:%s:dup' % (os.path.basename(path), k), '%s sets %s more than once' % (path, k)) for k in dup]
    return out


def check_metadata(p, pol, boot_text):
    md = p.metadata()
    if md is None:
        return []
    out = []
    allow, off = set(pol['metadata_allow']) | boot_md_keys(boot_text), set(pol['off_values'])
    for k in sorted(md):
        if k in OFF_ONLY:
            if str(md[k]).strip().lower() not in off:
                out.append(item('metadata', k, 'instance metadata key %s is on (must be off or absent)' % k))
        elif k.startswith(BANNED_MD) or k not in allow:
            out.append(item('metadata', k, 'instance metadata key %s is not in the allow-list' % k))
    return out


def vm_limit_s(v, vm):
    lab = v.get('labels', {})
    if lab.get('nb-role') == 'builder':
        return vm['max_run_s']['builder']
    if lab.get('nb-class') == 'aqa':
        return vm['max_run_s']['aqa_vm']
    if int(lab.get('nb-slots', '1') or 1) > 1:
        return vm['max_run_s']['packed_vm']
    return vm['max_run_s']['job_vm']


def check_vms(p, pol, vm, state, now):
    """Report only; nbci_guard deletes. Past max life + backstop, idle beyond delete+alert+backstop, non-Spot (outside
    vm.standard_classes), static external IP."""
    insts, busy = p.vms()
    if insts is None:
        return []
    out = []
    live_names = set()
    idle_after = vm['idle_delete_s'] + vm['idle_alert_extra_s'] + vm['backstop_s']
    for v in insts:
        if v.get('status') not in ('RUNNING', 'PROVISIONING', 'STAGING'):
            continue
        n, cls = v['name'], v.get('labels', {}).get('nb-class', '')
        live_names.add(n)
        if cls in vm['standard_classes']:
            continue
        if v.get('provisioning') != 'SPOT':
            out.append(item('vm', n + ':nonspot', 'runner VM %s (%s) is not Spot' % (n, cls or 'no class')))
        age = now - v['created']
        if age > vm_limit_s(v, vm) + vm['backstop_s']:
            out.append(item('vm', n + ':life', 'VM %s is %ds old, past its max life + backstop' % (n, age)))
        if busy is not None:
            if n in busy:
                state['idle_since'].pop(n, None); state['idle_n'].pop(n, None)
            else:
                # the guard keeps no idle timestamp, so sample: first-seen-not-busy and >= 2 consecutive idle samples
                since = state['idle_since'].setdefault(n, now)
                state['idle_n'][n] = state['idle_n'].get(n, 0) + 1
                if age > vm['startup_grace_s'] and now - since > idle_after and state['idle_n'][n] >= 2:
                    out.append(item('vm', n + ':idle', 'VM %s idle %ds, beyond policy idle limit' % (n, now - since)))
    for n in [k for k in state['idle_since'] if k not in live_names]:
        del state['idle_since'][n]; state['idle_n'].pop(n, None)
    for a in p.addresses() or []:
        if set(a.get('users', [])) & live_names or a.get('name', '').startswith('nbci'):
            out.append(item('vm', a.get('name', '?') + ':static_ip', 'static external IP %s attached to / named for a runner VM' % a.get('name', '?')))
    return out


# ---- actions --------------------------------------------------------------------------------------------------
def revert_units(p, pol, items, boot_text, sh):
    """Re-render the drifted nbci* units from git, daemon-reload, restart only those units (timers/long-running
    services; a oneshot is just reloaded). Returns action strings."""
    want = rendered_units(boot_text, HERE, pol['unit_dir'], pol['unit_prefix'], pol['interval_min'])
    names = [i['id'].split(':', 1)[1] for i in items if i['fix'] == 'unit' and i['id'].split(':', 1)[1] in want]
    acts = []
    for n in names:
        if not n.startswith(pol['unit_prefix']):
            continue
        p.write_unit(n, want[n])
        acts.append('wrote %s' % n)
    if names:
        sh(['systemctl', 'daemon-reload']); acts.append('daemon-reload')
        for n in names:
            if n.endswith('.timer') or (n.endswith('.service') and not p.is_oneshot(n) and n != 'nbci-drift.service'):
                sh(['systemctl', 'try-restart', n]); acts.append('try-restart %s' % n)   # never starts a stopped/disabled unit
    return acts


def alert_due(items, state, now, dedupe_s):
    """Items not alerted within dedupe_s; records them. Resolved items are forgotten so a return alerts again."""
    ids = {i['id'] for i in items}
    for k in [k for k in state['alerted'] if k not in ids]:
        del state['alerted'][k]
    due = [i for i in items if now - state['alerted'].get(i['id'], -dedupe_s - 1) > dedupe_s]
    for i in due:
        state['alerted'][i['id']] = now
    return due


def run(p, pol, vm, boot_text, sh, alert, now, state=None, unlock=None):
    state = state if state is not None else p.load_state()
    for k, d in (('first_seen', {}), ('idle_since', {}), ('idle_n', {}), ('alerted', {})):
        state.setdefault(k, d)
    errors, items = [], []
    for name, fn in (('code', lambda: check_code(p, pol, state, now)), ('unit', lambda: check_units(p, pol, boot_text)),
                     ('cron', lambda: check_cron(p, pol, boot_text)), ('env', lambda: check_env(p, pol, boot_text)),
                     ('metadata', lambda: check_metadata(p, pol, boot_text)), ('vm', lambda: check_vms(p, pol, vm, state, now))):
        try:
            items += fn()
        except Exception as e:     # one failing probe never hides the others; name only, no values
            errors.append('%s: %s' % (name, type(e).__name__))
    actions = []
    if any(i['fix'] == 'update' for i in items):
        if unlock: unlock()      # nbci-update.service flocks /run/nbci-boot.lock too: free it before the kick
        sh(['systemctl', 'start', '--no-block', 'nbci-update']); actions.append('start nbci-update')
    uitems = [i for i in items if i['fix'] == 'unit']
    if uitems:
        try:
            actions += revert_units(p, pol, uitems, boot_text, sh)
        except Exception as e:
            errors.append('revert: %s' % type(e).__name__)
    due = alert_due(items, state, now, pol['alert_dedupe_s'])
    if due:
        lines = ['%s: %s' % (i['id'], i['detail']) for i in due[:15]]
        alert('drift on nbci-controller (%d item(s), %d auto-fixed: %s)\n%s' % (
            len(items), len(actions), ', '.join(actions) or 'none', '\n'.join(lines)))
    state.update({'ts': now, 'items': [{'id': i['id'], 'cls': i['cls'], 'detail': i['detail']} for i in items],
                  'actions': actions, 'errors': errors})
    p.save_state(state)
    return state


# ---- production probes ----------------------------------------------------------------------------------------
class Probes:
    def __init__(self, pol):
        self.pol, self._gcp, self._gh = pol, None, None

    def _sh(self, *a):
        return subprocess.run(list(a), capture_output=True, text=True, timeout=self.pol['interval_min'] * 60)

    def head(self):
        r = self._sh('git', '-C', self.pol['src_dir'], 'rev-parse', 'HEAD'); return r.stdout.strip() if r.returncode == 0 else ''

    def dirty(self):
        r = self._sh('git', '-C', self.pol['src_dir'], 'status', '--porcelain')
        return r.stdout.splitlines() if r.returncode == 0 else []

    def bad_ref(self):
        try: return open('/var/lib/nbci/bad-ref').read().strip()
        except OSError: return ''

    def _md(self, path):
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request('http://metadata.google.internal/computeMetadata/v1/' + path,
                                    headers={'Metadata-Flavor': 'Google'}), timeout=5) as f:
            return f.read().decode()

    def gcp(self):
        if self._gcp is None:
            from nbci_io import GCP
            self._gcp = GCP(os.environ.get('GCP_PROJECT', 'gen-lang-client-0521938031'))
        return self._gcp

    def gh(self):
        if self._gh is None:
            from nbci_io import GitHub
            self._gh = GitHub(self.gcp())
        return self._gh

    def expected(self):
        try: ref = self._md('instance/attributes/nbci-ref').strip() or 'main'
        except Exception: ref = 'main'
        if SHA.fullmatch(ref):
            return ref, True
        try: return self.gh()('repos/Neonbee-ai/neonbee-devops/commits/%s' % ref)['sha'], False
        except Exception: return '', False

    def green(self, sha):
        import nbci_logic as L
        try: return L.commit_green(self.gh()('repos/Neonbee-ai/neonbee-devops/actions/runs?head_sha=%s&per_page=100' % sha), self.pol['green_events'])
        except Exception: return False

    def unit_files(self):
        d, pre = self.pol['unit_dir'], self.pol['unit_prefix']
        return {n: open(os.path.join(d, n)).read() for n in sorted(os.listdir(d))
                if n.startswith(pre) and os.path.isfile(os.path.join(d, n)) and not os.path.islink(os.path.join(d, n))}

    def write_unit(self, name, text):
        path = os.path.join(self.pol['unit_dir'], name)
        tmp = path + '.drift.tmp'
        with open(tmp, 'w') as f: f.write(text)
        os.chmod(tmp, 0o644); os.replace(tmp, path)

    def is_oneshot(self, name):
        try: return 'Type=oneshot' in open(os.path.join(self.pol['unit_dir'], name)).read()
        except OSError: return False

    def crontabs(self):
        out = {}
        for u in ('root', 'nbci'):
            r = self._sh('crontab', '-l', '-u', u)
            out[u] = r.stdout.splitlines() if r.returncode == 0 else []
        return out

    def cron_d(self):
        d = '/etc/cron.d'
        return {n: open(os.path.join(d, n)).read() for n in sorted(os.listdir(d))
                if n.startswith(self.pol['unit_prefix']) and os.path.isfile(os.path.join(d, n))}

    def env_keys(self, path):
        try: return env_keys(open(path).read())
        except OSError: return None

    def metadata(self):
        c = self.pol['controller']
        try:
            d = self.gcp().compute('/zones/%s/instances/%s' % (c['zone'], c['name']))
            return {i['key']: i.get('value', '') for i in d.get('metadata', {}).get('items', [])}
        except Exception:
            return None

    def vms(self):
        """(raw runner VM list or None, set of VM names with a busy runner or None)."""
        import nbci, nbci_logic as L
        try:
            insts = []
            for z in nbci.ZONES:
                for v in self.gcp().compute('/zones/%s/instances?filter=labels.%s%%3D1' % (z, nbci.STEM)).get('items', []):
                    insts.append({'name': v['name'], 'status': v['status'], 'labels': v.get('labels', {}),
                                  'created': nbci.ts(v['creationTimestamp']),
                                  'provisioning': (v.get('scheduling') or {}).get('provisioningModel', 'STANDARD')})
        except Exception:
            return None, None
        try:
            rs = nbci.runners(self.gh())
            names = {v['name'] for v in insts}
            busy = {L.vm_of(r['name'], names) for r in rs if r.get('busy')} - {None}
        except Exception:
            busy = None
        return insts, busy

    def addresses(self):
        try:
            d = self.gcp().compute('/aggregated/addresses')
            return [{'name': a['name'], 'users': [u.rsplit('/', 1)[-1] for u in a.get('users', [])]}
                    for s in d.get('items', {}).values() for a in s.get('addresses', []) if a.get('addressType', 'EXTERNAL') == 'EXTERNAL']
        except Exception:
            return []

    def load_state(self):
        try: return json.load(open(self.pol['state_file']))
        except (OSError, ValueError): return {}

    def save_state(self, state):
        tmp = self.pol['state_file'] + '.tmp'
        with open(tmp, 'w') as f: json.dump(state, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o644); os.replace(tmp, self.pol['state_file'])


def _sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120).returncode


LOCK = '/run/nbci-boot.lock'


def acquire(path=LOCK):
    """Non-blocking exclusive flock on the shared bootstrap/update lock; the open file (lock held) or None when busy."""
    import fcntl
    f = open(path, 'a')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close(); return None
    return f


def main(lock_path=LOCK):
    pol, vm = P.get('drift'), P.get('vm')
    lk = acquire(lock_path)
    if lk is None:      # bootstrap/update is running: its units and code are mid-change, so skip (no alert, retry next tick)
        print('drift: skipped, %s held (bootstrap or update running)' % lock_path)
        return 0
    import nbci_alert
    st = run(Probes(pol), pol, vm, open(BOOT).read(), _sh, lambda t: nbci_alert.send(t, dry=False), int(time.time()),
             unlock=lk.close)
    print('drift: %d item(s), actions=%s, errors=%s' % (len(st['items']), st['actions'], st['errors']))
    return 0


if __name__ == '__main__':
    sys.exit(main())

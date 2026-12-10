#!/usr/bin/env python3
"""Central deploy: kinds beyond backend / vite-mfe, and the per-service target VM (Pulse b4a3b772).

Kept apart from nbci_deploy.py so the core module only carries small hooks. Pure functions, tested in
tests/test_nbci_deploy_kinds.py. CLI (used by .github/workflows/deploy.yml, reads the resolved config from env CFG):
  next-env                 -> the .env.local lines for a Next.js build (policy next_env + public build values from env)
  activate-script          -> the remote bash script that (re)starts the Next.js app under pm2 and health-checks it
  vite-public-env          -> (fetch job) the public VITE_* lines for the branch from env NB_PUB_<NAME>
  vite-exports FILE [T]    -> (build job) shell exports: branch defaults < policy vite_env (target T for vite-shell) < FILE
  targets | target-get T KEY | stage-target T SRC OUT | verify-targets OUT | shell-activate-script T   (vite-shell)

nextjs             the old neonbee-deploy-nextjs.yml (dev) / neonbee-deploy-prod.yml deploy_type=nextjs, standalone=false:
                   `.next` + public + package files, run with `pm2 start npm -- start -p PORT`. The old flow ran
                   `npm install --omit=dev` ON THE VM; rule 0 forbids that, so the artifact carries production
                   node_modules installed on the runner (same as kind backend).
nextjs-standalone  deploy-prod.yml standalone=true (tools-fe, mobility-pwa prod): `.next/standalone` contents at the root
                   + `.next/static` + public, run with `pm2 start server.js -i N`. No npm at all on the VM.

Target VM: every kind resolves `server_ip_secret` (the secret holding the VM address) and `ssh_key_secret` (an extra
key for that VM, '' when the shared CONTABO/DIGITALOCEAN keys are enough). Default develop=SERVER_IP, main=PROD_SERVER_IP;
a service (or one branch of it) sets `target_host_secret` / `ssh_key_secret`, exactly as the old target_vm input did:
  prod -> PROD_SERVER_IP   storefront -> STOREFRONT_PROD_IP + STOREFRONT_PROD_SSH_KEY   internal -> INTERNAL_TOOLS_VM
Only names in the allowlists below resolve, so a policy typo fails in `route`, not as an empty IP in `deploy`.

vite-shell         so360-shell-fe, the Module Federation host (old: neonbee-deploy-vite-mfe.yml is_shell for develop/qa,
                   neonbee-deploy-prod.yml jobs deploy + deploy-tools for main). Per branch a list of `targets`
                   [{name, nginx_root, vite_env, cf_purge_urls?}]: main ships ONE sha twice (dashboard, and the tools flavour
                   with VITE_APP_FLAVOR=tools). Builds its own packages/ in-repo (never the sibling checkout; a design-system
                   build failure is fatal), one `vite build` per target, artifact = artifact/<name>/ (dist contents).
                   Activation per target: index.html + every asset it references present, `nginx -t`, `nginx -s reload`;
                   restore from the target's snapshot (outside the web root) on failure. No remoteEntry check (the host
                   exposes no remote).

Central frontend build values (vite-mfe and vite-shell): written by the fetch job (it runs no repo code) from the secrets
named in PUBLIC_VITE_VARS - public browser values only, they are inlined into the bundle anyway - and exported in the
build job, which holds no secret. Order (last wins, like the old .env): branch defaults (VITE_DEFAULTS) < the service's
policy vite_env < the public values."""
import json, os, re, shlex, shutil, subprocess, sys

KINDS = ('nextjs', 'nextjs-standalone', 'vite-shell')
DEFAULT_HOST_SECRET = {'develop': 'SERVER_IP', 'qa': 'SERVER_IP', 'main': 'PROD_SERVER_IP'}
HOST_SECRETS = ('SERVER_IP', 'PROD_SERVER_IP', 'INTERNAL_TOOLS_VM', 'STOREFRONT_PROD_IP')
SSH_KEY_SECRETS = ('', 'STOREFRONT_PROD_SSH_KEY', 'INTERNAL_TOOLS_SSH_KEY')
# Per branch: VM secret -> the extra keys allowed for it. develop/qa reach only the dev/staging VM (shared keys);
# main only a prod VM, each with its own key at most. A service-level setting applies to every branch, so a prod
# host set at service level makes develop/qa refuse instead of deploying to prod.
BRANCH_HOSTS = {
    'develop': {'SERVER_IP': ('',)},
    'qa': {'SERVER_IP': ('',)},
    'main': {'PROD_SERVER_IP': ('',), 'INTERNAL_TOOLS_VM': ('', 'INTERNAL_TOOLS_SSH_KEY'),
             'STOREFRONT_PROD_IP': ('', 'STOREFRONT_PROD_SSH_KEY')},
}
# VM-owned files a Next.js artifact sync must never delete: the runtime .env (server-only secrets live there, written
# once by the owner, never by CI), pm2/ops state, logs, uploads. `P ` = protect from --delete but still update.
NEXT_EXCLUDES = ['.env', '.env.production', '.env.production.local', '.slot', '.next-prev', '.nb-ecosystem.*.json',
                 'ecosystem.config*', 'logs', 'uploads']
# Old dev flow synced .next additively: open tabs keep asking for the PREVIOUS build's hashed chunks, and deleting them
# gave "ChunkLoadError". Protect them from --delete; activation prunes chunks older than 7 days (old behaviour).
NEXT_PROTECT = ['/.next/static/**']
CHUNK_MAX_AGE_DAYS = 7
# Public build values only (they are inlined into the browser bundle anyway). Server-side secrets never reach the
# build job: they stay in the VM-owned .env.
PUBLIC_BUILD_VARS = ('NEXT_PUBLIC_SUPABASE_URL', 'NEXT_PUBLIC_SUPABASE_ANON_KEY')
NEXT_CONFIGS = ('next.config.js', 'next.config.mjs', 'next.config.ts', 'next.config.cjs')
# Old neonbee-deploy-vite-mfe.yml wrote these before the caller's vite_env_<env> (develop/qa); neonbee-deploy-prod.yml had
# no defaults (every prod caller passes VITE_ENVIRONMENT=cloud itself). VITE_ENVIRONMENT was `cloud` on every tier.
VITE_DEFAULTS = {'develop': (('VITE_SO360_CORE_API', 'https://dev-api.skyoffice360.com/core'), ('VITE_ENVIRONMENT', 'cloud')),
                 'qa': (('VITE_SO360_CORE_API', 'https://staging.api.skyoffice360.com/core'), ('VITE_ENVIRONMENT', 'cloud')),
                 'main': ()}
# Public browser values the fetch job may read from secrets, per branch (develop/qa: the dev Supabase project, falling back
# to prod as before; main: prod + the push-notification web config the old prod build added). The secret each one comes
# from is mapped by name in deploy.yml (fetch, step `Vite build env`); tests keep both equal.
_FIREBASE = ('VITE_FIREBASE_API_KEY', 'VITE_FIREBASE_AUTH_DOMAIN', 'VITE_FIREBASE_PROJECT_ID', 'VITE_FIREBASE_STORAGE_BUCKET',
             'VITE_FIREBASE_MESSAGING_SENDER_ID', 'VITE_FIREBASE_APP_ID', 'VITE_FIREBASE_VAPID_KEY')
PUBLIC_VITE_VARS = {'develop': ('VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY'),
                    'qa': ('VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY'),
                    'main': ('VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY', 'VITE_VAPID_PUBLIC_KEY') + _FIREBASE}
# A frontend build never carries a server secret: these key shapes are refused in any vite_env / public value name.
SERVER_SECRET_RE = r'SERVICE_ROLE|SERVICE_KEY|PRIVATE|SECRET|INTERNAL_KEY|JWT|ENCRYPTION|PASSWORD|_TOKEN|ACCESS_KEY'
RE_TARGET, RE_ROOT = re.compile(r'^[a-z][a-z0-9-]{0,30}$'), re.compile(r'^/var/www/[A-Za-z0-9._/-]+$')
PREV_BASE = '/var/lib/nbci-deploy'


def is_kind(kind):
    return kind in KINDS


def layout(kind):
    if kind == 'nextjs':
        return {'copy': ['.next', 'package.json', 'package-lock.json'], 'optional': ['public', '.env.local'] + list(NEXT_CONFIGS),
                'skip_next': ['cache', 'standalone'], 'prod_deps': True,
                'must_exist': ['.next/BUILD_ID', 'package.json', 'package-lock.json', 'node_modules'],
                'excludes': NEXT_EXCLUDES + ['P ' + p for p in NEXT_PROTECT]}
    if kind == 'nextjs-standalone':
        return {'copy': [], 'optional': ['public', '.env.local'], 'standalone': True, 'prod_deps': False,
                'must_exist': ['server.js', '.next/static', '.next/BUILD_ID'],
                'excludes': NEXT_EXCLUDES + ['P ' + p for p in NEXT_PROTECT]}
    if kind == 'vite-shell':     # artifact/<target>/ = that target's dist contents; staged per target by stage_target
        return {'copy': [], 'per_target': True, 'prod_deps': False, 'must_exist': [], 'excludes': []}
    raise ValueError('unknown kind %r' % kind)


def _copy(s, t, ignore=None):
    if os.path.isdir(s):
        shutil.copytree(s, t, ignore=ignore, dirs_exist_ok=True, symlinks=True)
    else:
        os.makedirs(os.path.dirname(t) or '.', exist_ok=True)
        shutil.copy2(s, t)


def stage(kind, src, out, run=subprocess.run):
    """Build the artifact tree on the runner. Raises when the build output is missing (nothing half-staged ships)."""
    lay = layout(kind)
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out)
    if lay.get('standalone'):
        sa = os.path.join(src, '.next', 'standalone')
        if not os.path.isdir(sa):
            raise SystemExit('.next/standalone missing: next.config must set output: "standalone" for kind nextjs-standalone')
        _copy(sa, out)
        _copy(os.path.join(src, '.next', 'static'), os.path.join(out, '.next', 'static'))
    for name in lay['copy']:
        s = os.path.join(src, name)
        skip = lay.get('skip_next') if name == '.next' else None
        _copy(s, os.path.join(out, name), ignore=(lambda d, names: [n for n in names if d == s and n in skip]) if skip else None)
    for name in lay['optional']:
        if os.path.exists(os.path.join(src, name)):
            _copy(os.path.join(src, name), os.path.join(out, name))
    if lay['prod_deps']:     # clean prod-only install inside the artifact dir, on the runner (rule 0: no npm on the VM)
        run(['npm', 'ci', '--omit=dev', '--legacy-peer-deps', '--no-audit', '--no-fund'], cwd=out, check=True)
    return out


def verify(kind, out):
    return [m for m in layout(kind)['must_exist'] if not os.path.exists(os.path.join(out, m))]


def rsync_filters(entries):
    """Policy/layout exclude list -> rsync args. 'P pat' protects from --delete (underscore form: no shell space)."""
    return ' '.join('--filter=P_' + x[2:] if x.startswith('P ') else '--exclude=' + x for x in entries)


def resolve_host(cfg, branch):
    """Adds server_ip_secret / ssh_key_secret to a resolved config (any kind). Refuses names outside the allowlists."""
    host = cfg.get('target_host_secret') or DEFAULT_HOST_SECRET[branch]
    key = cfg.get('ssh_key_secret', '')
    if host not in HOST_SECRETS:
        raise SystemExit('%s@%s: target_host_secret %r not in %s' % (cfg.get('repo'), branch, host, HOST_SECRETS))
    if key not in SSH_KEY_SECRETS:
        raise SystemExit('%s@%s: ssh_key_secret %r not in %s' % (cfg.get('repo'), branch, key, SSH_KEY_SECRETS))
    allowed = BRANCH_HOSTS.get(branch, {})
    if host not in allowed:
        raise SystemExit('%s@%s: target_host_secret %r is not allowed on %s (allowed: %s)'
                         % (cfg.get('repo'), branch, host, branch, sorted(allowed)))
    if key not in allowed[host]:
        raise SystemExit('%s@%s: ssh_key_secret %r is not allowed with %s on %s (allowed: %s)'
                         % (cfg.get('repo'), branch, key, host, branch, list(allowed[host])))
    cfg['server_ip_secret'], cfg['ssh_key_secret'] = host, key
    return cfg


def _env_pairs(text, where):
    out = []
    for line in str(text or '').splitlines():
        if '=' not in line:
            continue
        k, v = line.split('=', 1)
        k = k.strip()
        if not re.match(r'^VITE_[A-Z0-9_]+$', k) or re.search(SERVER_SECRET_RE, k):
            raise SystemExit('%s: %r is not a public VITE_* build value' % (where, k))
        out.append((k, v))
    return out


def _resolve_shell(cfg, branch):
    """vite-shell: validate the branch's targets; each gets a snapshot dir outside every web root. cf_purge_urls = 'all'
    when any target purges all (one zone), else the targets' URLs; main only, like the old prod workflow."""
    tg, where = cfg.get('targets'), '%s@%s' % (cfg.get('repo'), branch)
    if not isinstance(tg, list) or not tg:
        raise SystemExit('%s: kind vite-shell needs a non-empty targets list' % where)
    seen, out = set(), []
    for t in tg:
        n, root = t.get('name', ''), t.get('nginx_root', '')
        if not RE_TARGET.match(n) or n in seen:
            raise SystemExit('%s: bad or duplicate target name %r' % (where, n))
        if not RE_ROOT.match(root) or '..' in root:
            raise SystemExit('%s: target %s nginx_root must be a plain /var/www/... path' % (where, n))
        if branch != 'main' and 'neonbee.app' in root:
            raise SystemExit('%s: target %s points at a production web root' % (where, n))
        _env_pairs(t.get('vite_env', ''), '%s target %s' % (where, n))
        seen.add(n)
        out.append(dict(t, prev_dir='%s/%s-%s-%s-prev' % (PREV_BASE, cfg['repo'], branch, n), cf_purge_urls=t.get('cf_purge_urls', '')))
    cfg['targets'] = out
    cfg['target_dir'] = out[0]['nginx_root']
    urls = [t['cf_purge_urls'] for t in out if t['cf_purge_urls']] if branch == 'main' else []
    cfg['cf_purge_urls'] = 'all' if 'all' in urls else ','.join(urls)
    return cfg


def resolve_kind(cfg, branch, remote_dir):
    """Next.js: a pm2 app in service_dir (dev remapped under /github/neonbee-dev like the old workflow). vite-shell: targets."""
    if cfg['kind'] == 'vite-shell':
        return _resolve_shell(cfg, branch)
    for k in ('service_name', 'service_dir', 'port'):
        if k not in cfg:
            raise SystemExit('%s@%s: kind %s needs %s' % (cfg.get('repo'), branch, cfg['kind'], k))
    cfg['target_dir'] = remote_dir(cfg['service_dir'], branch)
    cfg.setdefault('pm2_name', '%s-%s' % (cfg['service_name'], {'develop': 'dev', 'qa': 'staging'}.get(branch, 'prod')))
    cfg.setdefault('health_path', '/')
    cfg.setdefault('pm2_instances', 2 if cfg['kind'] == 'nextjs-standalone' else 1)
    cfg.setdefault('next_env', '')
    return cfg


def next_env(cfg, environ):
    """.env.local for the build: policy next_env lines, then the public Supabase values (dev falls back to prod's, as
    the old workflow did). Empty values are dropped (old: sed '/=$/d')."""
    lines = [l for l in str(cfg.get('next_env', '')).splitlines() if '=' in l]
    for k in PUBLIC_BUILD_VARS:
        lines.append('%s=%s' % (k, environ.get('NB_PUB_' + k, '')))
    return '\n'.join(l for l in lines if not l.endswith('=')) + '\n'


def vite_public_env(branch, environ):
    """(fetch job) KEY=value lines of the branch's public build values from env NB_PUB_<KEY>; empty values dropped."""
    lines = []
    for k in PUBLIC_VITE_VARS[branch]:
        v = environ.get('NB_PUB_' + k, '')
        if '\n' in v or '\r' in v:
            raise SystemExit('public value %s holds a newline: refused' % k)
        if v:
            lines.append('%s=%s' % (k, v))
    return ''.join(l + '\n' for l in lines)


def _target(cfg, name):
    t = next((t for t in cfg.get('targets', []) if t['name'] == name), None)
    if t is None:
        raise SystemExit('unknown target %r' % (name,))
    return t


def vite_build_env(cfg, public_text, target=None):
    """[(key, value)] exported before `vite build`: branch defaults < policy vite_env < public values (last wins, first
    position kept). vite-shell needs the target name; its vite_env is the target's."""
    if cfg['kind'] == 'vite-shell':
        if not target:
            raise SystemExit('vite-shell build env needs a target name')
        vite_env = _target(cfg, target).get('vite_env', '')
    else:
        vite_env = cfg.get('vite_env', '')
    allowed = set(PUBLIC_VITE_VARS[cfg['branch']])
    pub = []
    for k, v in _env_pairs(public_text, 'public build values'):
        if k not in allowed:
            raise SystemExit('public build value %s is not allowed on %s' % (k, cfg['branch']))
        pub.append((k, v))
    final = {}
    for k, v in list(VITE_DEFAULTS[cfg['branch']]) + _env_pairs(vite_env, '%s vite_env' % cfg.get('repo')) + pub:
        final[k] = v
    return [(k, v) for k, v in final.items() if v != '']


def stage_target(name, src, out):
    """Copy src/dist (one target's build) to out/<name>; a missing dist raises (nothing half-staged ships)."""
    if not RE_TARGET.match(name):
        raise SystemExit('bad target name %r' % (name,))
    d, t = os.path.join(src, 'dist'), os.path.join(out, name)
    if not os.path.isdir(d):
        raise SystemExit('dist missing after the %s build' % name)
    if os.path.exists(t):
        shutil.rmtree(t)
    shutil.copytree(d, t, symlinks=True)
    return t


def verify_targets(cfg, out):
    """Missing '<target>/index.html' paths (empty list = every target is staged)."""
    return [m for m in ('%s/index.html' % t['name'] for t in cfg['targets']) if not os.path.isfile(os.path.join(out, m))]


def shell_activate_script(cfg, name):
    """Remote bash for one Shell target (run via `ssh root@VM bash -s` after the rsync): the bundle must be complete
    (index.html and every /assets/ file it references), then `nginx -t` and `nginx -s reload` (old flow). Exit 1 when not;
    the caller restores the target's snapshot. No npm on the VM, no remoteEntry check (the host exposes no remote)."""
    d = shlex.quote(_target(cfg, name)['nginx_root'])
    return '\n'.join([
        'set -e',
        'd=%s' % d,
        'test -s "$d/index.html" || { echo "index.html missing in $d"; exit 1; }',
        'for a in $(grep -oE \'(src|href)="[^"]*/assets/[^"?#]+\' "$d/index.html" | sed -E \'s#.*/assets/#assets/#\'); do',
        '  test -f "$d/$a" || { echo "index.html references $a but it is missing"; exit 1; }',
        'done',
        'nginx -t',
        'nginx -s reload',
        'echo "healthy: $d"', ''])


def activate_script(cfg):
    """Remote bash (run via `ssh root@VM bash -s`): restart the app under pm2 the way the old workflow did, then
    health-check. Exit 1 when unhealthy; the caller restores prev_dir. No npm on the VM."""
    q = shlex.quote
    d, name, port = q(cfg['target_dir']), q(cfg['pm2_name']), int(cfg['port'])
    if cfg['kind'] == 'nextjs-standalone':
        start = 'PORT=%d HOSTNAME=0.0.0.0 pm2 start server.js --name %s --instances %d --max-memory-restart 500M' % (
            port, name, int(cfg['pm2_instances']))
    else:
        host = ' --hostname 0.0.0.0' if cfg['branch'] == 'develop' else ''
        start = 'PORT=%d pm2 start npm --name %s -- start -- -p %d%s' % (port, name, port, host)
    return '\n'.join([
        'set -e',
        'cd %s' % d,
        'export NVM_DIR="$HOME/.nvm"; [ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"',
        "find .next/static/chunks -type f -mtime +%d -delete 2>/dev/null || true" % CHUNK_MAX_AGE_DAYS,
        'pm2 delete %s 2>/dev/null || true' % name,
        start,
        'pm2 save',
        'for i in $(seq 1 15); do curl -fsS %s >/dev/null 2>&1 && { echo healthy; exit 0; }; sleep 2; done' % q(
            'http://127.0.0.1:%d%s' % (port, cfg['health_path'])),
        'pm2 logs %s --lines 50 --nostream || true' % name,
        'exit 1', ''])


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
    cfg = json.loads(os.environ.get('CFG') or '{}')
    if cmd == 'next-env':
        sys.stdout.write(next_env(cfg, os.environ))
    elif cmd == 'activate-script':
        sys.stdout.write(activate_script(cfg))
    elif cmd == 'vite-public-env':          # fetch job: branch from env IN_BRANCH
        sys.stdout.write(vite_public_env(os.environ['IN_BRANCH'], os.environ))
    elif cmd == 'vite-exports':             # vite-exports PUBLIC_FILE [TARGET]
        pub = open(argv[2]).read() if os.path.exists(argv[2]) else ''
        for k, v in vite_build_env(cfg, pub, argv[3] if len(argv) > 3 else None):
            print('export %s=%s' % (k, shlex.quote(v)))
    elif cmd == 'targets':
        print(' '.join(t['name'] for t in cfg['targets']))
    elif cmd == 'target-get':               # target-get NAME KEY
        print(_target(cfg, argv[2]).get(argv[3], ''))
    elif cmd == 'stage-target':             # stage-target NAME SRC OUT
        print(stage_target(argv[2], argv[3], argv[4]))
    elif cmd == 'verify-targets':           # verify-targets OUT
        miss = verify_targets(cfg, argv[2])
        if miss:
            print('artifact incomplete, missing: %s' % ', '.join(miss), file=sys.stderr)
            return 1
    elif cmd == 'shell-activate-script':    # shell-activate-script NAME
        sys.stdout.write(shell_activate_script(cfg, argv[2]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

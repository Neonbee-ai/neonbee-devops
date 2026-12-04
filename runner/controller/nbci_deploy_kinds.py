#!/usr/bin/env python3
"""Central deploy: kinds beyond backend / vite-mfe, and the per-service target VM (Pulse b4a3b772).

Kept apart from nbci_deploy.py so the core module only carries small hooks. Pure functions, tested in
tests/test_nbci_deploy_kinds.py. CLI (used by .github/workflows/deploy.yml, reads the resolved config from env CFG):
  next-env                 -> the .env.local lines for a Next.js build (policy next_env + public build values from env)
  activate-script          -> the remote bash script that (re)starts the Next.js app under pm2 and health-checks it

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
Only names in the allowlists below resolve, so a policy typo fails in `route`, not as an empty IP in `deploy`."""
import json, os, shlex, shutil, subprocess, sys

KINDS = ('nextjs', 'nextjs-standalone')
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


def resolve_kind(cfg, branch, remote_dir):
    """Next.js: a pm2 app in service_dir (dev remapped under /github/neonbee-dev like the old workflow)."""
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
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

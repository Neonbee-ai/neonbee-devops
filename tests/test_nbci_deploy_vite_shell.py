"""BDD tests: central deploy kind vite-shell (so360-shell-fe, the Module Federation host) and the central frontend
build values (public VITE_* per branch) for vite-mfe and vite-shell (Pulse b4a3b772). One scenario per test. No network.

Parity sources: so360-shell-fe .github/workflows/deploy.yml + deploy-prod.yml (callers), neonbee-deploy-vite-mfe.yml
(develop/qa build: VITE_BASE_URL, VITE_SO360_CORE_API default, VITE_SUPABASE_URL/ANON_KEY (dev falls back to prod),
VITE_ENVIRONMENT=cloud, then the caller's vite_env_<env>) and neonbee-deploy-prod.yml (main build: caller vite_env, then
VITE_SUPABASE_URL/ANON_KEY, VITE_VAPID_PUBLIC_KEY and 7 VITE_FIREBASE_* web-config values)."""
import copy, json, os, re, shutil, subprocess, sys, tempfile, unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CTL = os.path.join(ROOT, 'runner', 'controller')
sys.path.insert(0, CTL)
import nbci_deploy as D  # noqa: E402
import nbci_deploy_kinds as K  # noqa: E402

SHELL = 'so360-shell-fe'
POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SHIPPED = copy.deepcopy(POLICY)
# main's tests keep the shell out of ci/policy.json (central_planned is fixed at 47, the shell listed as unsupported):
# its old-caller values live in a fixture until the owner pilots it.
POLICY['deploy']['services'].update(json.load(open(os.path.join(ROOT, 'tests', 'fixtures', 'deploy_vite_shell_service.json')))['services'])
GOLDEN = json.load(open(os.path.join(ROOT, 'tests', 'fixtures', 'central_pilot_build_golden_main.json')))
WF = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))
WF_TEXT = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
FE_PILOTS = ['so360-help-fe', 'so360-platform-help-fe', 'so360-insight-fe', 'so360-timesheet-fe', 'so360-signal-fe']
FIREBASE = ['VITE_FIREBASE_API_KEY', 'VITE_FIREBASE_AUTH_DOMAIN', 'VITE_FIREBASE_PROJECT_ID', 'VITE_FIREBASE_STORAGE_BUCKET',
            'VITE_FIREBASE_MESSAGING_SENDER_ID', 'VITE_FIREBASE_APP_ID', 'VITE_FIREBASE_VAPID_KEY']
# what the fetch job sees from the secrets (fake values): dev and prod Supabase differ so the branch choice is visible
FETCH_ENV = dict({'NB_PUB_VITE_SUPABASE_URL': 'https://dev.supabase.co', 'NB_PUB_VITE_SUPABASE_ANON_KEY': 'anon-dev',
                  'NB_PUB_VITE_VAPID_PUBLIC_KEY': 'vapid-pub'}, **{'NB_PUB_' + k: k.lower() for k in FIREBASE})


def piloted(repo, policy=POLICY):
    p = copy.deepcopy(policy)
    p['deploy']['central_pilot'] = [repo]
    p['deploy']['central_branches'] = ['develop', 'qa', 'main']      # qa is modelled (never dispatched): resolve it like the others
    return p


def res(repo, branch, policy=POLICY):
    return D.resolve(repo, branch, piloted(repo, policy))


def build_env(cfg, environ, target=None):
    return dict(K.vite_build_env(cfg, K.vite_public_env(cfg['branch'], environ), target))


def step(job, prefix):
    return next(s for s in WF['jobs'][job]['steps'] if str(s.get('name', '')).startswith(prefix))


def names(job):
    return [str(s.get('name', '')) for s in WF['jobs'][job]['steps']]


# ── A. the shell kind config resolves ─────────────────────────────────────────────────────────────────
class ShellKindResolves(unittest.TestCase):
    def test_given_the_shell_on_develop_when_resolved_then_it_is_one_dashboard_target_on_the_dev_vm(self):
        c = res(SHELL, 'develop')
        self.assertEqual((c['kind'], c['server_ip_secret'], c['ssh_key_secret']), ('vite-shell', 'SERVER_IP', ''))
        self.assertEqual([(t['name'], t['nginx_root']) for t in c['targets']], [('dashboard', '/var/www/dev.shell.skyoffice360.com/html')])
        self.assertEqual(c['cf_purge_urls'], '')

    def test_given_the_shell_on_qa_when_resolved_then_it_is_the_staging_root_on_the_dev_vm(self):
        c = res(SHELL, 'qa')
        self.assertEqual([(t['name'], t['nginx_root']) for t in c['targets']], [('dashboard', '/var/www/staging.shell.skyoffice360.com/html')])
        self.assertEqual(c['server_ip_secret'], 'SERVER_IP')

    def test_given_the_shell_on_main_when_resolved_then_dashboard_and_tools_ship_from_one_sha_to_prod(self):
        c = res(SHELL, 'main')
        self.assertEqual([(t['name'], t['nginx_root']) for t in c['targets']],
                         [('dashboard', '/var/www/dashboard.neonbee.app/html'), ('tools', '/var/www/tools.neonbee.app/html')])
        self.assertEqual(c['server_ip_secret'], 'PROD_SERVER_IP')

    def test_given_the_tools_target_when_resolved_then_its_build_is_the_tools_flavour(self):
        t = res(SHELL, 'main')['targets'][1]
        self.assertIn('VITE_APP_FLAVOR=tools', t['vite_env'].splitlines())
        self.assertIn('VITE_PLATFORM_URL=https://dashboard.neonbee.app', t['vite_env'].splitlines())

    def test_given_the_shell_on_main_when_resolved_then_the_cloudflare_purge_is_everything(self):
        self.assertEqual(res(SHELL, 'main')['cf_purge_urls'], 'all')     # dashboard 'all' covers the tools URLs too

    def test_given_any_shell_target_when_resolved_then_its_rollback_snapshot_is_outside_every_web_root(self):
        for b in ('develop', 'qa', 'main'):
            for t in res(SHELL, b)['targets']:
                self.assertEqual(t['prev_dir'], '/var/lib/nbci-deploy/%s-%s-%s-prev' % (SHELL, b, t['name']))

    def test_given_the_shell_when_resolved_then_it_never_uses_the_sibling_package_checkout(self):
        for b in ('develop', 'main'):
            self.assertFalse(res(SHELL, b).get('needs_shell_packages'))

    def test_given_a_shell_without_targets_when_resolved_then_it_is_refused(self):
        p = piloted(SHELL)
        p['deploy']['services'][SHELL]['develop']['targets'] = []
        with self.assertRaises(SystemExit):
            D.resolve(SHELL, 'develop', p)

    def test_given_two_targets_with_one_name_when_resolved_then_it_is_refused(self):
        p = piloted(SHELL)
        p['deploy']['services'][SHELL]['main']['targets'][1]['name'] = 'dashboard'
        with self.assertRaises(SystemExit):
            D.resolve(SHELL, 'main', p)

    def test_given_a_prod_web_root_on_develop_when_resolved_then_it_is_refused(self):
        p = piloted(SHELL)
        p['deploy']['services'][SHELL]['develop']['targets'][0]['nginx_root'] = '/var/www/dashboard.neonbee.app/html'
        with self.assertRaises(SystemExit):
            D.resolve(SHELL, 'develop', p)

    def test_given_a_prod_host_secret_on_develop_when_resolved_then_the_branch_vm_rule_refuses_it(self):
        p = piloted(SHELL)
        p['deploy']['services'][SHELL]['develop']['target_host_secret'] = 'PROD_SERVER_IP'
        with self.assertRaises(SystemExit):
            D.resolve(SHELL, 'develop', p)

    def test_given_a_server_secret_name_in_a_target_vite_env_when_resolved_then_it_is_refused(self):
        p = piloted(SHELL)
        p['deploy']['services'][SHELL]['main']['targets'][0]['vite_env'] += '\nVITE_SUPABASE_SERVICE_ROLE_KEY=x'
        with self.assertRaises(SystemExit):
            D.resolve(SHELL, 'main', p)

    def test_given_the_shipped_policy_then_the_shell_is_not_piloted_planned_or_live(self):
        d = SHIPPED['deploy']
        self.assertNotIn(SHELL, d['services'])
        self.assertNotIn(SHELL, d['central_pilot'] + d['central_planned'] + d['live_repos'])
        self.assertIsNone(D.plan({'_repo': SHELL, 'ref': 'refs/heads/develop', 'after': 'a' * 40}, SHIPPED))


# ── B. build values per branch ────────────────────────────────────────────────────────────────────────
class BuildValuesPerBranch(unittest.TestCase):
    def test_given_a_develop_build_when_the_env_is_made_then_it_gets_the_dev_supabase_values(self):
        e = build_env(res('so360-help-fe', 'develop'), FETCH_ENV)
        self.assertEqual((e['VITE_SUPABASE_URL'], e['VITE_SUPABASE_ANON_KEY']), ('https://dev.supabase.co', 'anon-dev'))

    def test_given_a_develop_build_when_the_env_is_made_then_the_old_dev_defaults_apply(self):
        e = build_env(res('so360-help-fe', 'develop'), FETCH_ENV)
        self.assertEqual((e['VITE_ENVIRONMENT'], e['VITE_SO360_CORE_API']), ('cloud', 'https://dev-api.skyoffice360.com/core'))

    def test_given_a_qa_build_when_the_env_is_made_then_it_gets_the_dev_values_like_develop(self):
        e = build_env(res('so360-help-fe', 'qa'), FETCH_ENV)
        self.assertEqual((e['VITE_SUPABASE_URL'], e['VITE_ENVIRONMENT']), ('https://dev.supabase.co', 'cloud'))
        self.assertEqual(e['VITE_SO360_CORE_API'], 'https://staging.api.skyoffice360.com/core')

    def test_given_a_develop_build_when_the_env_is_made_then_no_firebase_or_vapid_value_is_added(self):
        e = build_env(res('so360-help-fe', 'develop'), FETCH_ENV)
        self.assertFalse([k for k in e if k.startswith('VITE_FIREBASE_') or k == 'VITE_VAPID_PUBLIC_KEY'])    # old dev never set them

    def test_given_a_main_build_when_the_env_is_made_then_it_gets_the_prod_public_values(self):
        e = build_env(res('so360-help-fe', 'main'), dict(FETCH_ENV, NB_PUB_VITE_SUPABASE_URL='https://prod.supabase.co'))
        self.assertEqual(e['VITE_SUPABASE_URL'], 'https://prod.supabase.co')
        self.assertEqual([k for k in FIREBASE + ['VITE_VAPID_PUBLIC_KEY'] if k in e], FIREBASE + ['VITE_VAPID_PUBLIC_KEY'])

    def test_given_a_main_build_when_the_env_is_made_then_no_dev_default_core_api_is_injected(self):
        e = build_env(res('so360-help-fe', 'main'), FETCH_ENV)
        self.assertNotIn('VITE_SO360_CORE_API', e)            # old prod workflow had no default; the caller vite_env decides

    def test_given_an_empty_public_value_when_the_env_is_made_then_the_key_is_dropped(self):
        e = build_env(res('so360-help-fe', 'main'), dict(FETCH_ENV, NB_PUB_VITE_FIREBASE_APP_ID=''))
        self.assertNotIn('VITE_FIREBASE_APP_ID', e)

    def test_given_a_public_value_with_a_newline_when_the_file_is_written_then_it_is_refused(self):
        with self.assertRaises(SystemExit):
            K.vite_public_env('main', dict(FETCH_ENV, NB_PUB_VITE_SUPABASE_URL='a\nVITE_X=1'))

    def test_given_the_fetch_step_then_develop_and_qa_read_the_dev_secret_with_prod_fallback(self):
        env = step('fetch', 'Vite build env')['env']
        for k in ('URL', 'ANON_KEY'):
            self.assertEqual(env['NB_PUB_VITE_SUPABASE_%s' % k], "${{ (env.IN_BRANCH == 'develop' || env.IN_BRANCH == 'qa') && "
                             "(secrets.SUPABASE_%s_DEV || secrets.SUPABASE_%s) || secrets.SUPABASE_%s }}" % (k, k, k))

    def test_given_the_fetch_step_then_firebase_and_vapid_are_read_on_main_only(self):
        env = step('fetch', 'Vite build env')['env']
        for k in FIREBASE + ['VITE_VAPID_PUBLIC_KEY']:
            self.assertEqual(env['NB_PUB_' + k], "${{ env.IN_BRANCH == 'main' && secrets.%s || '' }}" % k)

    def test_given_a_shell_target_when_the_env_is_made_then_its_own_vite_env_is_used(self):
        c = res(SHELL, 'main')
        self.assertEqual(build_env(c, FETCH_ENV, 'tools')['VITE_APP_FLAVOR'], 'tools')
        self.assertNotIn('VITE_APP_FLAVOR', build_env(c, FETCH_ENV, 'dashboard'))

    def test_given_a_shell_build_without_a_target_name_then_it_is_refused(self):
        with self.assertRaises(SystemExit):
            build_env(res(SHELL, 'main'), FETCH_ENV)

    def test_given_the_policy_vite_env_sets_a_default_key_then_the_service_value_wins(self):
        e = build_env(res('so360-insight-fe', 'develop'), FETCH_ENV)
        self.assertEqual(e['VITE_SO360_CORE_API'], 'https://dev-api.skyoffice360.com/core')
        c = res('so360-insight-fe', 'develop')
        c['vite_env'] += '\nVITE_ENVIRONMENT=custom'
        self.assertEqual(build_env(c, FETCH_ENV)['VITE_ENVIRONMENT'], 'custom')

    def test_given_the_exports_cli_then_every_line_is_a_quoted_export(self):
        f = tempfile.NamedTemporaryFile('w', delete=False, suffix='.env')
        f.write(K.vite_public_env('develop', FETCH_ENV))
        f.close()
        out = subprocess.run([sys.executable, os.path.join(CTL, 'nbci_deploy_kinds.py'), 'vite-exports', f.name],
                             env=dict(os.environ, CFG=json.dumps(res('so360-help-fe', 'develop'))), capture_output=True, text=True, check=True).stdout
        os.unlink(f.name)
        self.assertTrue(out.splitlines())
        self.assertTrue(all(l.startswith('export VITE_') for l in out.splitlines()), out)


# ── C. no secret reaches the build job ────────────────────────────────────────────────────────────────
class NoSecretInTheBuild(unittest.TestCase):
    def test_given_the_build_job_then_it_holds_no_secret_expression(self):
        self.assertNotIn('secrets.', yaml.safe_dump(WF['jobs']['build']))

    def test_given_the_public_values_then_they_are_written_in_fetch_before_the_archive(self):
        n = names('fetch')
        k = next(i for i, x in enumerate(n) if x.startswith('Vite build env'))
        self.assertLess(k, next(i for i, x in enumerate(n) if x.startswith('Archive the sources')))

    def test_given_the_fetch_vite_step_then_it_reads_only_public_browser_values(self):
        st = step('fetch', 'Vite build env')
        refs = set(re.findall(r'secrets\.([A-Z0-9_]+)', json.dumps(st['env'])))
        self.assertEqual(refs, {'SUPABASE_URL', 'SUPABASE_URL_DEV', 'SUPABASE_ANON_KEY', 'SUPABASE_ANON_KEY_DEV', 'VITE_VAPID_PUBLIC_KEY'} | set(FIREBASE))
        self.assertFalse([r for r in refs if re.search(K.SERVER_SECRET_RE, r)])
        self.assertNotIn('secrets', st['run'])

    def test_given_the_fetch_vite_step_then_it_runs_for_both_vite_kinds_only(self):
        cond = step('fetch', 'Vite build env')['if']
        self.assertIn("needs.route.outputs.kind == 'vite-mfe'", cond)
        self.assertIn("needs.route.outputs.kind == 'vite-shell'", cond)

    def test_given_the_central_workflow_then_it_has_no_whole_or_computed_secrets_lookup(self):
        self.assertNotIn('toJSON(secrets)', WF_TEXT)
        self.assertNotIn('secrets[', WF_TEXT)

    def test_given_any_deploy_step_env_then_each_secret_is_one_named_mapping(self):
        for job in WF['jobs'].values():
            for s in job.get('steps') or []:
                for k, v in (s.get('env') or {}).items():
                    if 'secrets.' in str(v) and not k.startswith('NB_PUB_'):
                        self.assertRegex(str(v), r'^\$\{\{ secrets\.[A-Z0-9_]+ \}\}$', (s.get('name'), k))


# ── D. the 10 pilots stay byte-identical except the intended new build values ───────────────────────
class PilotsUnchanged(unittest.TestCase):
    def test_given_the_ten_pilots_when_resolved_then_the_config_is_byte_identical_to_main(self):
        self.assertEqual(len(GOLDEN['resolved']), 10)
        for r, per in GOLDEN['resolved'].items():
            for b, want in per.items():
                got = D.resolve(r, b, SHIPPED)
                if b == 'main':     # main-only HA standby / S3 release plan keys (qa/main dry-run path); everything else unchanged
                    got = {k: v for k, v in got.items() if k not in ('ha_host_secret', 'release_bucket_var', 'ha_probe')}
                self.assertEqual(json.dumps(got, sort_keys=True), json.dumps(want, sort_keys=True), (r, b))

    def test_given_the_five_fe_pilots_on_develop_then_only_supabase_environment_and_default_core_api_are_added(self):
        for r in FE_PILOTS:
            old = dict(GOLDEN['vite_exports'][r]['develop'])
            new = build_env(D.resolve(r, 'develop', SHIPPED), FETCH_ENV)
            self.assertEqual({k: v for k, v in new.items() if k in old}, old, r)             # every old value kept as is
            want = {'VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY', 'VITE_ENVIRONMENT'}
            if r in ('so360-help-fe', 'so360-platform-help-fe'):
                want.add('VITE_SO360_CORE_API')                                              # their vite_env_dev relied on the default
            self.assertEqual(set(new) - set(old), want, r)

    def test_given_the_five_fe_pilots_on_main_then_only_the_prod_supabase_vapid_and_firebase_values_are_added(self):
        for r in FE_PILOTS:
            old = dict(GOLDEN['vite_exports'][r]['main'])
            new = build_env(D.resolve(r, 'main', SHIPPED), FETCH_ENV)
            self.assertEqual({k: v for k, v in new.items() if k in old}, old, r)
            self.assertEqual(set(new) - set(old), {'VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY', 'VITE_VAPID_PUBLIC_KEY'} | set(FIREBASE), r)

    def test_given_the_backend_pilots_then_no_vite_build_env_step_touches_them(self):
        cond = step('build', 'Install and build').get('if', '')
        self.assertIn("env.KIND != 'vite-shell'", cond)
        self.assertIn("[ \"$KIND\" = \"vite-mfe\" ]", step('build', 'Install and build')['run'])


# ── workflow wiring for the shell ─────────────────────────────────────────────────────────────────────
class ShellWiring(unittest.TestCase):
    def test_given_a_shell_build_then_it_builds_the_in_repo_packages_and_fails_on_design_system(self):
        run = step('build', 'Install and build the Shell')['run']
        self.assertIn('packages/$p', run)
        self.assertIn('@so360/design-system build failed', run)
        self.assertNotIn('so360-shell-fe/packages', run)        # never the sibling checkout

    def test_given_a_shell_build_then_each_target_is_built_staged_and_verified(self):
        run = step('build', 'Install and build the Shell')['run']
        for s in ('targets', 'vite-exports .nb-vite-public.env', 'npm run build', 'stage-target', 'verify-targets', 'artifact.tgz'):
            self.assertIn(s, run)

    def test_given_a_shell_build_then_the_generic_stage_step_is_skipped(self):
        self.assertIn("env.KIND != 'vite-shell'", step('build', 'Stage the artifact')['if'])

    def test_given_a_shell_deploy_then_the_generic_rsync_step_is_skipped(self):
        self.assertIn("needs.route.outputs.kind != 'vite-shell'", step('deploy', 'rsync the artifact')['if'])

    def test_given_a_shell_deploy_then_it_ships_before_the_cloudflare_purge_and_nextjs_activation_stays_last(self):
        n = names('deploy')
        k = next(i for i, x in enumerate(n) if x.startswith('Ship the Shell'))
        self.assertLess(k, next(i for i, x in enumerate(n) if x.startswith('Purge the Cloudflare cache')))
        self.assertTrue(n[-1].startswith('Activate the Next.js app'))

    def test_given_a_shell_deploy_then_it_is_dry_run_unless_live_and_restores_on_failure(self):
        st = step('deploy', 'Ship the Shell')
        self.assertEqual(st['if'], "${{ needs.route.outputs.kind == 'vite-shell' }}")
        self.assertIn('--dry-run', st['run'])
        self.assertIn('rollback snapshot failed', st['run'])
        self.assertIn('RESTORE FAILED', st['run'])
        self.assertNotIn('secrets', st['run'])
        self.assertNotIn('env', st)

    def test_given_the_shell_on_main_then_the_cloudflare_purge_step_runs_for_it(self):
        self.assertIn("needs.route.outputs.kind == 'vite-shell'", step('deploy', 'Purge the Cloudflare cache')['if'])

    def test_given_the_fetch_token_then_the_shell_repo_is_not_listed_twice(self):
        tok = next(s for s in WF['jobs']['fetch']['steps'] if 'create-github-app-token' in str(s.get('uses', '')))
        self.assertIn("env.IN_REPO == 'so360-shell-fe'", tok['with']['repositories'])


class ShellActivation(unittest.TestCase):
    def test_given_a_target_then_activation_checks_the_bundle_then_tests_and_reloads_nginx(self):
        s = K.shell_activate_script(res(SHELL, 'main'), 'tools')
        self.assertIn("d=/var/www/tools.neonbee.app/html", s)
        self.assertLess(s.index('index.html'), s.index('nginx -t'))
        self.assertLess(s.index('nginx -t'), s.index('nginx -s reload'))

    def test_given_a_target_then_activation_runs_no_npm_and_no_remote_entry_check(self):
        s = K.shell_activate_script(res(SHELL, 'develop'), 'dashboard')
        self.assertNotIn('npm', s)
        self.assertNotIn('remoteEntry', s)       # the host consumes remotes, it exposes none

    def test_given_a_missing_asset_then_activation_fails(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, 'assets'))
        open(os.path.join(d, 'index.html'), 'w').write('<script type="module" src="/assets/index-abc.js"></script>'
                                                        '<link rel="stylesheet" href="/assets/index-abc.css">')
        open(os.path.join(d, 'assets', 'index-abc.js'), 'w').write('x')
        c = res(SHELL, 'develop')
        c['targets'][0]['nginx_root'] = d
        script = K.shell_activate_script(c, 'dashboard').replace('nginx -t', 'true').replace('nginx -s reload', 'true')
        r = subprocess.run(['bash', '-s'], input=script, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        open(os.path.join(d, 'assets', 'index-abc.css'), 'w').write('x')
        r = subprocess.run(['bash', '-s'], input=script, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        shutil.rmtree(d)

    def test_given_built_targets_then_staging_puts_each_dist_under_its_name_and_verify_needs_every_index(self):
        src, out = tempfile.mkdtemp(), tempfile.mkdtemp()
        c = res(SHELL, 'main')
        os.makedirs(os.path.join(src, 'dist', 'assets'))
        open(os.path.join(src, 'dist', 'index.html'), 'w').write('x')
        K.stage_target('dashboard', src, out)
        self.assertTrue(os.path.isfile(os.path.join(out, 'dashboard', 'index.html')))
        self.assertEqual(K.verify_targets(c, out), ['tools/index.html'])
        K.stage_target('tools', src, out)
        self.assertEqual(K.verify_targets(c, out), [])
        shutil.rmtree(src)
        shutil.rmtree(out)


if __name__ == '__main__':
    unittest.main()

"""BDD tests for central deploy kinds nextjs / nextjs-standalone and the per-service target VM (Pulse b4a3b772).
Parity values below are copied from the old caller workflows (each repo's deploy.yml / deploy-prod.yml). No network."""
import copy, json, os, subprocess, sys, tempfile, unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CTL = os.path.join(ROOT, 'runner', 'controller')
sys.path.insert(0, CTL)
import nbci_deploy as D  # noqa: E402
import nbci_deploy_kinds as K  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
# Seven of the 8 services are in ci/policy.json (deploy.services + central_planned, dry-run only). neonbee-website
# needs design first (develop host/key are its own repo secrets), so its old-caller values stay in the fixture.
SVC_FIXTURE = os.path.join(ROOT, 'tests', 'fixtures', 'deploy_nextjs_target_vm_services.json')
POLICY['deploy']['services'].update(json.load(open(SVC_FIXTURE))['services'])
NEXT = ['so360-command', 'so360-mobility-pwa', 'so360-partner-portal-fe', 'so360-storefront-web-fe', 'so360-tools-fe', 'neonbee-website']
OTHER_VM_BE = ['so360-command-be', 'so360-storefront-api']
NEW = NEXT + OTHER_VM_BE
# repo -> (develop port, main port, main pm2 name, main host secret, main extra ssh key, main kind)   [old callers]
PARITY = {
    'so360-command': (12034, 14034, 'command-prod', 'INTERNAL_TOOLS_VM', '', 'nextjs'),
    'so360-mobility-pwa': (6041, 8041, 'mobility-pwa-prod', 'PROD_SERVER_IP', '', 'nextjs-standalone'),
    'so360-partner-portal-fe': (6046, 8046, 'partner-portal-prod', 'PROD_SERVER_IP', '', 'nextjs'),
    'so360-storefront-web-fe': (6031, 8031, 'storefront-web-prod', 'STOREFRONT_PROD_IP', 'STOREFRONT_PROD_SSH_KEY', 'nextjs'),
    'so360-tools-fe': (6045, 8045, 'tools-prod', 'PROD_SERVER_IP', '', 'nextjs-standalone'),
    'neonbee-website': (6062, 6061, 'neonbee-website-prod', 'INTERNAL_TOOLS_VM', 'INTERNAL_TOOLS_SSH_KEY', 'nextjs'),
    'so360-command-be': (12035, 14035, 'command-be-prod', 'INTERNAL_TOOLS_VM', '', 'backend'),
    'so360-storefront-api': (6020, 8020, 'storefront-api-prod', 'STOREFRONT_PROD_IP', 'STOREFRONT_PROD_SSH_KEY', 'backend'),
}


def piloted(repo):
    p = copy.deepcopy(POLICY)
    p['deploy']['central_pilot'] = [repo]
    return p


def res(repo, branch):
    return D.resolve(repo, branch, piloted(repo))


class NewServicesStayUndispatched(unittest.TestCase):
    def test_given_the_shipped_policy_then_every_new_service_has_a_config_for_both_central_branches(self):
        for r in NEW:
            for b in ('develop', 'main'):
                self.assertIn(b, POLICY['deploy']['services'][r], (r, b))

    def test_given_the_shipped_policy_then_no_new_service_is_piloted_or_live(self):
        d = POLICY['deploy']
        for r in NEW:
            self.assertNotIn(r, d['central_pilot'])
            self.assertNotIn(r, d['live_repos'])
            self.assertNotIn(r, POLICY['gate']['central_pilot'])
            self.assertIsNone(D.plan({'_repo': r, 'ref': 'refs/heads/develop', 'after': 'a' * 40}, POLICY))

    def test_given_mode_live_but_the_repo_not_in_live_repos_then_it_stays_dry_run(self):
        p = piloted('so360-tools-fe')
        p['deploy']['mode'] = 'live'
        self.assertEqual(D.effective_mode(p, 'so360-tools-fe', 'develop'), 'dry-run')


class TargetVm(unittest.TestCase):
    def test_given_the_existing_pilots_then_the_target_stays_the_default_dev_and_prod_vm(self):
        for r in POLICY['deploy']['central_pilot']:
            self.assertEqual((D.resolve(r, 'develop', POLICY)['server_ip_secret'], D.resolve(r, 'develop', POLICY)['ssh_key_secret']), ('SERVER_IP', ''))
            self.assertEqual(D.resolve(r, 'main', POLICY)['server_ip_secret'], 'PROD_SERVER_IP')

    def test_given_each_new_service_then_main_targets_the_vm_the_old_target_vm_input_chose(self):
        for r, (_, _, _, host, key, _) in PARITY.items():
            c = res(r, 'main')
            self.assertEqual((c['server_ip_secret'], c['ssh_key_secret']), (host, key), r)

    def test_given_each_new_service_then_develop_targets_the_dev_vm(self):
        for r in NEW:
            self.assertEqual(res(r, 'develop')['server_ip_secret'], 'SERVER_IP', r)

    def test_given_an_unknown_host_secret_name_then_resolve_refuses_it(self):
        p = piloted('so360-command-be')
        p['deploy']['services']['so360-command-be']['main']['target_host_secret'] = 'INTERNAL_TOOLS_VN'
        with self.assertRaises(SystemExit):
            D.resolve('so360-command-be', 'main', p)

    def test_given_an_unknown_ssh_key_secret_name_then_resolve_refuses_it(self):
        p = piloted('so360-storefront-api')
        p['deploy']['services']['so360-storefront-api']['main']['ssh_key_secret'] = 'GITHUB_TOKEN'
        with self.assertRaises(SystemExit):
            D.resolve('so360-storefront-api', 'main', p)

    def test_given_a_backend_on_another_vm_then_its_prod_dir_and_pm2_name_match_the_old_workflow(self):
        c = res('so360-command-be', 'main')
        self.assertEqual((c['target_dir'], c['pm2_name'], c['port'], c['health_path']), ('/apps/neonbee/so360-command-be', 'command-be-prod', 14035, '/v1/health'))
        s = res('so360-storefront-api', 'main')
        self.assertEqual((s['target_dir'], s['pm2_name'], s['health_path']), ('/github/neonbee/so360-storefront-api', 'storefront-api-prod', '/api'))
        self.assertEqual(res('so360-storefront-api', 'develop')['health_path'], '/v1/storefront/health')


class BranchHostAllowList(unittest.TestCase):
    """Review of #247: develop/qa may only reach the dev/staging VM (SERVER_IP, no extra key); main only a prod VM
    (PROD_SERVER_IP / INTERNAL_TOOLS_VM / STOREFRONT_PROD_IP) with that VM's own key. Anything else is refused."""
    def pol(self, repo, **svc):
        p = copy.deepcopy(POLICY)
        p['deploy']['central_branches'] = ['develop', 'qa', 'main']
        p['deploy']['central_pilot'] = [repo]
        p['deploy']['services'][repo].update(svc)
        return p

    def test_given_a_service_level_prod_host_then_a_develop_deploy_is_refused(self):
        with self.assertRaises(SystemExit) as e:
            D.resolve('so360-tools-fe', 'develop', self.pol('so360-tools-fe', target_host_secret='STOREFRONT_PROD_IP'))
        self.assertIn('develop', str(e.exception))

    def test_given_a_service_level_prod_host_then_a_qa_deploy_is_refused(self):
        with self.assertRaises(SystemExit):
            D.resolve('so360-tools-fe', 'qa', self.pol('so360-tools-fe', target_host_secret='INTERNAL_TOOLS_VM'))

    def test_given_a_service_level_extra_key_then_a_develop_deploy_is_refused(self):
        with self.assertRaises(SystemExit):
            D.resolve('so360-tools-fe', 'develop', self.pol('so360-tools-fe', ssh_key_secret='STOREFRONT_PROD_SSH_KEY'))

    def test_given_main_pointed_at_the_dev_vm_then_it_is_refused(self):
        p = self.pol('so360-command-be')
        p['deploy']['services']['so360-command-be']['main']['target_host_secret'] = 'SERVER_IP'
        with self.assertRaises(SystemExit) as e:
            D.resolve('so360-command-be', 'main', p)
        self.assertIn('main', str(e.exception))

    def test_given_main_with_another_vms_key_then_it_is_refused(self):
        p = self.pol('so360-storefront-api')
        p['deploy']['services']['so360-storefront-api']['main']['ssh_key_secret'] = 'INTERNAL_TOOLS_SSH_KEY'
        with self.assertRaises(SystemExit):
            D.resolve('so360-storefront-api', 'main', p)
        p['deploy']['services']['so360-storefront-api']['main'].update(target_host_secret='PROD_SERVER_IP', ssh_key_secret='STOREFRONT_PROD_SSH_KEY')
        with self.assertRaises(SystemExit):
            D.resolve('so360-storefront-api', 'main', p)

    def test_given_the_valid_combinations_then_they_resolve(self):
        for host, key in (('PROD_SERVER_IP', ''), ('INTERNAL_TOOLS_VM', ''), ('INTERNAL_TOOLS_VM', 'INTERNAL_TOOLS_SSH_KEY'),
                          ('STOREFRONT_PROD_IP', ''), ('STOREFRONT_PROD_IP', 'STOREFRONT_PROD_SSH_KEY')):
            p = self.pol('so360-command-be')
            p['deploy']['services']['so360-command-be']['main'].update(target_host_secret=host, ssh_key_secret=key)
            c = D.resolve('so360-command-be', 'main', p)
            self.assertEqual((c['server_ip_secret'], c['ssh_key_secret']), (host, key))

    def test_given_every_service_of_every_kind_then_develop_and_qa_go_to_the_dev_vm_and_main_to_a_prod_vm(self):
        p = copy.deepcopy(POLICY)
        p['deploy']['central_branches'] = ['develop', 'qa', 'main']
        p['deploy']['central_pilot'] = sorted(p['deploy']['services'])
        kinds = set()
        for r, s in p['deploy']['services'].items():
            kinds.add(s['kind'])
            for b in ('develop', 'qa'):
                c = D.resolve(r, b, p)
                self.assertEqual((c['server_ip_secret'], c['ssh_key_secret']), ('SERVER_IP', ''), (r, b))
            self.assertIn(D.resolve(r, 'main', p)['server_ip_secret'], ('PROD_SERVER_IP', 'INTERNAL_TOOLS_VM', 'STOREFRONT_PROD_IP'), r)
        self.assertEqual(kinds, {'backend', 'vite-mfe', 'nextjs', 'vite-shell'})


class NextResolve(unittest.TestCase):
    def test_given_each_service_then_ports_pm2_names_and_kinds_match_the_old_callers(self):
        for r, (pd, pm, name, _, _, kind) in PARITY.items():
            dv, mn = res(r, 'develop'), res(r, 'main')
            self.assertEqual((dv['port'], mn['port'], mn['pm2_name'], mn['kind']), (pd, pm, name, kind), r)

    def test_given_a_nextjs_dev_deploy_then_the_dir_is_remapped_out_of_the_prod_tree_and_pm2_is_name_dev(self):
        c = res('so360-storefront-web-fe', 'develop')
        self.assertEqual((c['target_dir'], c['pm2_name'], c['kind']), ('/github/neonbee-dev/so360-storefront-web-fe', 'storefront-web-fe-dev', 'nextjs'))
        self.assertEqual(res('neonbee-website', 'develop')['target_dir'], '/var/www/neonbee-dev')

    def test_given_a_nextjs_service_missing_its_port_then_resolve_refuses_it(self):
        p = piloted('so360-tools-fe')
        del p['deploy']['services']['so360-tools-fe']['develop']['port']
        with self.assertRaises(SystemExit):
            D.resolve('so360-tools-fe', 'develop', p)

    def test_given_a_nextjs_kind_then_the_rollback_snapshot_is_a_sibling_of_the_app_dir(self):
        self.assertEqual(res('so360-tools-fe', 'main')['prev_dir'], '/github/neonbee/so360-tools-fe-prev')

    def test_given_a_nextjs_service_then_its_build_env_has_no_server_secret_names(self):
        for r in NEXT:
            for b in ('develop', 'main'):
                env = res(r, b)['next_env']
                for bad in ('SERVICE_ROLE', 'INTERNAL_KEY', 'OPS_KEY', 'JWT_SECRET', 'ENCRYPTION_KEY'):
                    self.assertNotIn(bad, env, (r, b))


class Layout(unittest.TestCase):
    def tree(self, standalone=False):
        src = tempfile.mkdtemp()
        for f in ('.next/BUILD_ID', '.next/server/app.js', '.next/static/chunks/a.js', '.next/cache/x', 'public/logo.svg',
                  'package.json', 'package-lock.json', 'next.config.mjs', '.env.local', 'src/page.tsx'):
            os.makedirs(os.path.dirname(os.path.join(src, f)), exist_ok=True)
            open(os.path.join(src, f), 'w').write('{}')
        if standalone:
            for f in ('.next/standalone/server.js', '.next/standalone/node_modules/next/index.js', '.next/standalone/.next/BUILD_ID'):
                os.makedirs(os.path.dirname(os.path.join(src, f)), exist_ok=True)
                open(os.path.join(src, f), 'w').write('x')
        return src

    def test_given_a_nextjs_build_then_the_artifact_has_build_output_and_prod_deps_installed_on_the_runner(self):
        src, out, calls = self.tree(), os.path.join(tempfile.mkdtemp(), 'a'), []
        K.stage('nextjs', src, out, run=lambda cmd, **kw: (calls.append((cmd, kw['cwd'])), os.makedirs(os.path.join(kw['cwd'], 'node_modules'))))
        self.assertEqual(calls[0][1], out)
        self.assertIn('--omit=dev', calls[0][0])
        for f in ('.next/BUILD_ID', '.next/static/chunks/a.js', 'public/logo.svg', 'next.config.mjs', '.env.local'):
            self.assertTrue(os.path.exists(os.path.join(out, f)), f)
        for f in ('.next/cache', 'src'):
            self.assertFalse(os.path.exists(os.path.join(out, f)), f)
        self.assertEqual(K.verify('nextjs', out), [])

    def test_given_a_nextjs_artifact_without_node_modules_then_verify_reports_it(self):
        out = os.path.join(tempfile.mkdtemp(), 'a')
        K.stage('nextjs', self.tree(), out, run=lambda *a, **k: None)
        self.assertEqual(K.verify('nextjs', out), ['node_modules'])

    def test_given_a_standalone_build_then_server_js_sits_at_the_root_with_static_and_no_npm_runs(self):
        out = os.path.join(tempfile.mkdtemp(), 'a')
        K.stage('nextjs-standalone', self.tree(True), out, run=lambda *a, **k: self.fail('npm must not run'))
        for f in ('server.js', 'node_modules/next/index.js', '.next/static/chunks/a.js', 'public/logo.svg'):
            self.assertTrue(os.path.exists(os.path.join(out, f)), f)
        self.assertEqual(D.verify('nextjs-standalone', out), [])

    def test_given_standalone_kind_but_no_standalone_output_then_staging_stops(self):
        with self.assertRaises(SystemExit):
            K.stage('nextjs-standalone', self.tree(), os.path.join(tempfile.mkdtemp(), 'a'))

    def test_given_the_core_module_then_it_delegates_the_new_kinds(self):
        self.assertEqual(D.layout('nextjs'), K.layout('nextjs'))
        with self.assertRaises(ValueError):
            D.layout('docker')

    def test_given_the_backend_excludes_then_the_rendered_rsync_args_are_unchanged(self):
        self.assertEqual(K.rsync_filters(D.BE_EXCLUDES), ' '.join('--exclude=' + x for x in D.BE_EXCLUDES))

    def test_given_nextjs_excludes_then_the_vm_env_is_excluded_and_old_chunks_are_protected_not_deleted(self):
        args = K.rsync_filters(D.layout('nextjs')['excludes']).split()
        self.assertIn('--exclude=.env', args)
        self.assertIn('--filter=P_/.next/static/**', args)
        self.assertNotIn('--exclude=.env.local', args)       # built on the runner, shipped like the old dev flow

    def test_given_the_cli_then_get_excludes_renders_the_filters(self):
        cfg = json.dumps(res('so360-tools-fe', 'develop'))
        out = subprocess.run([sys.executable, os.path.join(CTL, 'nbci_deploy.py'), 'get', 'excludes'], env=dict(os.environ, CFG=cfg),
                             capture_output=True, text=True, check=True).stdout
        self.assertIn('--filter=P_/.next/static/**', out)


class EnvAndActivation(unittest.TestCase):
    def test_given_next_env_and_public_values_then_env_local_has_both_and_drops_empty_lines(self):
        cfg = {'next_env': 'A=1\nEMPTY=\nnot a line'}
        out = K.next_env(cfg, {'NB_PUB_NEXT_PUBLIC_SUPABASE_URL': 'https://x.supabase.co'})
        self.assertEqual(out, 'A=1\nNEXT_PUBLIC_SUPABASE_URL=https://x.supabase.co\n')

    def test_given_a_dev_nextjs_app_then_it_starts_like_the_old_workflow_without_npm_install(self):
        s = K.activate_script(res('so360-storefront-web-fe', 'develop'))
        self.assertIn("PORT=6031 pm2 start npm --name storefront-web-fe-dev -- start -- -p 6031 --hostname 0.0.0.0", s)
        self.assertIn('cd /github/neonbee-dev/so360-storefront-web-fe', s)
        self.assertNotIn('npm install', s)
        self.assertNotIn('npm ci', s)

    def test_given_a_prod_standalone_app_then_server_js_runs_with_two_instances(self):
        s = K.activate_script(res('so360-tools-fe', 'main'))
        self.assertIn('PORT=8045 HOSTNAME=0.0.0.0 pm2 start server.js --name tools-prod --instances 2 --max-memory-restart 500M', s)

    def test_given_command_prod_then_the_health_check_uses_its_api_health_path_and_unhealthy_exits_1(self):
        s = K.activate_script(res('so360-command', 'main'))
        self.assertIn('http://127.0.0.1:14034/api/health', s)
        self.assertTrue(s.rstrip().endswith('exit 1'))
        self.assertIn('-mtime +7 -delete', s)

    def test_given_the_cli_then_activate_script_reads_the_resolved_config(self):
        cfg = json.dumps(res('so360-partner-portal-fe', 'main'))
        out = subprocess.run([sys.executable, os.path.join(CTL, 'nbci_deploy_kinds.py'), 'activate-script'], env=dict(os.environ, CFG=cfg),
                             capture_output=True, text=True, check=True).stdout
        self.assertIn('pm2 start npm --name partner-portal-prod -- start -- -p 8046\n', out)


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))
        cls.deploy = cls.wf['jobs']['deploy']['steps']
        cls.build = cls.wf['jobs']['build']['steps']

    def test_given_every_deploy_step_with_a_server_ip_then_it_comes_from_the_resolved_secret_name(self):
        # main #250: no dynamic secrets[...] lookup; each allowed host is mapped by name and the step picks NBS_<server_ip_secret>
        self.assertEqual([s.get('name') for s in self.deploy if 'SERVER_IP' in (s.get('env') or {})], [])
        names = [s.get('name', '') for s in self.deploy]
        k = next(i for i, n in enumerate(names) if n.startswith('Target VM'))
        self.assertLess(k, next(i for i, n in enumerate(names) if n.startswith('SSH probe')))
        st = self.deploy[k]
        self.assertEqual(st['env'], {'NBS_%s' % n: '${{ secrets.%s }}' % n for n in K.HOST_SECRETS})
        self.assertIn('server_ip_secret', st['run'])
        self.assertIn('GITHUB_ENV', st['run'])
        self.assertNotIn('secrets', st['run'])
        wf = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertNotIn('secrets[', wf)

    def test_given_a_per_service_ssh_key_then_it_is_loaded_after_the_agent_and_before_the_probe(self):
        names = [s.get('name', '') for s in self.deploy]
        k = next(i for i, n in enumerate(names) if n.startswith('SSH agent - per-service'))
        self.assertLess(names.index('SSH agent'), k)
        self.assertLess(k, next(i for i, n in enumerate(names) if n.startswith('SSH probe')))
        st = self.deploy[k]
        self.assertIn("ssh_key_secret != ''", st['if'])
        self.assertEqual(st['env'], {'NBS_%s' % n: '${{ secrets.%s }}' % n for n in K.SSH_KEY_SECRETS if n})
        self.assertNotIn('secrets', st['run'])

    def test_given_the_fetch_job_then_only_public_supabase_values_reach_the_nextjs_env_step(self):
        fetch = self.wf['jobs']['fetch']['steps']
        st = next(s for s in fetch if str(s.get('name', '')).startswith('Next.js build env'))
        self.assertIn("startsWith(needs.route.outputs.kind, 'nextjs')", st['if'])
        refs = set()
        for v in st['env'].values():
            refs |= {t.split('.', 1)[1].rstrip(')} ') for t in str(v).replace('(', ' ').split() if t.startswith('secrets.')}
        self.assertEqual(refs, {'SUPABASE_URL', 'SUPABASE_URL_DEV', 'SUPABASE_ANON_KEY', 'SUPABASE_ANON_KEY_DEV'})
        self.assertNotIn('secrets', st['run'])
        names = [s.get('name', '') for s in fetch]
        self.assertLess(names.index(st['name']), next(i for i, n in enumerate(names) if n.startswith('Archive the sources')))
        self.assertNotIn('Next.js build env', yaml.safe_dump(self.wf['jobs']['build']))     # build holds no secret

    def test_given_a_qa_nextjs_build_then_it_gets_the_dev_supabase_values_like_develop(self):
        fetch = self.wf['jobs']['fetch']['steps']
        st = next(s for s in fetch if str(s.get('name', '')).startswith('Next.js build env'))
        for k in ('NB_PUB_NEXT_PUBLIC_SUPABASE_URL', 'NB_PUB_NEXT_PUBLIC_SUPABASE_ANON_KEY'):
            self.assertTrue(st['env'][k].startswith("${{ (env.IN_BRANCH == 'develop' || env.IN_BRANCH == 'qa') && "), k)

    def test_given_a_live_nextjs_deploy_then_activation_runs_last_and_only_when_live(self):
        st = self.deploy[-1]
        self.assertIn("needs.route.outputs.mode == 'live'", st['if'])
        self.assertIn("startsWith(needs.route.outputs.kind, 'nextjs')", st['if'])
        self.assertIn('RESTORE FAILED', st['run'])
        self.assertNotIn('secrets', st['run'])

    def test_given_a_nextjs_artifact_with_native_modules_then_the_abi_check_covers_it(self):
        st = next(s for s in self.deploy if str(s.get('name', '')).startswith('Node ABI'))
        self.assertIn("needs.route.outputs.kind == 'nextjs'", st['if'])


if __name__ == '__main__':
    unittest.main()

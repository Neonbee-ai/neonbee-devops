"""BDD tests for the central deploy qa (staging) and main (prod) path: dispatched, resolved and planned as DRY-RUN only.
Live on qa/main needs the code guard NEVER_LIVE lifted AND services.<repo>.<branch>.live_allow (default off). No network."""
import copy, io, json, os, sys, unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
sys.path.insert(0, os.path.join(ROOT, 'tests'))
import nbci_deploy as D  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
WF = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
SHA = 'b' * 40
FE, BE = 'so360-help-fe', 'so360-maintenance-be'
PILOTS = POLICY['deploy']['central_pilot']
QA_POLICY = copy.deepcopy(POLICY)
QA_POLICY['deploy']['central_branches'] = ['develop', 'qa', 'main']    # a manual workflow_dispatch qa run resolves like this


def push(repo, branch, sha=SHA):
    return {'_repo': repo, 'ref': 'refs/heads/' + branch, 'after': sha}


def all_on(repo=BE, branch='main', allow=True):
    """Every policy switch for a live deploy turned on for repo@branch (mode live, live_repos, old deploy off, live_branches)."""
    p = copy.deepcopy(POLICY)
    d = p['deploy']
    d['mode'] = 'live'
    d['live_repos'] = sorted(set(d['live_repos']) | {repo})
    d['live_branches'] = sorted(set(d['live_branches']) | {branch})
    d['services'][repo]['old_deploy_disabled'] = True
    if allow:
        d['services'][repo].setdefault(branch, {})['live_allow'] = True
    return p


def cli(*argv, cfg=None):
    out, err = io.StringIO(), io.StringIO()
    env = {'CFG': json.dumps(cfg)} if cfg is not None else {}
    with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
        try:
            rc = D.main(['nbci_deploy.py'] + list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            err.write(str(e.code))
    return rc, out.getvalue(), err.getvalue()


class ShippedPolicyIsDryRunOnQaAndMain(unittest.TestCase):
    def test_given_the_shipped_policy_when_each_pilot_pushes_main_then_plan_and_resolve_are_dry_run(self):
        # given the shipped policy (develop live for the live_repos pilots)
        for r in PILOTS:
            # when the pilot pushes main; then it is dispatched and every view of the mode is dry-run
            self.assertEqual(D.plan(push(r, 'main'), POLICY)['mode'], 'dry-run', r)
            self.assertEqual(D.effective_mode(POLICY, r, 'main'), 'dry-run', r)
            self.assertEqual(D.resolve(r, 'main', POLICY)['mode'], 'dry-run', r)

    def test_given_the_shipped_policy_when_a_pilot_pushes_qa_then_nothing_is_dispatched(self):
        # given qa is not in central_branches (CI capacity); when a pilot pushes qa; then no dispatch
        self.assertEqual(POLICY['deploy']['central_branches'], ['develop', 'main'])
        for r in PILOTS:
            self.assertIsNone(D.plan(push(r, 'qa'), POLICY), r)

    def test_given_a_manual_qa_run_when_each_pilot_is_resolved_then_it_is_valid_and_dry_run(self):
        for r in PILOTS:
            self.assertEqual(D.validate_inputs(r, 'qa', SHA), [], r)
            self.assertEqual(D.effective_mode(POLICY, r, 'qa'), 'dry-run', r)
            self.assertEqual(D.resolve(r, 'qa', QA_POLICY)['mode'], 'dry-run', r)

    def test_given_the_shipped_policy_then_no_service_carries_a_live_allow(self):
        # given every service block; then live_allow is absent (default off) on every branch
        for r, svc in POLICY['deploy']['services'].items():
            for b in ('develop', 'qa', 'main'):
                self.assertNotIn('live_allow', svc.get(b, {}), (r, b))
            self.assertNotIn('live_allow', svc, r)
        # and qa/main are not live branches
        self.assertEqual(POLICY['deploy']['live_branches'], ['develop'])

    def test_given_the_code_guard_then_qa_and_main_are_never_live(self):
        self.assertEqual(set(D.NEVER_LIVE), {'qa', 'main'})
        self.assertEqual(set(D.LIVE_ALLOW_BRANCHES), {'qa', 'main'})

    def test_given_the_shipped_policy_when_develop_is_resolved_then_exactly_the_live_repos_pilots_are_live(self):
        # given develop (unchanged by this path); when every pilot is resolved on develop
        live = {r for r in PILOTS if D.effective_mode(POLICY, r, 'develop') == 'live'}
        # then the live set is exactly policy live_repos (read from policy, no hard-coded count) and each is a pilot
        self.assertEqual(live, set(POLICY['deploy']['live_repos']) & set(PILOTS))
        self.assertTrue(set(POLICY['deploy']['live_repos']) <= set(PILOTS))
        for r in PILOTS:
            want = 'live' if r in POLICY['deploy']['live_repos'] else 'dry-run'
            self.assertEqual(D.resolve(r, 'develop', POLICY)['mode'], want, r)


class ProdNeedsExplicitPerRepoPerBranchAllow(unittest.TestCase):
    def test_given_every_policy_switch_on_and_live_allow_when_main_is_evaluated_then_the_code_guard_keeps_it_dry_run(self):
        # given mode live, repo in live_repos, old deploy off, main in live_branches and live_allow on main
        p = all_on(BE, 'main')
        # when evaluated; then NEVER_LIVE holds it dry-run
        self.assertEqual(D.effective_mode(p, BE, 'main'), 'dry-run')
        self.assertEqual(D.resolve(BE, 'main', p)['mode'], 'dry-run')

    def test_given_every_policy_switch_on_and_live_allow_when_qa_is_evaluated_then_it_stays_dry_run(self):
        p = all_on(FE, 'qa')
        self.assertEqual(D.effective_mode(p, FE, 'qa'), 'dry-run')

    def test_given_the_guard_lifted_and_no_live_allow_when_main_is_evaluated_then_it_stays_dry_run(self):
        # given the code guard lifted (a future change) and every switch on EXCEPT the per-repo per-branch allow
        p = all_on(BE, 'main', allow=False)
        with mock.patch.object(D, 'NEVER_LIVE', ()):
            # then main stays dry-run (default off)
            self.assertFalse(D.live_allowed(p, BE, 'main'))
            self.assertEqual(D.effective_mode(p, BE, 'main'), 'dry-run')

    def test_given_the_guard_lifted_and_live_allow_on_main_when_main_is_evaluated_then_it_is_live(self):
        p = all_on(BE, 'main')
        with mock.patch.object(D, 'NEVER_LIVE', ()):
            self.assertTrue(D.live_allowed(p, BE, 'main'))
            self.assertEqual(D.effective_mode(p, BE, 'main'), 'live')

    def test_given_live_allow_on_main_only_when_qa_is_evaluated_then_it_does_not_leak_to_qa(self):
        p = all_on(BE, 'main')
        p['deploy']['live_branches'].append('qa')
        with mock.patch.object(D, 'NEVER_LIVE', ()):
            self.assertEqual(D.effective_mode(p, BE, 'qa'), 'dry-run')

    def test_given_live_allow_for_one_repo_when_another_repo_is_evaluated_then_it_does_not_leak(self):
        p = all_on(BE, 'main')
        p['deploy']['live_repos'].append(FE)
        p['deploy']['services'][FE]['old_deploy_disabled'] = True
        with mock.patch.object(D, 'NEVER_LIVE', ()):
            self.assertEqual(D.effective_mode(p, FE, 'main'), 'dry-run')

    def test_given_live_allow_is_not_literally_true_then_it_is_not_an_allow(self):
        p = all_on(BE, 'main')
        for v in ('true', 1, 'yes', None, False):
            p['deploy']['services'][BE]['main']['live_allow'] = v
            with mock.patch.object(D, 'NEVER_LIVE', ()):
                self.assertEqual(D.effective_mode(p, BE, 'main'), 'dry-run', v)

    def test_given_develop_then_no_live_allow_is_needed(self):
        self.assertTrue(D.live_allowed(POLICY, BE, 'develop'))

    def test_given_live_allow_in_policy_then_the_schema_accepts_it_on_qa_and_main_only_as_a_boolean(self):
        from test_policy_invariants import _validate
        schema = json.load(open(os.path.join(ROOT, 'ci', 'policy.schema.json')))
        for b in ('qa', 'main'):
            p = copy.deepcopy(POLICY)
            p['deploy']['services'][BE][b]['live_allow'] = True
            self.assertEqual(_validate(p, schema), [], b)
            p['deploy']['services'][BE][b]['live_allow'] = 'yes'
            self.assertNotEqual(_validate(p, schema), [], b)


class QaTarget(unittest.TestCase):
    def test_given_a_backend_pilot_on_qa_when_resolved_then_it_targets_the_staging_dir_and_port_on_the_dev_vm(self):
        c = D.resolve(BE, 'qa', QA_POLICY)
        self.assertEqual((c['server_ip_secret'], c['ssh_key_secret'], c['env_target']), ('SERVER_IP', '', 'staging'))
        self.assertEqual((c['target_dir'], c['port'], c['pm2_name']),
                         ('/github/neonbee-staging/so360-maintenance-be', 7058, 'maintenance-be-staging'))
        self.assertFalse(c['publish_swagger'])
        self.assertNotIn('ha_host_secret', c)

    def test_given_a_frontend_pilot_on_qa_when_resolved_then_it_targets_the_staging_web_root_without_cf_purge(self):
        c = D.resolve(FE, 'qa', QA_POLICY)
        self.assertEqual(c['target_dir'], '/var/www/staging-cdn.skyoffice360.com/html/contact-support')
        self.assertEqual((c['server_ip_secret'], c['cf_purge_urls']), ('SERVER_IP', ''))
        self.assertTrue(c['prev_dir'].startswith('/var/lib/nbci-deploy/'))

    def test_given_every_pilot_on_qa_then_it_never_reaches_a_prod_vm(self):
        for r in PILOTS:
            self.assertEqual(D.resolve(r, 'qa', QA_POLICY)['server_ip_secret'], 'SERVER_IP', r)

    def test_given_a_backend_on_qa_then_the_env_uses_staging_secret_names(self):
        c = D.resolve(BE, 'qa', QA_POLICY)
        sec = {'SUPABASE_URL_STAGING': 'u-stg', 'SUPABASE_URL': 'u-prod', 'JWT_SECRET_STAGING': 'j-stg', 'JWT_SECRET': 'j-prod'}
        env = dict(line.split('=', 1) for line in D.render_env(c, sec, SHA)[0].splitlines() if '=' in line)
        self.assertEqual((env['SUPABASE_URL'], env['JWT_SECRET'], env['NODE_ENV']), ('u-stg', 'j-stg', 'staging'))


class MainHaStandbyAndRelease(unittest.TestCase):
    def test_given_every_pilot_on_main_when_resolved_then_the_ha_standby_and_release_bucket_are_planned(self):
        for r in PILOTS:
            c = D.resolve(r, 'main', POLICY)
            self.assertEqual((c['server_ip_secret'], c['ha_host_secret'], c['release_bucket_var']),
                             ('PROD_SERVER_IP', 'HA_VM_IP', 'NB_RELEASE_BUCKET'), r)

    def test_given_a_service_opting_out_of_ha_when_resolved_on_main_then_no_ha_target(self):
        p = copy.deepcopy(POLICY)
        p['deploy']['services'][BE]['ha_standby'] = False
        self.assertEqual(D.resolve(BE, 'main', p)['ha_host_secret'], '')

    def test_given_a_main_service_on_a_non_prod_primary_vm_then_no_ha_target(self):
        p = copy.deepcopy(POLICY)
        p['deploy']['services'][FE]['main']['target_host_secret'] = 'INTERNAL_TOOLS_VM'
        self.assertEqual(D.resolve(FE, 'main', p)['ha_host_secret'], '')

    def test_given_develop_or_qa_when_resolved_then_no_ha_or_release_keys(self):
        for b in ('develop', 'qa'):
            c = D.resolve(BE, b, QA_POLICY)
            self.assertNotIn('ha_host_secret', c, b)
            self.assertNotIn('release_bucket_var', c, b)

    def test_given_main_when_the_release_key_is_built_then_it_is_service_slash_sha(self):
        self.assertEqual(D.release_key(D.resolve(BE, 'main', POLICY), SHA), 'maintenance-be/%s.tar.gz' % SHA)
        self.assertEqual(D.release_key(D.resolve(FE, 'main', POLICY), SHA), 'help-fe/%s.tar.gz' % SHA)

    def test_given_a_config_without_service_name_then_the_release_key_uses_the_repo(self):
        self.assertEqual(D.release_key({'branch': 'main', 'repo': 'x-fe'}, SHA), 'x-fe/%s.tar.gz' % SHA)

    def test_given_qa_or_a_bad_sha_when_the_release_key_is_built_then_it_is_refused(self):
        with self.assertRaises(SystemExit):
            D.release_key(D.resolve(BE, 'qa', QA_POLICY), SHA)
        for bad in ('', 'abc', SHA + ';id'):
            with self.assertRaises(SystemExit):
                D.release_key(D.resolve(BE, 'main', POLICY), bad)


class HaProbeFlag(unittest.TestCase):
    def pol(self, flag):
        p = copy.deepcopy(POLICY)
        p['deploy']['ha_probe'] = flag
        return p

    def test_given_the_shipped_policy_then_ha_probe_is_off(self):
        self.assertIs(POLICY['deploy']['ha_probe'], False)
        for r in PILOTS:
            c = D.resolve(r, 'main', POLICY)
            self.assertIs(c['ha_probe'], False, r)
            self.assertEqual(D.ha_probe_script(c), '', r)

    def test_given_ha_probe_false_when_the_main_plan_runs_then_no_ssh_or_rsync_command_is_emitted(self):
        c = D.resolve(BE, 'main', self.pol(False))
        rc, out, _ = cli('ha-probe-script', cfg=c)
        self.assertEqual((rc, out), (0, ''))

    def test_given_ha_probe_true_when_the_main_plan_runs_then_ssh_probe_and_rsync_dry_run_are_emitted(self):
        c = D.resolve(BE, 'main', self.pol(True))
        self.assertIs(c['ha_probe'], True)
        sh = D.ha_probe_script(c)
        self.assertIn('ssh -o BatchMode=yes "root@$NBS_HA_VM_IP" true', sh)
        self.assertIn('rsync -az --delete --dry-run', sh)
        self.assertIn('root@$NBS_HA_VM_IP:/github/neonbee/so360-maintenance-be/', sh)
        self.assertIn('--exclude=.env*', sh)
        for word in ('pm2 ', 'nginx -s', 'aws '):
            self.assertNotIn(word, sh, word)
        self.assertEqual(cli('ha-probe-script', cfg=c)[1], sh)

    def test_given_ha_probe_true_but_the_service_has_no_ha_target_then_nothing_is_emitted(self):
        p = self.pol(True)
        p['deploy']['services'][BE]['ha_standby'] = False
        c = D.resolve(BE, 'main', p)
        self.assertIs(c['ha_probe'], False)
        self.assertEqual(D.ha_probe_script(c), '')

    def test_given_ha_probe_true_on_develop_or_qa_then_nothing_is_emitted(self):
        p = self.pol(True)
        p['deploy']['central_branches'] = ['develop', 'qa', 'main']
        for b in ('develop', 'qa'):
            self.assertEqual(D.ha_probe_script(D.resolve(BE, b, p)), '', b)

    def test_given_ha_probe_in_policy_then_the_schema_accepts_only_a_boolean(self):
        from test_policy_invariants import _validate
        schema = json.load(open(os.path.join(ROOT, 'ci', 'policy.schema.json')))
        self.assertEqual(_validate(self.pol(True), schema), [])
        self.assertNotEqual(_validate(self.pol('yes'), schema), [])


class LiveGuard(unittest.TestCase):
    def test_given_a_dry_run_config_then_the_guard_passes(self):
        for b in ('develop', 'qa', 'main'):
            self.assertEqual(D.live_guard({'mode': 'dry-run', 'branch': b}), '', b)

    def test_given_a_live_config_on_qa_or_main_then_the_guard_refuses(self):
        for b in ('qa', 'main'):
            self.assertIn('dry-run only', D.live_guard({'mode': 'live', 'branch': b}), b)

    def test_given_a_live_config_on_develop_then_the_guard_passes(self):
        self.assertEqual(D.live_guard({'mode': 'live', 'branch': 'develop'}), '')

    def test_given_the_cli_when_live_guard_and_release_key_run_then_exit_codes_match(self):
        self.assertEqual(cli('live-guard', cfg={'mode': 'live', 'branch': 'main'})[0], 1)
        self.assertEqual(cli('live-guard', cfg={'mode': 'dry-run', 'branch': 'main'})[0], 0)
        rc, out, _ = cli('release-key', SHA, cfg=D.resolve(BE, 'main', POLICY))
        self.assertEqual((rc, out.strip()), (0, 'maintenance-be/%s.tar.gz' % SHA))
        self.assertNotEqual(cli('release-key', SHA, cfg=D.resolve(BE, 'qa', QA_POLICY))[0], 0)


class Workflow(unittest.TestCase):
    def steps(self):
        import yaml
        return yaml.safe_load(WF)['jobs']['deploy']['steps']

    def test_given_the_deploy_job_then_the_live_guard_runs_before_any_ssh_or_rsync(self):
        names = [s.get('name', '') for s in self.steps()]
        g = next(i for i, n in enumerate(names) if n.startswith('Live guard'))
        first_vm = next(i for i, s in enumerate(self.steps()) if 'ssh' in (s.get('run') or '') or 'rsync' in (s.get('run') or ''))
        self.assertLess(g, first_vm)

    def ha_step(self):
        return next(s for s in self.steps() if s.get('name', '').startswith('Prod HA standby'))

    def test_given_the_ha_and_release_step_then_it_runs_on_main_only_and_never_contacts_a_vm_itself(self):
        st = self.ha_step()
        self.assertIn("env.IN_BRANCH == 'main'", st['if'])
        self.assertIn('live-guard', st['run'])
        self.assertNotIn('ha-probe-script', st['run'])
        self.assertNotIn('NBS_HA_VM_IP', str(st.get('env')))     # plan step never holds the HA VM address
        # the plan step emits no network command
        for word in ('ssh ', 'ssh-keyscan', 'rsync ', 'aws ', 's3 cp', 'pm2 ', 'nginx -s', 'curl '):
            self.assertNotIn(word, st['run'], word)

    def test_given_the_probe_step_then_it_and_the_ha_vm_secret_run_only_when_ha_probe_is_true_on_main(self):
        st = next(s for s in self.steps() if s.get('name', '').startswith('Prod HA standby probe'))
        self.assertIn('fromJSON(needs.route.outputs.cfg).ha_probe == true', st['if'])
        self.assertIn("env.IN_BRANCH == 'main'", st['if'])
        self.assertEqual(st['env'], {'NBS_HA_VM_IP': '${{ secrets.HA_VM_IP }}'})
        self.assertIn('live-guard', st['run'])
        # its only network commands come from ha_probe_script (empty when the flag is off)
        for word in ('ssh ', 'ssh-keyscan', 'rsync '):
            self.assertNotIn(word, st['run'], word)
        others = [s for s in self.steps() if 'HA_VM_IP' in str(s.get('env'))]
        self.assertEqual([s['name'] for s in others], [st['name']])

    def test_given_the_workflow_then_nothing_uploads_to_s3(self):
        self.assertNotIn('aws s3', WF)


if __name__ == '__main__':
    unittest.main()

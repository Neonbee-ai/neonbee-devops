"""BDD tests for Phase 5 central deploy: push -> repository_dispatch plan, pilot gating, dedupe, artifact layout. No network."""
import copy, json, os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_deploy as D  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SHA = 'a' * 40
FE, BE = 'so360-help-fe', 'so360-maintenance-be'


def push(repo=BE, ref='refs/heads/develop', after=SHA, **kw):
    return dict({'_repo': repo, 'ref': ref, 'after': after}, **kw)


def pol(**d):
    p = copy.deepcopy(POLICY)
    # baseline = nothing live and no old-deploy declaration, so each test states exactly what it turns on
    p['deploy'].update({'mode': 'dry-run', 'live_repos': []})
    for svc in p['deploy']['services'].values():
        svc.pop('old_deploy_disabled', None)
    p['deploy'].update(d)
    return p


class Dispatch(unittest.TestCase):
    def test_given_a_pilot_push_to_develop_then_a_plan_is_made(self):
        self.assertEqual(D.plan(push(), POLICY), {'repo': BE, 'sha': SHA, 'branch': 'develop', 'mode': 'live'})

    def test_given_the_repo_is_not_in_the_pilot_then_no_plan(self):
        self.assertIsNone(D.plan(push(repo='so360-crm-be'), POLICY))

    def test_given_a_feature_branch_push_then_no_plan(self):
        self.assertIsNone(D.plan(push(ref='refs/heads/feat/x'), POLICY))

    def test_given_a_tag_push_then_no_plan(self):
        self.assertIsNone(D.plan(push(ref='refs/tags/v1'), POLICY))

    def test_given_a_branch_delete_then_no_plan(self):
        self.assertIsNone(D.plan(push(after=D.ZERO, deleted=True), POLICY))

    def test_given_the_repo_name_only_in_the_payload_then_it_is_used(self):
        pl = D.plan({'ref': 'refs/heads/main', 'after': SHA, 'repository': {'name': FE}}, POLICY)
        self.assertEqual((pl['repo'], pl['branch']), (FE, 'main'))

    def test_given_a_plan_then_a_repository_dispatch_carries_the_three_values_in_client_payload(self):
        path, body = D.dispatch_request(D.plan(push(), POLICY), POLICY)
        self.assertEqual(path, 'repos/Neonbee-ai/neonbee-devops/dispatches')
        self.assertEqual(body, {'event_type': 'nb-deploy', 'client_payload': {'repo': BE, 'sha': SHA, 'branch': 'develop'}})

    def test_given_a_repository_dispatch_then_only_the_nbci_app_actor_is_accepted(self):
        self.assertTrue(D.actor_ok('nb-ci[bot]', POLICY))
        for bad in ('mallory', '', None, 'nb-ci', 'NB-CI[bot]'):
            self.assertFalse(D.actor_ok(bad, POLICY), bad)

    def test_given_the_cli_then_check_actor_exits_1_for_a_stranger_and_0_for_the_app(self):
        import subprocess
        cli = lambda who: subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'check-actor', who], capture_output=True).returncode
        self.assertEqual((cli('nb-ci[bot]'), cli('mallory')), (0, 1))

    def test_given_the_workflow_then_the_route_job_checks_the_trigger_for_repository_dispatch_only_before_validating(self):
        import yaml
        steps = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))['jobs']['route']['steps']
        i = [n for n, s in enumerate(steps) if 'check-actor' in s.get('run', '')][0]
        self.assertEqual(steps[i]['if'], "${{ github.event_name == 'repository_dispatch' }}")
        self.assertEqual(steps[i]['env']['TRIGGER'], '${{ github.triggering_actor }}')
        self.assertIn('validate', steps[i + 1]['run'])

    def test_given_the_workflow_then_it_listens_to_the_same_event_type_and_keeps_manual_dispatch(self):
        import yaml
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))
        on = y.get('on') or y[True]
        self.assertEqual(on['repository_dispatch']['types'], [POLICY['deploy']['event_type']])
        self.assertIn('workflow_dispatch', on)

    def test_given_the_workflow_then_payload_values_reach_it_only_through_env_and_are_validated_first(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertIn('github.event.client_payload.repo || inputs.repo', s)
        self.assertIn('nbci_deploy.py validate "$IN_REPO" "$IN_BRANCH" "$IN_SHA"', s)
        self.assertNotIn('client_payload', ''.join(l for l in s.splitlines(True) if l.lstrip().startswith('run:')))


class PilotGating(unittest.TestCase):
    def test_given_the_shipped_policy_then_two_pilots_one_fe_one_be_live_on_dev_only(self):
        d = POLICY['deploy']
        self.assertEqual(sorted(d['central_pilot']), sorted([FE, BE]))
        self.assertEqual((d['mode'], sorted(d['live_repos']), d['event_type'], d['live_branches']),
                         ('live', sorted([FE, BE]), 'nb-deploy', ['develop']))

    def test_given_the_shipped_policy_then_both_pilots_are_live_on_develop_and_dry_run_on_main(self):
        for repo in (FE, BE):
            self.assertTrue(D.old_deploy_disabled(POLICY, repo))
            self.assertEqual(D.effective_mode(POLICY, repo, 'develop'), 'live')
            self.assertEqual(D.effective_mode(POLICY, repo, 'main'), 'dry-run')

    def test_given_mode_live_but_repo_not_in_live_repos_then_still_dry_run(self):
        self.assertEqual(D.effective_mode(pol(mode='live'), BE, 'develop'), 'dry-run')

    def test_given_mode_live_and_repo_listed_on_develop_then_live(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'live')

    def test_given_live_repo_on_main_then_dry_run_because_prod_is_not_a_live_branch(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.effective_mode(p, BE, 'main'), 'dry-run')

    def test_given_mode_dry_run_and_repo_listed_then_dry_run(self):
        self.assertEqual(D.effective_mode(pol(live_repos=[BE]), BE, 'develop'), 'dry-run')

    def test_given_a_non_pilot_repo_when_resolving_then_it_is_refused(self):
        with self.assertRaises(SystemExit):
            D.resolve('so360-crm-be', 'develop', POLICY)

    def test_given_every_pilot_then_it_has_a_service_config_for_each_central_branch(self):
        for r in POLICY['deploy']['central_pilot']:
            for b in POLICY['deploy']['central_branches']:
                self.assertIn(b, POLICY['deploy']['services'][r], (r, b))


class Handling(unittest.TestCase):
    def run_handle(self, pushes, dry, seen=None, gh=None, policy=POLICY):
        calls, logs = [], []
        def fake(path, method='GET', body=None):
            calls.append((path, method, body))
            if gh:
                raise gh
        done = D.handle_pushes(fake, pushes, policy, {} if seen is None else seen, 1000, dry, lambda *a: logs.append(a))
        return done, calls, logs

    def test_given_dry_run_controller_then_it_logs_and_calls_no_api(self):
        done, calls, logs = self.run_handle([push()], dry=True)
        self.assertEqual((len(done), calls), (1, []))
        self.assertEqual(logs[0][0], 'DRY central deploy')

    def test_given_a_live_controller_then_one_post_to_the_dispatch_endpoint(self):
        done, calls, _ = self.run_handle([push()], dry=False)
        self.assertEqual([(c[0].endswith('/neonbee-devops/dispatches'), c[1], c[2]['event_type']) for c in calls], [(True, 'POST', 'nb-deploy')])

    def test_given_the_same_sha_delivered_twice_then_one_dispatch(self):
        done, calls, _ = self.run_handle([push(), push()], dry=False)
        self.assertEqual((len(done), len(calls)), (1, 1))

    def test_given_a_dedupe_entry_older_than_the_window_then_it_dispatches_again(self):
        seen = {'%s@develop@%s' % (BE, SHA): 1000 - POLICY['deploy']['dedupe_s'] - 1}
        done, calls, _ = self.run_handle([push()], dry=False, seen=seen)
        self.assertEqual(len(calls), 1)

    def test_given_a_dispatch_error_then_nothing_raises_and_a_redelivery_may_retry(self):
        seen = {}
        done, calls, logs = self.run_handle([push()], dry=False, seen=seen, gh=RuntimeError('403'))
        self.assertEqual((done, seen), ([], {}))
        self.assertEqual(logs[-1][0], 'central deploy dispatch failed')

    def test_given_non_pilot_and_pilot_pushes_then_only_the_pilot_dispatches(self):
        done, calls, _ = self.run_handle([push(repo='so360-crm-be'), push(repo=FE, ref='refs/heads/main')], dry=False)
        self.assertEqual([p['repo'] for p in done], [FE])


class ArtifactLayout(unittest.TestCase):
    def test_given_a_backend_then_the_artifact_ships_prod_node_modules_so_the_vm_runs_no_npm(self):
        lay = D.layout('backend')
        self.assertTrue(lay['prod_deps'])
        self.assertEqual(set(lay['must_exist']), {'dist', 'package.json', 'package-lock.json', 'node_modules'})

    def test_given_a_backend_then_vm_owned_files_are_never_deleted_by_the_sync(self):
        ex = D.layout('backend')['excludes']
        for f in ('.env*', '.slot', 'dist-prev'):
            self.assertIn(f, ex)

    def test_given_a_frontend_then_the_artifact_is_the_dist_contents_with_no_node_modules(self):
        lay = D.layout('vite-mfe')
        self.assertFalse(lay['prod_deps'])
        self.assertEqual(lay['must_exist'], ['index.html'])

    def test_given_an_unknown_kind_then_layout_is_refused(self):
        with self.assertRaises(ValueError):
            D.layout('docker')

    def test_given_a_built_frontend_when_staged_then_index_html_sits_at_the_artifact_root(self):
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, 'app', 'dist', 'assets'))
            open(os.path.join(t, 'app', 'dist', 'index.html'), 'w').write('x')
            out = D.stage('vite-mfe', os.path.join(t, 'app'), os.path.join(t, 'out'))
            self.assertEqual(D.verify('vite-mfe', out), [])
            self.assertTrue(os.path.isdir(os.path.join(out, 'assets')))

    def test_given_a_backend_artifact_without_node_modules_then_verify_names_it(self):
        with tempfile.TemporaryDirectory() as t:
            for n in ('dist',):
                os.makedirs(os.path.join(t, n))
            for n in ('package.json', 'package-lock.json'):
                open(os.path.join(t, n), 'w').write('{}')
            self.assertEqual(D.verify('backend', t), ['node_modules'])

    def test_given_dev_only_packages_inside_node_modules_then_they_are_reported(self):
        pkg = {'dependencies': {'express': '1'}, 'devDependencies': {'jest': '1', 'express': '1', 'typescript': '5'}}
        self.assertEqual(D.devdep_leaks(pkg, ['express', 'jest', 'left-pad']), ['jest'])

    def test_given_a_clean_prod_install_then_no_leaks(self):
        self.assertEqual(D.devdep_leaks({'dependencies': {'a': '1'}, 'devDependencies': {'jest': '1'}}, ['a']), [])


class Resolve(unittest.TestCase):
    def test_given_the_backend_on_develop_then_dev_vm_dir_port_and_pm2_name(self):
        c = D.resolve(BE, 'develop', POLICY)
        self.assertEqual((c['target_dir'], c['port'], c['pm2_name'], c['env_target']),
                         ('/github/neonbee-dev/so360-maintenance-be', 6058, 'maintenance-be-dev', 'dev'))

    def test_given_the_backend_on_main_then_prod_port_and_the_prod_pm2_name_and_dry_run(self):
        c = D.resolve(BE, 'main', POLICY)
        self.assertEqual((c['target_dir'], c['port'], c['pm2_name'], c['mode']),
                         ('/github/neonbee/so360-maintenance-be', 8058, 'maintenance-prod', 'dry-run'))

    def test_given_the_frontend_on_develop_then_its_nginx_root_and_vite_env(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertEqual(c['target_dir'], '/var/www/dev-cdn.skyoffice360.com/html/contact-support')
        self.assertIn('VITE_BASE_URL=https://dev-cdn', c['vite_env'])

    def test_given_retry_values_then_they_come_from_the_policy_not_the_workflow(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertEqual((c['ci_attempts'], c['health_checks']), (POLICY['retries']['npm_ci_attempts'], POLICY['retries']['health_checks']))


class InputValidation(unittest.TestCase):
    def test_given_expected_shapes_then_no_errors(self):
        self.assertEqual(D.validate_inputs(BE, 'develop', SHA), [])

    def test_given_a_shell_metacharacter_in_repo_then_refused(self):
        for bad in ('x;rm -rf /', 'a b', '$(id)', '', '..', 'a/b', 'x`id`'):
            self.assertIn('repo', D.validate_inputs(bad, 'main', SHA), bad)

    def test_given_a_branch_other_than_develop_or_main_then_refused(self):
        self.assertIn('branch', D.validate_inputs(BE, 'qa', SHA))
        self.assertIn('branch', D.validate_inputs(BE, 'main;id', SHA))

    def test_given_a_non_40_hex_sha_then_refused(self):
        for bad in ('abc', 'A' * 40, 'g' * 40, SHA + 'a', ''):
            self.assertIn('sha', D.validate_inputs(BE, 'main', bad), bad)

    def test_given_the_workflow_then_no_input_is_interpolated_in_a_run_script(self):
        import re
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        for m in re.finditer(r'\n\s+run: \|\n((?:\s{10,}.*\n|\n)+)', y):
            self.assertNotIn('${{ inputs.', m.group(1))
            self.assertNotIn('client_payload', m.group(1))

    def test_given_the_workflow_then_no_pat_fallback_and_no_persisted_credentials(self):
        import re
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertNotIn('PAT_TOKEN', y)
        self.assertEqual(len(re.findall(r'uses: actions/checkout@', y)), len(re.findall(r'persist-credentials: false', y)))
        self.assertIn('permission-contents: read', y)
        self.assertIn('so360-shell-fe', y)


class LiveNeedsOldDeployOff(unittest.TestCase):
    def test_given_the_shipped_policy_then_no_live_repo_lacks_old_deploy_disabled(self):
        self.assertEqual(D.live_conflicts(POLICY), [])

    def test_given_a_live_repo_without_the_declaration_then_it_is_a_conflict_and_stays_dry_run(self):
        p = pol(mode='live', live_repos=[BE])
        self.assertEqual(D.live_conflicts(p), [BE])
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'dry-run')

    def test_given_the_declaration_then_no_conflict_and_live(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.live_conflicts(p), [])
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'live')


class Pm2Reload(unittest.TestCase):
    def jl(self, *apps):
        return json.dumps([{'name': n, 'pid': pid, 'pm2_env': {'status': s}} for n, pid, s in apps])

    def test_given_new_pids_online_then_reload_ok(self):
        self.assertTrue(D.reload_ok([10, 11], self.jl(('a', 20, 'online'), ('a', 21, 'online')), 'a'))

    def test_given_an_old_pid_still_serving_then_not_ok(self):
        self.assertFalse(D.reload_ok([10, 11], self.jl(('a', 20, 'online'), ('a', 11, 'online')), 'a'))

    def test_given_a_new_instance_errored_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('a', 20, 'errored')), 'a'))

    def test_given_the_app_is_missing_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('other', 20, 'online')), 'a'))

    def test_given_pid_zero_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('a', 0, 'online')), 'a'))

    def test_given_jlist_then_pids_are_those_of_the_named_app_only(self):
        self.assertEqual(D.pm2_pids(self.jl(('a', 5, 'online'), ('b', 9, 'online')), 'a'), ([5], True))

    def test_given_the_workflow_then_a_failed_reload_restores_prev_and_exits_non_zero(self):
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertIn("'$prevd/' '$tgt/'", y)
        self.assertIn('restore "health check failed"', y)
        self.assertIn('restore "pm2 did not come online on a new pid"', y)


class LivePathGuards(unittest.TestCase):
    Y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()

    def test_given_the_snapshot_step_then_it_cannot_be_swallowed_and_aborts_before_rsync(self):
        i = self.Y.index('rollback snapshot')
        line = self.Y[self.Y.rindex('\n', 0, i - 200):i]
        self.assertIn("rsync -a --delete '$tgt/' '$prevd/'", line)
        self.assertNotIn('|| true', line)
        self.assertIn('exit 1', self.Y[i:i + 120])
        self.assertLess(i, self.Y.index('rsync -az --delete'))

    def test_given_pm2_pid_capture_fails_or_is_empty_then_the_restore_path_runs(self):
        self.assertRegex(self.Y, r'pm2-pids "\$pm2n"\) \|\| restore "could not read the current pm2 pids"')
        self.assertIn('[ -n "$prev" ] || restore', self.Y)
        self.assertLess(self.Y.index('restore() {'), self.Y.index('prev=$(ssh'))

    def test_given_a_frontend_then_its_snapshot_is_outside_the_web_root(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertTrue(c['prev_dir'].startswith('/var/lib/nbci-deploy/'))
        self.assertFalse(c['prev_dir'].startswith(c['target_dir']))
        self.assertNotIn('/var/www', c['prev_dir'])

    def test_given_a_backend_then_its_snapshot_is_the_sibling_prev_dir(self):
        self.assertEqual(D.resolve(BE, 'main', POLICY)['prev_dir'], '/github/neonbee/so360-maintenance-be-prev')

    def test_given_the_workflow_then_every_job_pins_gcp_labels_and_never_the_contabo_pool(self):
        import re, yaml
        y = yaml.safe_load(self.Y)
        for job, d in y['jobs'].items():
            self.assertIsInstance(d['runs-on'], list, job)
            self.assertNotIn('runner-vm', d['runs-on'], job)
            self.assertNotIn('nb-pool', d['runs-on'], job)
        self.assertNotIn('nb-route@', self.Y)
        self.assertNotRegex(self.Y, r'nb-pool|lane-burst|contabo|runner-vm|burst')


class NodeAbi(unittest.TestCase):
    def test_given_equal_abi_then_match(self):
        self.assertTrue(D.abi_match('127\n', '127'))

    def test_given_different_abi_then_mismatch(self):
        self.assertFalse(D.abi_match('127', '115'))

    def test_given_an_empty_vm_answer_then_mismatch(self):
        self.assertFalse(D.abi_match('127', ''))
        self.assertFalse(D.abi_match('', ''))

    def test_given_the_cli_with_a_mismatch_then_exit_1(self):
        self.assertEqual(D.main(['x', 'abi-check', '127', '115']), 1)
        self.assertEqual(D.main(['x', 'abi-check', '127', '127']), 0)


class BackendExcludes(unittest.TestCase):
    def test_given_a_backend_then_logs_uploads_env_and_ecosystem_are_never_deleted(self):
        ex = D.layout('backend')['excludes']
        for f in ('logs', 'uploads', '.env*', 'ecosystem.config*'):
            self.assertIn(f, ex)


class HookNeverStallsController(unittest.TestCase):
    def test_given_the_nbci_hook_then_it_is_wrapped_in_try_except_that_logs(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        i = s.index('D.handle_pushes(')
        block = s[i - 200:i + 400]
        self.assertIn('try:', block)
        self.assertIn("except Exception as e:", block)
        self.assertIn("log('central deploy hook failed', e)", block)

    def test_given_a_broken_policy_then_handle_pushes_raises_so_the_wrapper_is_needed(self):
        with self.assertRaises(Exception):
            D.handle_pushes(lambda *a: None, [push()], {}, {}, 1, True, lambda *a: None)


class OldWorkflowsUntouched(unittest.TestCase):
    def test_given_phase_5_then_the_per_repo_reusable_deploy_workflows_still_exist(self):
        for f in ('neonbee-deploy-backend.yml', 'neonbee-deploy-vite-mfe.yml', 'neonbee-rollback.yml'):
            self.assertTrue(os.path.exists(os.path.join(ROOT, '.github', 'workflows', f)), f)


if __name__ == '__main__':
    unittest.main()


class TestDeploySshMatchesOldWorkflows(unittest.TestCase):
    """Dry-run failed with 'Permission denied (publickey)': the VM key was not loaded. The old reusable workflows load
    CONTABO_SSH_KEY and DIGITALOCEAN_SSH_KEY into the agent, so central-deploy must too (secrets via env:, never in run:)."""

    @classmethod
    def setUpClass(cls):
        import os, yaml
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        wf = os.path.join(root, '.github', 'workflows')
        cls.new = yaml.safe_load(open(os.path.join(wf, 'deploy.yml')))
        cls.old = open(os.path.join(wf, 'neonbee-deploy-backend.yml')).read()
        steps = cls.new['jobs']['deploy']['steps']
        cls.ssh = next(s for s in steps if s.get('name') == 'SSH agent')

    def test_given_old_workflow_when_ssh_keys_then_both_secrets_loaded(self):
        self.assertIn('secrets.CONTABO_SSH_KEY', self.old)
        self.assertIn('secrets.DIGITALOCEAN_SSH_KEY', self.old)
        env = ' '.join(str(v) for v in self.ssh['env'].values())
        self.assertIn('secrets.CONTABO_SSH_KEY', env)
        self.assertIn('secrets.DIGITALOCEAN_SSH_KEY', env)

    def test_given_ssh_step_when_run_then_no_secret_expression_in_run(self):
        self.assertNotIn('secrets.', self.ssh['run'])
        self.assertEqual(self.ssh['run'].count('| ssh-add -'), 2)

    def test_given_a_publickey_denial_then_a_probe_runs_before_rsync_and_names_the_secret_scope(self):
        steps = self.new['jobs']['deploy']['steps']
        names = [x.get('name', '') for x in steps]
        probe = next(i for i, n in enumerate(names) if n.startswith('SSH probe'))
        self.assertLess(names.index('SSH agent'), probe)
        self.assertLess(probe, next(i for i, n in enumerate(names) if n.startswith('rsync the artifact')))
        run = steps[probe]['run']
        self.assertIn('BatchMode=yes', run)
        self.assertIn('CONTABO_SSH_KEY', run)
        self.assertNotIn('secrets.', run)

    def test_given_the_second_key_fails_to_load_then_it_is_reported_not_swallowed(self):
        self.assertNotIn('2>/dev/null', next(l for l in self.ssh['run'].splitlines() if 'SSH_KEY_DO"' in l and 'ssh-add' in l))
        self.assertIn('ssh-add -l', self.ssh['run'])

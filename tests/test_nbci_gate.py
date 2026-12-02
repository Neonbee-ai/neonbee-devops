"""BDD tests for Phase 6 central PR gate: PR event -> workflow_dispatch plan, input validation, check-run transitions,
merge refused without nb-gate success on the exact sha, non-pilot repos unchanged, hook never crashes. No network."""
import copy, importlib.util, json, os, sys, unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_gate as G  # noqa: E402
import nb_release  # noqa: E402

spec = importlib.util.spec_from_file_location('nbci_train_g', os.path.join(ROOT, 'runner', 'controller', 'nbci_train.py'))
T = importlib.util.module_from_spec(spec); spec.loader.exec_module(T)

APP, OTHER_APP = 4242, 99
os.environ['GH_APP_ID'] = str(APP)
POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SHA, OLD = 'a' * 40, 'b' * 40
FE, BE, OTHER = 'so360-help-fe', 'so360-maintenance-be', 'so360-crm-fe'
NAME = POLICY['gate']['check_name']


def ev(repo=BE, action='opened', sha=SHA, base='develop', n=7, fork=False):
    full = 'Neonbee-ai/' + repo
    return {'_repo': repo, 'action': action, 'number': n, 'pull_request': {
        'number': n, 'head': {'sha': sha, 'repo': {'full_name': 'someone/' + repo if fork else full}},
        'base': {'ref': base, 'repo': {'full_name': full}}}}


def run(status='completed', conclusion='success', sha=SHA, id=1, name=NAME, app=APP):
    return {'id': id, 'name': name, 'status': status, 'conclusion': conclusion, 'head_sha': sha, 'app': {'id': app}}


class Dispatch(unittest.TestCase):
    def test_given_a_pilot_pr_opened_then_a_plan_is_made(self):
        self.assertEqual(G.plan(ev(), POLICY), {'repo': BE, 'pr': 7, 'sha': SHA})

    def test_given_synchronize_and_reopened_then_a_plan_is_made(self):
        for a in ('synchronize', 'reopened'):
            self.assertIsNotNone(G.plan(ev(action=a), POLICY), a)

    def test_given_other_actions_then_no_plan(self):
        for a in ('closed', 'labeled', 'edited'):
            self.assertIsNone(G.plan(ev(action=a), POLICY), a)

    def test_given_a_non_pilot_repo_then_no_plan(self):
        self.assertIsNone(G.plan(ev(repo=OTHER), POLICY))

    def test_given_a_fork_pr_then_no_plan(self):
        self.assertIsNone(G.plan(ev(fork=True), POLICY))

    def test_given_a_pr_to_a_feature_base_then_no_plan(self):
        self.assertIsNone(G.plan(ev(base='feat/x'), POLICY))

    def test_given_a_plan_then_the_dispatch_targets_the_canary_ref_with_the_three_inputs(self):
        path, body = G.dispatch_request(G.plan(ev(), POLICY), POLICY)
        self.assertEqual(path, 'repos/Neonbee-ai/neonbee-devops/actions/workflows/gate.yml/dispatches')
        self.assertEqual(body, {'ref': 'canary', 'inputs': {'repo': BE, 'pr': '7', 'sha': SHA}})

    def test_given_the_shipped_policy_then_the_two_deploy_pilots_are_gated_and_have_services(self):
        self.assertEqual(sorted(POLICY['gate']['central_pilot']), sorted([FE, BE]))
        self.assertTrue(set(POLICY['gate']['central_pilot']) <= set(POLICY['deploy']['services']))


class Validation(unittest.TestCase):
    def test_given_exact_shapes_then_no_errors(self):
        self.assertEqual(G.validate_inputs(BE, '7', SHA), [])

    def test_given_a_shell_injection_in_any_input_then_each_is_refused(self):
        self.assertEqual(G.validate_inputs('x; rm -rf /', '1', SHA), ['repo'])
        self.assertEqual(G.validate_inputs(BE, '1; id', SHA), ['pr'])
        self.assertEqual(G.validate_inputs(BE, '1', 'main'), ['sha'])

    def test_given_dot_repo_or_zero_pr_then_refused(self):
        self.assertEqual(G.validate_inputs('..', '0', SHA), ['repo', 'pr'])

    def test_given_an_invalid_event_payload_then_no_plan(self):
        e = ev(); e['pull_request']['head']['sha'] = 'zz'
        self.assertIsNone(G.plan(e, POLICY))


class CheckRun(unittest.TestCase):
    def test_given_a_start_then_the_check_is_in_progress_on_the_head_sha_with_the_run_link(self):
        b = G.check_start_body(POLICY, SHA, 'http://run/1')
        self.assertEqual((b['name'], b['head_sha'], b['status'], b['details_url']), (NAME, SHA, 'in_progress', 'http://run/1'))

    def test_given_a_finish_then_it_is_completed_with_that_conclusion_and_link(self):
        for c in ('success', 'failure', 'cancelled'):
            b = G.check_done_body(c, 'http://run/1')
            self.assertEqual((b['status'], b['conclusion'], b['details_url']), ('completed', c, 'http://run/1'))

    def test_given_an_unknown_conclusion_then_it_is_failure(self):
        self.assertEqual(G.check_done_body('skipped', 'u')['conclusion'], 'failure')

    def test_given_unit_security_build_results_then_success_only_when_all_succeed(self):
        self.assertEqual(G.conclusion('success', 'success', 'success'), 'success')
        self.assertEqual(G.conclusion('success', 'failure', 'skipped'), 'failure')
        self.assertEqual(G.conclusion('success', 'success', 'skipped'), 'failure')     # build skipped = unit/security failed
        self.assertEqual(G.conclusion('cancelled', 'success', 'skipped'), 'cancelled')
        self.assertEqual(G.conclusion(), 'failure')


class MergeRequirement(unittest.TestCase):
    def test_given_the_gate_states_on_the_exact_sha_then_each_maps(self):
        self.assertEqual(G.run_state([], SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run('in_progress', None)], SHA, POLICY), 'pending')
        self.assertEqual(G.run_state([run()], SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(conclusion='failure')], SHA, POLICY), 'failure')

    def test_given_a_check_run_from_another_app_then_it_is_ignored(self):
        self.assertEqual(G.run_state([run(app=OTHER_APP)], SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run(id=1), run(id=2, app=OTHER_APP, conclusion='failure')], SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(app=OTHER_APP, id=5), run(id=1, conclusion='failure')], SHA, POLICY), 'failure')

    def test_given_the_app_id_is_unknown_then_nothing_counts_and_no_rest_path_is_built(self):
        self.assertEqual(G.run_state([run()], SHA, POLICY, env={}), 'missing')
        self.assertIsNone(G.runs_path('o', BE, SHA, POLICY, env={}))

    def test_given_the_rest_lookup_then_it_filters_by_sha_check_name_and_app_id(self):
        paths = []
        def get(p): paths.append(p); return {'check_runs': [run(app=OTHER_APP), run(id=2)]}
        self.assertEqual(G.fetch_state(get, 'o', BE, SHA, POLICY), 'success')
        self.assertEqual(paths, ['repos/o/%s/commits/%s/check-runs?check_name=%s&app_id=%d&per_page=100' % (BE, SHA, NAME, APP)])
        self.assertIsNone(G.fetch_state(get, 'o', OTHER, SHA, POLICY))

    def test_given_a_run_without_head_sha_then_it_does_not_count(self):
        r = run(); del r['head_sha']
        self.assertEqual(G.run_state([r], SHA, POLICY), 'missing')

    def test_given_a_success_on_an_older_sha_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(sha=OLD)], SHA, POLICY), 'missing')

    def test_given_a_rerun_then_the_latest_run_wins(self):
        self.assertEqual(G.run_state([run(conclusion='failure', id=1), run(id=2)], SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(id=1), run(conclusion='failure', id=2)], SHA, POLICY), 'failure')

    def test_given_a_gated_pr_without_nb_gate_success_then_the_release_flow_does_not_merge(self):
        for runs in ([], [run('in_progress', None)], [run(sha=OLD)], [run(app=OTHER_APP)]):
            self.assertEqual(G.train_guard('merge', BE, G.run_state(runs, SHA, POLICY), POLICY), 'wait')

    def test_given_a_gated_pr_with_nb_gate_success_then_the_release_flow_merges(self):
        self.assertEqual(G.train_guard('merge', BE, G.run_state([run()], SHA, POLICY), POLICY), 'merge')

    def test_given_other_actions_then_the_guard_leaves_them_alone(self):
        for a in ('update', 'wait', 'eject:x', 'hold:y'):
            self.assertEqual(G.train_guard(a, BE, 'missing', POLICY), a)

    def test_given_a_non_gated_repo_then_behaviour_is_unchanged(self):
        self.assertEqual(G.train_guard('merge', OTHER, None, POLICY), 'merge')
        self.assertEqual(G.merge_ok(OTHER, 'missing', POLICY), (True, ''))

    def test_given_release_evaluate_for_a_gated_pr_then_green_checks_without_nb_gate_wait(self):
        green = {'id': 5, 'name': 'Gate', 'status': 'completed', 'conclusion': 'success', 'head_sha': SHA}

        class Rel(nb_release.Release):
            def __init__(s, runs):
                s.org, s.m, s._refs, s.log = 'o', {}, {}, print
                s.gh = lambda path, *a, **k: {'behind_by': 0} if '/compare/' in path else {'check_runs': runs}
        pr = {'number': 1, 'base': {'ref': 'develop'}, 'head': {'sha': SHA, 'ref': 'f'}, 'labels': [], 'mergeable': True}
        Rel.refs = lambda s, repo, pr: (['t'], True)
        Rel.fixed = lambda *a: None
        self.assertEqual(Rel([green]).evaluate(BE, copy.deepcopy(pr), None, 0)[0], 'wait')
        self.assertEqual(Rel([green, run(id=9)]).evaluate(BE, copy.deepcopy(pr), None, 0)[0], 'merge')
        self.assertEqual(Rel([green]).evaluate(OTHER, copy.deepcopy(pr), None, 0)[0], 'merge')


class TrainVerdict(unittest.TestCase):
    OKC = {'status': 'COMPLETED', 'conclusion': 'SUCCESS'}

    def pr(self, rollup):
        return {'state': 'OPEN', 'baseRefName': 'develop', 'isDraft': False, 'labels': [], 'statusCheckRollup': rollup,
                'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN'}

    def test_given_a_gated_repo_without_nb_gate_then_the_train_skips_it(self):
        ok, why = T.pr_verdict(BE, self.pr([self.OKC]), [], gate='missing')
        self.assertFalse(ok)
        self.assertIn(NAME, why)

    def test_given_a_gated_repo_with_nb_gate_success_then_the_train_merges_it(self):
        self.assertTrue(T.pr_verdict(BE, self.pr([self.OKC, dict(self.OKC, name=NAME)]), [], gate='success')[0])

    def test_given_a_gated_repo_with_nb_gate_in_progress_then_it_waits(self):
        self.assertFalse(T.pr_verdict(BE, self.pr([self.OKC]), [], gate='pending')[0])

    def test_given_a_rollup_nb_gate_success_but_no_app_check_then_the_train_still_refuses(self):
        spoof = self.pr([self.OKC, dict(self.OKC, name=NAME)])
        self.assertFalse(T.pr_verdict(BE, spoof, [], gate=None)[0])

    def test_given_a_non_gated_repo_then_the_train_is_unchanged(self):
        self.assertEqual(T.pr_verdict(OTHER, self.pr([self.OKC]), []), (True, 'green'))


class Hook(unittest.TestCase):
    def setUp(self):
        self.calls, self.logs, self.seen = [], [], {}
        self.gh = lambda path, method='GET', body=None: self.calls.append((path, method, body))

    def go(self, events, dry=False, gh=None, seen=None):
        return G.handle_prs(gh or self.gh, events, POLICY, self.seen if seen is None else seen, 1000, dry, lambda *a: self.logs.append(a))

    def test_given_a_pilot_event_then_one_dispatch_is_posted(self):
        self.assertEqual(len(self.go([ev()])), 1)
        self.assertEqual((self.calls[0][0].endswith('gate.yml/dispatches'), self.calls[0][1]), (True, 'POST'))

    def test_given_a_redelivered_event_then_it_dispatches_once(self):
        self.go([ev(), ev()])
        self.assertEqual(len(self.calls), 1)

    def test_given_a_new_head_sha_then_it_dispatches_again(self):
        self.go([ev(), ev(sha=OLD)])
        self.assertEqual(len(self.calls), 2)

    def test_given_dry_run_then_nothing_is_posted(self):
        self.assertEqual(len(self.go([ev()], dry=True)), 1)
        self.assertEqual(self.calls, [])

    def test_given_the_api_fails_then_the_hook_does_not_raise_and_a_retry_may_dispatch(self):
        def boom(*a, **k): raise RuntimeError('403')
        self.assertEqual(self.go([ev()], gh=boom), [])
        self.assertEqual(self.seen, {})
        self.assertEqual(len(self.go([ev()])), 1)

    def test_given_a_malformed_event_then_it_is_skipped_and_the_rest_still_run(self):
        done = self.go([None, {'_repo': BE, 'action': 'opened', 'pull_request': 'x'}, ev()])
        self.assertEqual(len(done), 1)

    def test_given_a_non_pilot_event_then_no_dispatch(self):
        self.go([ev(repo=OTHER)])
        self.assertEqual(self.calls, [])

    def test_given_the_dispatch_is_recorded_before_it_is_sent_then_a_failed_one_stays_pending(self):
        def boom(*a, **k): raise RuntimeError('403')
        pend = {}
        G.handle_prs(boom, [ev()], POLICY, {}, 1000, False, lambda *a: None, pend)
        self.assertEqual(pend['%s#7' % BE]['dispatched'], None)
        self.assertEqual(pend['%s#7' % BE]['sha'], SHA)


class Redispatch(unittest.TestCase):
    W = POLICY['gate']['redispatch_after_s']

    def setUp(self):
        self.posts, self.alerts, self.runs, self.pr = [], [], [], {'state': 'open', 'head': {'sha': SHA}}
        self.pend = {'%s#7' % BE: {'repo': BE, 'pr': 7, 'sha': SHA, 'first': 0, 'dispatched': 0, 'redispatched': False}}

    def gh(self, path, method='GET', body=None):
        if method == 'POST':
            self.posts.append(path); return {}
        return self.pr if '/pulls/' in path else {'check_runs': self.runs}

    def sweep(self, now):
        G.sweep(self.gh, self.pend, POLICY, now, False, lambda *a: None, self.alerts.append)

    def test_given_no_nb_gate_check_before_the_window_then_nothing_happens(self):
        self.sweep(self.W - 1)
        self.assertEqual((self.posts, self.alerts), ([], []))

    def test_given_no_nb_gate_check_after_the_window_then_it_is_dispatched_once_more(self):
        self.sweep(self.W)
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(self.pend['%s#7' % BE]['redispatched'])
        self.assertEqual(self.alerts, [])

    def test_given_still_no_check_after_the_second_window_then_one_alert_and_it_is_forgotten(self):
        self.sweep(self.W); self.sweep(2 * self.W); self.sweep(3 * self.W)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.pend, {})

    def test_given_the_app_check_exists_then_it_is_dropped_without_dispatch(self):
        self.runs = [run('in_progress', None)]
        self.sweep(self.W)
        self.assertEqual((self.posts, self.pend), ([], {}))

    def test_given_only_another_apps_check_then_it_is_still_treated_as_lost(self):
        self.runs = [run(app=OTHER_APP)]
        self.sweep(self.W)
        self.assertEqual(len(self.posts), 1)

    def test_given_the_pr_closed_or_moved_on_then_it_is_dropped(self):
        self.pr = {'state': 'closed', 'head': {'sha': SHA}}
        self.sweep(self.W)
        self.assertEqual((self.posts, self.pend), ([], {}))
        self.pend = {'%s#7' % BE: {'repo': BE, 'pr': 7, 'sha': SHA, 'first': 0, 'dispatched': 0, 'redispatched': False}}
        self.pr = {'state': 'open', 'head': {'sha': OLD}}
        self.sweep(self.W)
        self.assertEqual((self.posts, self.pend), ([], {}))

    def test_given_an_api_error_then_the_sweep_does_not_raise(self):
        def boom(*a, **k): raise RuntimeError('500')
        G.sweep(boom, self.pend, POLICY, self.W, False, lambda *a: None, self.alerts.append)
        self.assertEqual(len(self.pend), 1)


UNTRUSTED_JOBS = {('gate', 'unit'), ('gate', 'security'), ('gate', 'build')}


class SecretsNeverMeetRepoCode(unittest.TestCase):
    """Static: a job that executes repo code (npm ci/test/build, audit) holds no secret, no app/write token, no permissions."""
    WF = {n: yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', n + '.yml'))) for n in ('gate', 'deploy')}
    CODE_JOBS = {'gate': ('unit', 'security', 'build'), 'deploy': ('unit', 'security', 'build')}

    def test_given_the_jobs_that_run_repo_code_then_they_have_no_secrets_tokens_or_permissions(self):
        for wf, jobs in self.CODE_JOBS.items():
            for j in jobs:
                d = self.WF[wf]['jobs'][j]
                txt = yaml.safe_dump(d)
                with self.subTest(wf=wf, job=j):
                    self.assertEqual(d.get('permissions'), {})
                    for bad in ('secrets.', 'NBCI_APP', 'create-github-app-token', 'github.token', 'GH_TOKEN', 'permission-', 'actions/checkout'):
                        self.assertNotIn(bad, txt)
                    self.assertIn('actions/download-artifact', txt)

    def test_given_the_other_jobs_then_none_of_them_runs_repo_code(self):
        for wf in self.WF:
            for j, d in self.WF[wf]['jobs'].items():
                if j in self.CODE_JOBS[wf]:
                    continue
                txt = yaml.safe_dump(d)
                with self.subTest(wf=wf, job=j):
                    for bad in ('npm ci', 'npm test', 'npm run', 'npm install', 'npm audit', 'working-directory: app'):
                        self.assertNotIn(bad, txt)

    def test_given_both_workflows_then_the_labels_are_pinned_gcp_nb_ci_and_no_route_action(self):
        want = {'route': ['self-hosted', 'nb-ctl'], 'deploy': ['self-hosted', 'nb-deploy']}
        for wf in self.WF:
            for j, d in self.WF[wf]['jobs'].items():
                default = ['self-hosted', 'nb-untrusted'] if (wf, j) in UNTRUSTED_JOBS else ['self-hosted', 'nb-auto']
                self.assertEqual(d['runs-on'], want.get(j, default), '%s.%s' % (wf, j))
            self.assertNotIn('nb-route', open(os.path.join(ROOT, '.github', 'workflows', wf + '.yml')).read())


class Wiring(unittest.TestCase):
    def test_given_the_controller_loop_then_the_hook_is_wrapped_in_try_except_and_reads_events(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        i = s.index('GT.handle_prs')
        self.assertIn('try:', s[i - 200:i])
        self.assertIn("EVENTS['prs'] = (EVENTS['prs'] + [dict(ev, _repo=repo)])", s)

    def test_given_the_workflow_then_it_checks_write_and_reports_nb_gate_only_from_all_three_jobs(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')).read()
        self.assertEqual(s.count('permission-checks: write'), 2)
        self.assertNotIn('nb-route', s)
        self.assertIn('needs: [route, fetch, unit, security, build]', s)
        self.assertNotIn('ubuntu-latest', s)


import nbci_logic as L  # noqa: E402

LABELS = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
CLS = LABELS['classes']
UL = POLICY['gate']['untrusted_label']


def klass(name='untrusted', **kw):
    return dict({'name': name, 'machine': 'm', 'vcpu': 8, 'ram_gb': 16, 'spot': True, 'labels': ['self-hosted', 'Linux', 'X64', UL]}, **kw)


class UntrustedLane(unittest.TestCase):
    def test_given_a_pr_code_job_then_it_routes_to_the_untrusted_class_only(self):
        c = L.class_for(['self-hosted', UL], CLS)
        self.assertEqual(c['name'], 'untrusted')

    def test_given_the_other_lanes_then_none_of_them_can_land_on_the_untrusted_class(self):
        for lane in (['self-hosted', 'nb-auto'], ['self-hosted', 'nb-deploy'], ['self-hosted', 'nb-ctl'], ['self-hosted', 'runner-vm'],
                     ['self-hosted', 'nb-auto', 'nb-size-s']):
            self.assertNotEqual((L.class_for(lane, CLS) or {}).get('name'), 'untrusted', lane)

    def test_given_the_shipped_config_then_the_untrusted_class_is_single_use_and_isolated(self):
        c = [c for c in CLS if UL in c['labels']]
        self.assertEqual(len(c), 1)
        self.assertEqual(L.slots_of(c[0]), 1)
        self.assertFalse(L.packed(c[0]))
        self.assertNotIn('sa', c[0])
        self.assertEqual(L.service_accounts(c[0], 'p'), [])
        self.assertTrue(c[0]['spot'])
        self.assertEqual(L.untrusted_violations(CLS, UL, LABELS['fallback']['labels']), [])

    def test_given_the_fallback_runner_then_it_never_receives_the_untrusted_label(self):
        self.assertNotIn(UL, LABELS['fallback']['labels'])
        self.assertEqual(L.untrusted_violations(CLS, UL, [UL]), ['untrusted'])

    def test_given_a_packed_or_service_account_or_lane_sharing_class_then_it_is_a_violation(self):
        self.assertEqual(L.untrusted_violations([klass(slots=4)], UL), ['untrusted'])
        self.assertEqual(L.untrusted_violations([klass(sa='ro')], UL), ['untrusted'])
        self.assertEqual(L.untrusted_violations([klass(labels=['self-hosted', UL, 'nb-auto'])], UL), ['untrusted'])
        self.assertEqual(L.untrusted_violations([klass(), klass('dup')], UL), ['dup', 'untrusted'])

    def test_given_the_gate_workflow_then_exactly_unit_security_build_use_the_policy_label_and_nothing_else_does(self):
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')))
        on = {j for j, d in y['jobs'].items() if UL in d['runs-on']}
        self.assertEqual(on, {'unit', 'security', 'build'})
        for f in os.listdir(os.path.join(ROOT, '.github', 'workflows')):
            if f != 'gate.yml':
                self.assertNotIn(UL, open(os.path.join(ROOT, '.github', 'workflows', f)).read(), f)

    def test_given_a_single_use_class_then_the_controller_deletes_the_vm_when_its_job_completes(self):
        v = {'name': 'nbci-untrusted-1', 'cls': 'untrusted', 'status': 'RUNNING', 'created': 0, 'slots': 1}
        r = {'status': 'online', 'busy': False}
        why = L.vm_verdict(v, r, True, 100, 300, 5400, 3600)
        self.assertEqual(why, 'job completed')

    def test_given_a_one_job_vm_then_the_controller_registers_a_jit_runner_with_the_class_labels_only(self):
        src = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        self.assertIn("'labels': c['labels']", src)
        self.assertIn('L.untrusted_violations(', src)
        self.assertIn("if c['name'] not in ub", src)


def secrets_in_run(path):
    y = yaml.safe_load(open(path))
    n = 0
    for j in (y.get('jobs') or {}).values():
        for st in j.get('steps') or []:
            if isinstance(st.get('run'), str):
                n += len(__import__('re').findall(r'\$\{\{\s*[^}]*secrets\.', st['run']))
    return n


class NoSecretsInRunBlocks(unittest.TestCase):
    WF = os.path.join(ROOT, '.github', 'workflows')
    BASE = json.load(open(os.path.join(ROOT, 'ci', 'secrets-in-run-baseline.json')))['counts']

    def test_given_the_central_workflows_then_no_secret_is_interpolated_in_a_run_block(self):
        for f in ('deploy.yml', 'gate.yml'):
            self.assertEqual(secrets_in_run(os.path.join(self.WF, f)), 0, f)

    def test_given_any_workflow_then_it_has_no_more_run_block_secrets_than_its_baseline(self):
        for f in sorted(os.listdir(self.WF)):
            if f.endswith('.yml'):
                self.assertLessEqual(secrets_in_run(os.path.join(self.WF, f)), self.BASE.get(f, 0), f)

    def test_given_the_deploy_ssh_key_then_it_reaches_the_step_through_env(self):
        y = yaml.safe_load(open(os.path.join(self.WF, 'deploy.yml')))
        step = [s for s in y['jobs']['deploy']['steps'] if s.get('name') == 'SSH agent'][0]
        self.assertEqual(step['env']['SSH_KEY'], '${{ secrets.CONTABO_SSH_KEY }}')
        self.assertIn('"$SSH_KEY"', step['run'])


if __name__ == '__main__':
    unittest.main()

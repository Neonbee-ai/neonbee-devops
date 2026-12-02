"""BDD tests for Phase 6 central PR gate: PR event -> workflow_dispatch plan, input validation, check-run transitions,
merge refused without nb-gate success on the exact sha, non-pilot repos unchanged, hook never crashes. No network."""
import copy, importlib.util, json, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_gate as G  # noqa: E402
import nb_release  # noqa: E402

spec = importlib.util.spec_from_file_location('nbci_train_g', os.path.join(ROOT, 'runner', 'controller', 'nbci_train.py'))
T = importlib.util.module_from_spec(spec); spec.loader.exec_module(T)

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SHA, OLD = 'a' * 40, 'b' * 40
FE, BE, OTHER = 'so360-help-fe', 'so360-maintenance-be', 'so360-crm-fe'
NAME = POLICY['gate']['check_name']


def ev(repo=BE, action='opened', sha=SHA, base='develop', n=7, fork=False):
    full = 'Neonbee-ai/' + repo
    return {'_repo': repo, 'action': action, 'number': n, 'pull_request': {
        'number': n, 'head': {'sha': sha, 'repo': {'full_name': 'someone/' + repo if fork else full}},
        'base': {'ref': base, 'repo': {'full_name': full}}}}


def run(status='completed', conclusion='success', sha=SHA, id=1, name=NAME):
    return {'id': id, 'name': name, 'status': status, 'conclusion': conclusion, 'head_sha': sha}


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

    def test_given_a_success_on_an_older_sha_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(sha=OLD)], SHA, POLICY), 'missing')

    def test_given_a_rerun_then_the_latest_run_wins(self):
        self.assertEqual(G.run_state([run(conclusion='failure', id=1), run(id=2)], SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(id=1), run(conclusion='failure', id=2)], SHA, POLICY), 'failure')

    def test_given_a_gated_pr_without_nb_gate_success_then_the_release_flow_does_not_merge(self):
        for runs in ([], [run('in_progress', None)], [run(sha=OLD)]):
            self.assertEqual(G.train_guard('merge', BE, runs, SHA, POLICY), 'wait')

    def test_given_a_gated_pr_with_nb_gate_success_then_the_release_flow_merges(self):
        self.assertEqual(G.train_guard('merge', BE, [run()], SHA, POLICY), 'merge')

    def test_given_other_actions_then_the_guard_leaves_them_alone(self):
        for a in ('update', 'wait', 'eject:x', 'hold:y'):
            self.assertEqual(G.train_guard(a, BE, [], SHA, POLICY), a)

    def test_given_a_non_gated_repo_then_behaviour_is_unchanged(self):
        self.assertEqual(G.train_guard('merge', OTHER, [], SHA, POLICY), 'merge')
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
        ok, why = T.pr_verdict(BE, self.pr([self.OKC]), [])
        self.assertFalse(ok)
        self.assertIn(NAME, why)

    def test_given_a_gated_repo_with_nb_gate_success_then_the_train_merges_it(self):
        self.assertTrue(T.pr_verdict(BE, self.pr([self.OKC, dict(self.OKC, name=NAME)]), [])[0])

    def test_given_a_gated_repo_with_nb_gate_in_progress_then_it_waits(self):
        self.assertFalse(T.pr_verdict(BE, self.pr([self.OKC, {'name': NAME, 'status': 'IN_PROGRESS'}]), [])[0])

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

    def test_given_the_controller_loop_then_the_hook_is_wrapped_in_try_except_and_reads_events(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        i = s.index('GT.handle_prs')
        self.assertIn('try:', s[i - 200:i])
        self.assertIn("EVENTS['prs'] = (EVENTS['prs'] + [dict(ev, _repo=repo)])", s)

    def test_given_the_workflow_then_it_checks_write_and_reports_nb_gate_only_from_all_three_jobs(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')).read()
        self.assertEqual(s.count('permission-checks: write'), 2)
        self.assertIn('needs: [route, unit, security, build]', s)
        self.assertNotIn('ubuntu-latest', s)


if __name__ == '__main__':
    unittest.main()
